"""MCP tool layer: dispatch tables per proton-cli tool family.

Gating rules (structural, enforced here):
- Gated (mutating) actions with confirm=False run the CLI with --dry-run and
  return a preview envelope; nothing is changed.
- Gated actions with confirm=True run for real (no --dry-run).
- Reads never get --dry-run. Downloads are reads: they write only into a
  caller-named directory and touch no account state. The drafts actions
  drafts_list/drafts_get/drafts_create/reply_draft are in the same class:
  they touch only the Drafts folder (reversible, never delivered), so they
  never carry --dry-run either; drafts_send is gated like send.
- Bulk filter actions: default --limit 150 unless all=True or an explicit
  limit is given; all=True additionally requires confirm=True to apply.
- Dry-run argv check: if a gated call requested --dry-run but the argv the
  runner actually built does not lead with the prepended global-flags region
  including --dry-run, raise RuntimeError.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import runner
from .base import (
    DEFAULT_BULK_LIMIT,
    DRY_RUN_FAILED_NEXT_STEP,
    NEXT_STEP,
    VALIDATION_FAILED_NEXT_STEP,
    BOOLEAN_FILTER_FLAG_MAP,
    FILTER_FLAG_MAP,
    FILTER_ONLY_KEYS,
    _BaseTool,
    _affected_count,
    _dry_run_envelope,
    _is_validation_error,
    _limit_error,
    _map_filter,
    _refs_error,
    _result,
)

# photos imports helpers from .base (not from this module), so importing it
# here is safe — no circular import.
from .photos import PHOTOS_TOOL  # noqa: F401  (re-exported)

__all__ = [
    "DEFAULT_ATTACHMENT_DEST_DIR",
    "ATTACH_SPOOL_ROOT",
    "MAX_ATTACH_TOTAL_BYTES",
    "DEFAULT_BULK_LIMIT",
    "NEXT_STEP",
    "DRY_RUN_FAILED_NEXT_STEP",
    "VALIDATION_FAILED_NEXT_STEP",
    "FILTER_FLAG_MAP",
    "BOOLEAN_FILTER_FLAG_MAP",
    "FILTER_ONLY_KEYS",
    "_map_filter",
    "_limit_error",
    "_result",
    "_is_validation_error",
    "_dry_run_envelope",
    "_affected_count",
    "_refs_error",
    "_attach_shape_error",
    "_attach_gate",
    "_attach_files_error",
    "_drafts_ref_error",
    "_drafts_body_chain",
    "_BaseTool",
    "MailTool",
    "CalendarTool",
    "DriveTool",
    "PHOTOS_TOOL",
    "MAIL_TOOL",
    "CALENDAR_TOOL",
    "DRIVE_TOOL",
    "DRIVE_DOWNLOAD_BUDGET_MB_DEFAULT",
    "DRIVE_UPLOAD_TIMEOUT_S",
    "_drive_download_budget_mb",
    "_drive_download_timeout",
]

# Attachment downloads default to the shared spool receive dir; the constant
# is a module global read at call time, so tests can point it at a tmp path.
DEFAULT_ATTACHMENT_DEST_DIR = "/srv/mcp_files/receive"

# The CLI's private temp pattern inside a destination dir (kit.destination.go:
# commit() writes a 0600 temp then renames). Excluded from the snapshot and
# the diff — a CLI killed mid-write leaves such residue, never a download.
_ATTACHMENT_TEMP_PREFIX = ".proton-cli-"


def _snapshot_dir(dest_dir: str) -> dict[str, tuple[int, int]]:
    """Snapshot {name: (size, mtime_ns)} for regular files, skipping temps."""
    snap: dict[str, tuple[int, int]] = {}
    try:
        entries = list(os.scandir(dest_dir))
    except OSError:
        return snap
    for entry in entries:
        try:
            if not entry.is_file() or entry.name.startswith(_ATTACHMENT_TEMP_PREFIX):
                continue
            st = entry.stat()
        except OSError:
            continue
        snap[entry.name] = (st.st_size, st.st_mtime_ns)
    return snap


def _diff_written(dest_dir: str, before: dict[str, tuple[int, int]]) -> tuple[list[dict], list[str]]:
    """Diff the destination dir against `before`.

    A file is "written" when it is new, or its size or mtime_ns changed.
    Returns (files entries, written names): entries carry name and size as on
    disk (post-SafeFilename); an entry whose file already existed and was
    rewritten carries `changed: True` (a --force overwrite), absent for new
    files. `.proton-cli-*` residue is excluded here as well as in the
    snapshot, so a killed CLI's temp file is never reported or chmod'd.
    """
    files: list[dict] = []
    written: list[str] = []
    try:
        entries = sorted(os.scandir(dest_dir), key=lambda e: e.name)
    except OSError:
        return files, written
    for entry in entries:
        try:
            if not entry.is_file() or entry.name.startswith(_ATTACHMENT_TEMP_PREFIX):
                continue
            st = entry.stat()
        except OSError:
            continue
        old = before.get(entry.name)
        if old is None:
            entry_info: dict = {"name": entry.name, "size": st.st_size}
        elif (st.st_size, st.st_mtime_ns) != old:
            entry_info = {"name": entry.name, "size": st.st_size, "changed": True}
        else:
            continue
        files.append(entry_info)
        written.append(entry.name)
    return files, written


def _chmod_0644(dest_dir: str, names: list[str]) -> None:
    """chmod each written file to 0644, best effort (spool read-back needs it:
    the CLI's commit() lands files 0600). One failing file never fails the
    download."""
    for name in names:
        try:
            os.chmod(os.path.join(dest_dir, name), 0o644)
        except OSError:
            pass


# --- outgoing attachments: the send branch's gate and cap (D2, D3, D8) ------
#
# Both constants are module globals read at call time, so tests can point
# them at tmp paths without touching the CLI runner.
ATTACH_SPOOL_ROOT = Path("/srv/mcp_files/send")
MAX_ATTACH_TOTAL_BYTES = 209_715_200  # 200 MiB (D3, against MemoryMax=384M)

# --- drive downloads: the size budget (Maciek's 2026-11-15 ask) -------------
#
# The budget is a SIZE cap in MB, env-overridable; the wrapper reads the
# item's metadata before any bytes move and refuses oversize items with a
# structured error, so a big download can never burn the whole CLI timeout
# and die mid-transfer. The CLI timeout derives from the actual size
# (2 s/MB, floored at 60 s, capped at 1800 s) - at the observed ~7 MB/s
# that is 14x slack. Unparseable or non-positive env values fall back to
# the default; a metadata read that carries no size fields lets the
# download proceed at the full budget's timeout (never a false refusal).
DRIVE_DOWNLOAD_BUDGET_MB_DEFAULT = 525


def _drive_download_budget_mb() -> int:
    raw = os.environ.get("PROTON_DRIVE_DOWNLOAD_BUDGET_MB")
    if raw is None or not raw.strip():
        return DRIVE_DOWNLOAD_BUDGET_MB_DEFAULT
    try:
        value = int(raw.strip())
    except ValueError:
        return DRIVE_DOWNLOAD_BUDGET_MB_DEFAULT
    return value if value > 0 else DRIVE_DOWNLOAD_BUDGET_MB_DEFAULT


def _drive_download_timeout(size_mb: int, budget_mb: int) -> int:
    return min(1800, max(60, min(size_mb, budget_mb) * 2))


# --- drive uploads: the CLI-side timeout (the matrix offsite nightly) -------
#
# Uploads ran under the runner's 60 s subprocess default and the offsite
# nightly's ~930 MB full-artifact upload died mid-transfer (TimeoutExpired,
# non-JSON error envelope). 1800 s matches the relay helpers' MCP-side
# contract (matrix-mcp-relay.py / garmin-mcp-relay.py), so the CLI budget
# covers a transfer the relay is already willing to wait for; an explicit
# timeout here beats the runner's PROTON_CLI_TIMEOUT env resolution.
DRIVE_UPLOAD_TIMEOUT_S = 1800


def _attach_shape_error(attach) -> str | None:
    """Shape check at the boundary (the _refs_error lesson applied at send):
    'attach' must be a list whose items are all non-empty strings. Booleans
    and integers are refused, never stringified; a present non-list value
    (a stringified path, a boolean, a number) is a shape refusal, never a
    plain send."""
    if not isinstance(attach, list):
        return f"'attach' must be a list of spool paths, got {type(attach).__name__}"
    bad = [a for a in attach if not isinstance(a, str) or not a]
    if bad:
        return "'attach' items must be non-empty strings, got: " + ", ".join(
            f"{type(a).__name__}" for a in bad[:3]
        )
    return None


def _attach_gate(attach: list[str]) -> tuple[list[str], str | None]:
    """Mirror of the google drive_upload gate: resolve both sides, refuse
    anything not equal to or under the spool root. Symlinks resolve, so a
    link pointing outside the root is refused by its target; a `..`
    traversal string is refused by its resolved form. Resolution itself
    failing (NUL bytes and other invalid path encodings) refuses with an
    invalid-path wording; overlong names resolve non-strict and reach the
    existence check instead."""
    root = ATTACH_SPOOL_ROOT.resolve()
    resolved: list[str] = []
    for raw in attach:
        try:
            candidate = Path(raw).resolve()
        except (OSError, ValueError):
            return [], f"invalid attachment path: {raw!r}"
        if candidate != root and root not in candidate.parents:
            return [], f"'attach' paths must live under {ATTACH_SPOOL_ROOT} (got {raw!r})"
        resolved.append(str(candidate))
    return resolved, None


def _attach_files_error(paths: list[str]) -> str | None:
    """Regular-file check, post-gate (the drive-upload gate's is_file step):
    a missing file is refused with the drive-upload wording; a directory
    (the spool root included) is not a regular file."""
    for p in paths:
        if not os.path.isfile(p):
            if os.path.exists(p):
                return f"not a regular file: {p}"
            return f"local file not found: {p}"
    return None


# --- drafts actions: the shared ref check and the body chain (D8 order) ------
#
# The four ungated drafts actions validate their own shapes and never run the
# CLI on a refusal; drafts_send reuses the same ref check behind the gate.


def _drafts_ref_error(action: str, params: dict) -> str | None:
    """The ref-taking drafts actions' id check (the download actions'
    wording class): present, a string, non-empty. Lists, ints and booleans
    are refused, never stringified (the _refs_error boundary lesson)."""
    ref = params.get("id")
    if not isinstance(ref, str) or not ref:
        return f"{action} requires 'id' (a draft or message reference as a string)"
    return None


def _body_over_cap_message(action: str, size: int) -> str:
    """The over-cap wording for the body gate, shared by the stat-side check
    and the read-side re-check (the companion's D3 number and reasoning)."""
    return (
        f"{action}: body file size {size} bytes exceeds the "
        f"{MAX_ATTACH_TOTAL_BYTES}-byte cap"
    )


def _drafts_body_chain(action: str, params: dict) -> tuple[str | None, str | None]:
    """The composing actions' body chain, in D8 order: exclusivity first,
    then the inline form, then the spool form through the shipped attach
    machinery. Returns (stdin_text, error); error set means a structured
    validation message and the CLI has not run.

    The spool form (§3.4) reuses _attach_gate and _attach_files_error
    unchanged, then stats and reads under one vanished-wording catch
    spanning existence -> stat -> read. The read opens the path the gate
    just resolved and reads from the opened handle (a retarget after the
    open swaps nothing), re-checks the cap on the bytes it holds (a file
    grown between the stat and the read refuses with the same over-cap
    wording), refuses non-UTF-8 bytes (the runner's stdin is text), and
    refuses a zero-byte file with the empty-body wording (the same D6
    guarantee the inline branch enforces). The gate-to-open retarget window
    stays disclosed, not engineered: the spool is the agent-authored send
    dir on tmpfs (fact 16)."""
    has_body = "body" in params
    has_path = "body_path" in params
    if has_body and has_path:
        return None, f"{action}: pass exactly one of 'body' and 'body_path', got both"
    if not has_body and not has_path:
        return None, f"{action}: pass exactly one of 'body' and 'body_path', got neither"
    if has_body:
        body = params["body"]
        if not isinstance(body, str) or not body:
            return None, f"{action} requires a non-empty 'body' (piped over stdin)"
        return body, None
    raw = params["body_path"]
    if not isinstance(raw, str) or not raw:
        return None, (
            f"{action}: 'body_path' must be a non-empty string, got {type(raw).__name__}"
        )
    paths, err = _attach_gate([raw])  # containment, unchanged (D2 reuse)
    if err:
        return None, f"{action}: {err}"
    err = _attach_files_error(paths)  # regular file, post-gate
    if err:
        return None, f"{action}: {err}"
    resolved = paths[0]
    try:
        size = os.path.getsize(resolved)
    except OSError as exc:  # vanished between the existence check and the stat
        return None, f"{action}: body file vanished during validation: {exc}"
    if size > MAX_ATTACH_TOTAL_BYTES:
        return None, _body_over_cap_message(action, size)
    try:
        with open(resolved, "rb") as fh:
            held = fh.read()
    except OSError as exc:  # vanished between the stat and the read
        return None, f"{action}: body file vanished during validation: {exc}"
    if len(held) > MAX_ATTACH_TOTAL_BYTES:  # grew between the stat and the read
        return None, _body_over_cap_message(action, len(held))
    try:
        text = held.decode("utf-8")
    except UnicodeDecodeError:
        return None, f"{action}: body file is not valid UTF-8 (the CLI's stdin is text)"
    if not held:
        return None, f"{action} requires a non-empty 'body' (piped over stdin)"
    return text, None


MAIL_FORMAT_ACTIONS = frozenset({"send", "drafts_create", "reply_draft"})
FORMAT_VALUES = ("text", "html")


class MailTool(_BaseTool):
    """Actions on `proton mail`."""

    GATED_ACTIONS = frozenset(
        {"send", "move", "label", "unlabel", "mark", "trash", "drafts_send"}
    )
    FORMAT_ACTIONS = MAIL_FORMAT_ACTIONS

    def _format_error(self, action: str, params: dict) -> str | None:
        """Validate the optional body ``format`` before anything runs.

        Scope first (a format on another action is a caller mistake, not a
        no-op), then the type, then the value. The messages carry the action
        prefix the neighbouring shape checks use.
        """
        if "format" not in params:
            return None
        if action not in self.FORMAT_ACTIONS:
            return f"{action}: 'format' does not apply to this action"
        value = params["format"]
        if not isinstance(value, str):
            return (
                f"{action}: 'format' must be 'text' or 'html', "
                f"got {type(value).__name__}"
            )
        if value not in FORMAT_VALUES:
            return f"{action}: 'format' must be 'text' or 'html', got {value!r}"
        return None

    def _format_flags(self, action: str, params: dict) -> list[str]:
        """The flags a validated ``format`` implies.

        ``html`` is ``--html`` everywhere. ``text`` is the CLI's default for
        send and drafts create, so it needs nothing; a reply inherits the
        original's shape unless the flag is passed explicitly, so ``text``
        there has to force it with ``--html=false``.
        """
        value = params.get("format")
        if value == "html":
            return ["--html"]
        if value == "text" and action == "reply_draft":
            return ["--html=false"]
        return []

    def _read(self, action: str, params: dict) -> dict:
        if action == "status":
            # `mail status` doesn't exist in the CLI; remap to
            # `mail messages count` (per-folder/label counts). `count`
            # only supports --folder, so map just that filter key.
            args = ["mail", "messages", "count"]
            folder = (params.get("filter") or {}).get("folder")
            if folder is not None:
                args += ["--folder", str(folder)]
            return self._run(args)
        if action == "list":
            args = ["mail", "messages", "list"]
            if "filter" in params:
                err = _limit_error(params["filter"])
                if err:
                    return self._validation_error(err)
                args += _map_filter(params["filter"])
            return self._run(args)
        if action == "search":
            # The CLI has no `search` verb; its search mechanism is
            # `mail messages list --keyword <query>`. Keep the action
            # name for callers, emit list argv, pass other filter
            # flags through unchanged.
            query = params.get("query")
            if not query:
                return self._validation_error("search requires 'query'")
            args = ["mail", "messages", "list", "--keyword", str(query)]
            if "filter" in params:
                err = _limit_error(params["filter"])
                if err:
                    return self._validation_error(err)
                args += _map_filter(params["filter"])
            return self._run(args)
        if action == "get":
            if not params.get("id"):
                return self._validation_error("get requires 'id'")
            return self._run(["mail", "messages", "get", str(params["id"])])
        if action == "attachments_list":
            return self._attachment_list(
                action, ["mail", "messages", "attachments", "list"], params
            )
        if action == "conversation_attachments_list":
            return self._attachment_list(
                action, ["mail", "conversations", "attachments", "list"], params
            )
        if action == "attachments_download":
            return self._attachment_download(
                action, ["mail", "messages", "attachments", "download"], params
            )
        if action == "conversation_attachments_download":
            return self._attachment_download(
                action, ["mail", "conversations", "attachments", "download"], params
            )
        if action == "drafts_list":
            args = ["mail", "drafts", "list"]
            sort = params.get("sort")
            if sort is not None:
                if sort not in ("time", "size"):
                    return self._validation_error(
                        f"'sort' must be 'time' or 'size', got {sort!r}"
                    )
                args += ["--sort", str(sort)]
            if params.get("desc") is not None:
                if not isinstance(params["desc"], bool):
                    return self._validation_error(
                        f"'desc' must be a boolean, got {type(params['desc']).__name__}"
                    )
                if params["desc"]:  # bare switch: a False value omits the flag
                    args.append("--desc")
            if params.get("limit") is not None:
                err = _limit_error({"limit": params["limit"]})
                if err:
                    return self._validation_error(err)
                args += ["--limit", str(params["limit"])]
            page = params.get("page")
            if page is not None:
                if isinstance(page, bool) or not isinstance(page, int):
                    return self._validation_error(
                        f"'page' must be an integer, got {type(page).__name__}"
                    )
                args += ["--page", str(page)]
            return self._run(args)
        if action == "drafts_get":
            # A draft is a message (the CLI has no `drafts get` verb); the
            # ref is the wrapper's own data and sits after `--`, so
            # dash-ids stay positionals.
            err = _drafts_ref_error(action, params)
            if err:
                return self._validation_error(err)
            return self._run(["mail", "messages", "get", "--", params["id"]])
        if action == "drafts_create":
            # Mirrors the send branch's presence checks (D6), with the string
            # type check on subject the send branch lacks; a present empty
            # subject passes to argv (the CLI does not require one).
            to = params.get("to")
            if not to:
                return self._validation_error("drafts_create requires a non-empty 'to'")
            subject = params.get("subject")
            if subject is None or not isinstance(subject, str):
                return self._validation_error(
                    "drafts_create requires 'subject' (a string; it may be empty)"
                )
            stdin_text, err = _drafts_body_chain(action, params)
            if err:
                return self._validation_error(err)
            args = [
                "mail", "drafts", "create",
                "--to", str(to), "--subject", str(subject), "--body", "-",
            ]
            args += self._format_flags(action, params)
            return self._run(args, stdin_text=stdin_text)
        if action == "reply_draft":
            # Message-level reply saved as a draft: the id check first, then
            # the everyone shape, then the body chain (D8's
            # parameter-shape-first order, parity with drafts_create).
            err = _drafts_ref_error(action, params)
            if err:
                return self._validation_error(err)
            if "everyone" in params and not isinstance(params["everyone"], bool):
                return self._validation_error(
                    f"{action}: 'everyone' must be a boolean, "
                    f"got {type(params['everyone']).__name__}"
                )
            stdin_text, err = _drafts_body_chain(action, params)
            if err:
                return self._validation_error(err)
            args = ["mail", "messages", "reply", "--draft", "--body", "-"]
            args += self._format_flags(action, params)
            if params.get("everyone"):
                args.append("--everyone")
            # The ref comes last: flags first, then `--`, then positionals.
            args.append("--")
            args.append(params["id"])
            return self._run(args, stdin_text=stdin_text)
        raise ValueError(f"unknown read action {action!r} for mail")

    def _attachment_list(self, action: str, head: list[str], params: dict) -> dict:
        """Attachment list is a passthrough read: flags first, then `--`, then
        the reference positional (the `--` marks the wrapper's own data for
        every ref shape — dash-ids included; the runner's global flags are
        prepended before the verb argv). No transformation of the envelope."""
        ref = params.get("id")
        if not isinstance(ref, str) or not ref:
            return self._validation_error(
                f"{action} requires 'id' (message or conversation reference as a string)"
            )
        args = list(head)
        if params.get("include_inline"):
            args.append("--include-inline")
        args.append("--")
        args.append(ref)
        return self._run(args)

    def _attachment_download(self, action: str, head: list[str], params: dict) -> dict:
        """Attachment download: a read that writes into a caller-named
        directory (default: the shared spool receive dir). Never --dry-run,
        never --dest (single named file or stdout); the CLI's JSON result
        never names written files, so the wrapper derives them itself from a
        before/after directory diff and chmods each to 0644 for read-back."""
        ref = params.get("id")
        if not isinstance(ref, str) or not ref:
            return self._validation_error(
                f"{action} requires 'id' (message or conversation reference as a string)"
            )
        attachment = params.get("attachment")
        if attachment is not None and (not isinstance(attachment, str) or not attachment):
            return self._validation_error(
                f"{action}: 'attachment' must be a non-empty string (attachment id "
                f"or name), got {type(attachment).__name__}"
            )
        dest_dir = params.get("dest_dir")
        if dest_dir is not None and not isinstance(dest_dir, str):
            return self._validation_error(
                f"{action}: 'dest_dir' must be a string, got {type(dest_dir).__name__}"
            )
        if dest_dir == "":
            return self._validation_error(
                f"{action}: 'dest_dir' must not be empty (omit it for the spool default)"
            )
        if not dest_dir:
            dest_dir = DEFAULT_ATTACHMENT_DEST_DIR
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as exc:
            return self._validation_error(
                f"{action}: cannot create dest_dir {dest_dir!r}: {exc}"
            )

        args = [*head, "--dest-dir", dest_dir]
        if params.get("force"):
            args.append("--force")
        # When one attachment is selected the CLI downloads exactly that one;
        # --include-inline is its download-them-all filter and is omitted
        # regardless of the parameter.
        if params.get("include_inline") and attachment is None:
            args.append("--include-inline")
        # Mark the wrapper's own data: every positional sits after the `--`,
        # so dash-ids and dash-leading names stay data (the CLI's own
        # shape-guessing never runs on these calls).
        args.append("--")
        args.append(ref)
        if attachment is not None:
            args.append(attachment)

        before = _snapshot_dir(dest_dir)
        res = self._run(args, timeout=300)
        files, written = _diff_written(dest_dir, before)
        _chmod_0644(dest_dir, written)

        out = dict(res)
        out["dest_dir"] = dest_dir
        out["files"] = files
        out["count"] = len(files)
        data = res.get("data")
        if (
            res.get("success")
            and isinstance(data, dict)
            and isinstance(data.get("count"), (int, float))
            and int(data["count"]) != len(files)
        ):
            # Direction-neutral: a concurrent spool writer inflates `files`,
            # a concurrent deletion between write and diff deflates it. The
            # CLI's own count stays visible as data.count (advisory).
            out["note"] = "the number of files differs from the CLI's reported count"
        return out

    def _mutate(self, action: str, params: dict, dry_run: bool = False) -> dict:
        if action == "send":
            to, subject, body = params.get("to"), params.get("subject"), params.get("body")
            if not to or subject is None:
                return self._validation_error("send requires 'to' and 'subject'")
            if not isinstance(body, str) or not body:
                return self._validation_error(
                    "send requires a non-empty 'body' (piped over stdin)"
                )
            timeout = None
            paths: list[str] = []
            if "attach" in params:
                # Presence-keyed: only the key's presence widens the send, so
                # falsy junk cannot degrade to a plain send; absent key and an
                # explicit empty list are the two plain-send forms.
                err = _attach_shape_error(params["attach"])
                if err:
                    return self._validation_error(f"send: {err}")
                paths, err = _attach_gate(params["attach"])  # resolve + contain (D2)
                if err:
                    return self._validation_error(f"send: {err}")
                err = _attach_files_error(paths)  # regular files, post-gate (D8)
                if err:
                    return self._validation_error(f"send: {err}")
                try:
                    total = sum(os.path.getsize(p) for p in paths)
                except OSError as exc:  # vanished between isfile and stat
                    return self._validation_error(
                        f"send: attachment vanished during validation: {exc}"
                    )
                if total > MAX_ATTACH_TOTAL_BYTES:  # D3: 209_715_200
                    return self._validation_error(
                        f"send: attachments total {total} bytes exceeds the "
                        f"{MAX_ATTACH_TOTAL_BYTES}-byte cap"
                    )
                timeout = 300 if paths else None  # D6 (an empty list is a plain send)
            args = [
                "mail", "messages", "send",
                "--to", str(to), "--subject", str(subject), "--body", "-",
            ]
            args += self._format_flags(action, params)
            args += [f"--attach={p}" for p in paths]
            return self._run(args, dry_run=dry_run, stdin_text=body, timeout=timeout)

        if action == "drafts_send":
            # Delivery of a stored draft: no CLI flags at all (its delivery
            # flags are unwired, D7, and the draft already holds subject,
            # body, and signature); the ref rides after `--` like every
            # ref-taking action. The dry-run preview's data already carries
            # the draft's own id (fact 6), so the preview is a concrete
            # address confirmation. The runner's 60 s default stays (D9).
            err = _drafts_ref_error(action, params)
            if err:
                return self._validation_error(err)
            return self._run(["mail", "drafts", "send", "--", params["id"]], dry_run=dry_run)

        # Bulk actions: explicit refs OR a filter scope, never both.
        refs = params.get("refs")
        filt = params.get("filter") or {}
        if refs and filt:
            return self._validation_error(
                f"{action} accepts either 'refs' or a 'filter' scope, not both "
                "(combine them by narrowing the filter instead)"
            )
        if not refs and not filt:
            return self._validation_error(
                f"{action} requires either 'refs' (list of message ids) or a 'filter' object"
            )
        if refs:
            # I1: reject non-list refs (a string would be iterated
            # per-character and act on garbage ids).
            err = _refs_error(refs)
            if err:
                return self._validation_error(f"{action}: {err}")
        err = _limit_error(filt)
        if err:
            return self._validation_error(err)

        if action == "move":
            into = params.get("into")
            if not into:
                return self._validation_error("move requires 'into' (destination folder)")
        elif action in ("label", "unlabel"):
            if not params.get("label"):
                return self._validation_error(f"{action} requires 'label'")
        elif action == "mark":
            # Explicit semantics: mark read only when params["read"] is True;
            # mark unread when params["unread"] is True (this includes
            # read=False + unread=True). Both False / neither True -> error,
            # so truthiness can never silently pick a direction.
            if params.get("read") is not True and params.get("unread") is not True:
                return self._validation_error("mark requires 'read': true or 'unread': true")
        elif action != "trash":
            raise ValueError(f"unknown gated action {action!r} for mail")

        argv_extra: list[str] = []
        if action == "move":
            argv_extra = ["--into", str(into)]
        elif action == "label":
            argv_extra = ["--label", str(params["label"])]
        elif action == "unlabel":
            argv_extra = ["--label", str(params["label"])]
        elif action == "mark":
            argv_extra = ["read" if params.get("read") is True else "unread"]

        args = ["mail", "messages", action]
        if action == "mark":
            args += argv_extra
        if refs:
            args += [str(r) for r in refs]
            if action != "mark":
                args += argv_extra
        filter_echo = None
        if filt:
            args += _map_filter(filt)
            filter_echo = {
                k: filt[k] for k in FILTER_ONLY_KEYS if k in filt
            }
            # Echo the boolean filters that were actually applied (truthy).
            filter_echo.update(
                {k: filt[k] for k in BOOLEAN_FILTER_FLAG_MAP if filt.get(k)}
            )
            args += self._bulk_rails(filt)
            if action == "move":
                args += ["--into", str(into)]

        res = self._run(args, dry_run=dry_run)
        out = dict(res)
        out["refs"] = refs
        out["filter"] = filter_echo
        out["affected_count"] = _affected_count(res.get("data"))
        return out

    @staticmethod
    def _bulk_rails(filt: dict) -> list[str]:
        """Bulk rails: enforce --limit 150 unless all=True or explicit limit.

        An explicit limit of None is treated as absent (rails to the default);
        only an integer limit skips the rail.
        """
        args: list[str] = []
        if filt.get("all"):
            args.append("--all")
        elif filt.get("limit") is None:
            args += ["--limit", str(DEFAULT_BULK_LIMIT)]
        else:
            args += ["--limit", str(filt["limit"])]
        return args


class CalendarTool(_BaseTool):
    """Actions on `proton calendar`."""

    GATED_ACTIONS = frozenset({"events_create", "events_delete"})

    def _read(self, action: str, params: dict) -> dict:
        if action == "calendars":
            # Real CLI tree (verified against `--help`): calendars are listed
            # under `calendar settings calendars list` — there is NO
            # `proton calendar calendars` command.
            args = ["calendar", "settings", "calendars", "list"]
            limit = params.get("limit")
            if limit is not None:
                err = _limit_error({"limit": limit})
                if err:
                    return self._validation_error(err)
                args += ["--limit", str(limit)]
            if params.get("page") is not None:
                args += ["--page", str(params["page"])]
            return self._run(args)
        if action == "events_list":
            args = ["calendar", "events", "list"]
            # Verified flags: --after --before --calendar --keyword --limit --page
            for key, flag in (
                ("after", "--after"),
                ("before", "--before"),
                ("calendar", "--calendar"),
                ("keyword", "--keyword"),
                ("page", "--page"),
            ):
                if params.get(key) is not None:
                    args += [flag, str(params[key])]
            limit = params.get("limit")
            if limit is not None:
                err = _limit_error({"limit": limit})
                if err:
                    return self._validation_error(err)
                args += ["--limit", str(limit)]
            return self._run(args)
        if action == "events_get":
            if not params.get("id"):
                return self._validation_error("events_get requires 'id'")
            return self._run(["calendar", "events", "get", str(params["id"])])
        raise ValueError(f"unknown read action {action!r} for calendar")

    def _mutate(self, action: str, params: dict, dry_run: bool = False) -> dict:
        if action == "events_create":
            for req in ("title", "start", "end"):
                if not params.get(req):
                    return self._validation_error(f"events_create requires '{req}'")
            args = [
                "calendar",
                "events",
                "create",
                "--title",
                str(params["title"]),
                "--start",
                str(params["start"]),
                "--end",
                str(params["end"]),
            ]
            if params.get("calendar"):
                args += ["--calendar", str(params["calendar"])]
            if params.get("description"):
                args += ["--description", str(params["description"])]
            return self._run(args, dry_run=dry_run)
        if action == "events_delete":
            eid = params.get("id")
            if not eid:
                return self._validation_error("events_delete requires 'id'")
            # I1: the CLI takes REF... (space-separated ids); a list here
            # would either TypeError or be stringified wrong — reject it
            # before any CLI run.
            if not isinstance(eid, (str, int)) or isinstance(eid, bool):
                return self._validation_error(
                    f"events_delete 'id' must be a string or integer, got {type(eid).__name__}"
                )
            return self._run(["calendar", "events", "delete", str(eid)], dry_run=dry_run)
        raise ValueError(f"unknown gated action {action!r} for calendar")


class DriveTool(_BaseTool):
    """Actions on `proton drive`."""

    GATED_ACTIONS = frozenset({"upload", "trash"})

    def _read(self, action: str, params: dict) -> dict:
        if action == "list":
            args = ["drive", "items", "list"]
            if params.get("dir"):
                # CLI takes the drive folder as a positional PATH, not a flag.
                args.append(str(params["dir"]))
            # Optional paging (the CLI's --limit/--page): emitted only when
            # present, so the absent-params argv stays unchanged. Flag order
            # matches the photos list mapping (--limit then --page).
            limit = params.get("limit")
            if limit is not None:
                err = _limit_error({"limit": limit})
                if err:
                    return self._validation_error(err)
                if limit < 0:
                    return self._validation_error(
                        "'limit' must be >= 0 (0 lists the whole folder)"
                    )
                args += ["--limit", str(limit)]
            page = params.get("page")
            if page is not None:
                if isinstance(page, bool) or not isinstance(page, int):
                    return self._validation_error(
                        f"'page' must be an integer, got {type(page).__name__}"
                    )
                if page < 0:
                    return self._validation_error(
                        "'page' must be >= 0 (pages count from zero)"
                    )
                args += ["--page", str(page)]
            return self._run(args)
        if action == "get":
            # The CLI's `drive items get` resolves its argument as a PATH,
            # not a link id. Accept either key name ('id' kept for callers
            # written against the old schema).
            target = params.get("path") or params.get("id")
            if not target:
                return self._validation_error(
                    "get requires 'id' or 'path' (drive item path)"
                )
            return self._run(["drive", "items", "get", str(target)])
        if action == "download":
            path = params.get("path")
            if not path:
                return self._validation_error("download requires 'path' (drive item path)")
            dest_dir = params.get("dest_dir")
            if not dest_dir:
                return self._validation_error("download requires 'dest_dir' (local directory)")
            args = ["drive", "items", "download", str(path), "--dest-dir", str(dest_dir)]
            if params.get("recursive"):
                args.append("--recursive")
            if params.get("force"):
                args.append("--force")
            # Size budget pre-flight: the item's metadata gates the
            # download before any bytes move, and the CLI timeout derives
            # from the actual size. Metadata that carries no size fields
            # (or a failed read) proceeds at the full budget's timeout -
            # never a false refusal.
            budget_mb = _drive_download_budget_mb()
            size_mb = None
            raw_size = None
            try:
                meta = self._run(["drive", "items", "get", str(path)])
                meta_data = meta.get("data") if isinstance(meta, dict) else None
                if isinstance(meta_data, dict):
                    candidate = meta_data.get("original_size_bytes",
                                              meta_data.get("size_bytes"))
                    if isinstance(candidate, (int, float)) and candidate >= 0:
                        raw_size = int(candidate)
                        size_mb = int(raw_size // (1024 * 1024)) + (
                            1 if raw_size % (1024 * 1024) else 0
                        )
            except Exception:  # noqa: BLE001 - metadata must never block
                size_mb = None
            if size_mb is not None and size_mb > budget_mb:
                # The refusal displays the item's floored MB; the gate itself
                # stays on the conservative ceiling. No validation tag: the
                # metadata read ran a CLI call, and the tag's invariant is
                # 'the CLI never ran' (reviewer NIT, folded).
                display_mb = raw_size // (1024 * 1024)
                return {
                    "success": False,
                    "error": (
                        f"download: item size {display_mb} MB exceeds the "
                        f"{budget_mb} MB budget (PROTON_DRIVE_DOWNLOAD_BUDGET_MB); "
                        "raise the budget to download it"
                    ),
                    "over_budget": True,
                }
            timeout = _drive_download_timeout(
                size_mb if size_mb is not None else budget_mb, budget_mb
            )
            # Download is a read (writes only into the caller-named dir):
            # never issued with --dry-run, so no dry-run argv check.
            res = self._run(args, timeout=timeout)
            # Shared-spool use: the CLI's in-container umask writes single-file
            # downloads as 0600, which locks the agent out of receive-dir
            # copies (live-verified Nov 5). Relax the single-file target to
            # 0644, best-effort — a chmod failure must not fail a download.
            # Recursive trees are left untouched (modes vary by content).
            try:
                if not params.get("recursive"):
                    target = Path(dest_dir) / Path(str(path)).name
                    if target.is_file():
                        target.chmod(0o644)
            except OSError:
                pass
            return res
        raise ValueError(f"unknown read action {action!r} for drive")

    def _mutate(self, action: str, params: dict, dry_run: bool = False) -> dict:
        if action == "upload":
            path = params.get("path")
            if not path:
                return self._validation_error("upload requires 'path' (local file)")
            if not Path(path).exists():
                return self._validation_error(f"local file not found: {path}")
            args = ["drive", "items", "upload", str(path)]
            if params.get("dir"):
                args.append(str(params["dir"]))  # CLI: positional DEST
            if_exists = params.get("if_exists")
            if if_exists is not None:
                if if_exists not in ("replace", "rename", "skip"):
                    return self._validation_error(
                        "upload 'if_exists' must be one of: replace, rename, skip"
                    )
                args += ["--if-exists", str(if_exists)]
            # Large artifacts blow the 60 s runner default mid-transfer; the
            # upload carries its own budget (DRIVE_UPLOAD_TIMEOUT_S) instead.
            return self._run(args, dry_run=dry_run, timeout=DRIVE_UPLOAD_TIMEOUT_S)
        if action == "trash":
            refs = params.get("refs") or ([params["id"]] if params.get("id") else None)
            if not refs:
                return self._validation_error("trash requires 'refs' (list of ids) or 'id'")
            # I1: reject non-list refs (a string would be iterated
            # per-character and act on garbage ids).
            err = _refs_error(refs)
            if err:
                return self._validation_error(f"trash: {err}")
            return self._run(["drive", "items", "trash", *[str(r) for r in refs]], dry_run=dry_run)
        raise ValueError(f"unknown gated action {action!r} for drive")


MAIL_TOOL = MailTool()
CALENDAR_TOOL = CalendarTool()
DRIVE_TOOL = DriveTool()
