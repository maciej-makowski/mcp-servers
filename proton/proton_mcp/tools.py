"""MCP tool layer: dispatch tables per proton-cli tool family.

Gating rules (structural, enforced here):
- Gated (mutating) actions with confirm=False run the CLI with --dry-run and
  return a preview envelope; nothing is changed.
- Gated actions with confirm=True run for real (no --dry-run).
- Reads never get --dry-run. Downloads are reads: they write only into a
  caller-named directory and touch no account state. The drafts actions
  drafts_list/drafts_get/drafts_create/reply_draft are in the same class:
  they touch only the Drafts folder (reversible, never delivered), so they
  never carry --dry-run either. drafts_update is also ungated under D1's
  trade-off (it rewrites the stored body in place, with no version to go back
  to) and never carries --dry-run; drafts_send and drafts_delete are gated
  like send.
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
    _filter_rail_error,
    _limit_error,
    _map_filter,
    _paging_error,
    _paging_flags,
    _paging_scope_error,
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
    "_mailbox_tree",
    "_mailbox_ref_list",
    "_mailbox_fields_error",
    "_mailbox_row",
    "_drive_paths_error",
    "_drive_filter_argv",
    "MAILBOX_KINDS",
    "MAILBOX_ACTIONS",
    "DRIVE_FOLDER_ACTIONS",
    "MAILBOX_REF_CAP",
    "DRIVE_PATH_CAP",
    "_attach_shape_error",
    "_attach_gate",
    "_attach_files_error",
    "_attach_paths",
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
    (a stringified path, a boolean, a number) is a shape refusal, never
    treated as no attachments."""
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


def _attach_paths(action: str, params: dict) -> tuple[list[str] | None, str | None]:
    """The shared attach chain for the composing actions (design §8 item 18).

    Shape (presence-keyed: an absent key or an explicit empty list is plain),
    containment gate, regular-file check, then the per-call total-size cap.
    Returns (resolved paths, error); absent or empty yields ([], None), so
    the caller can key the 300 s upload budget on a non-empty path list.
    Every refusal carries the action prefix so the wording is identical
    across the four composing actions (send, drafts_create, reply_draft,
    drafts_update).
    """
    if "attach" not in params:
        return [], None
    err = _attach_shape_error(params["attach"])
    if err:
        return None, f"{action}: {err}"
    paths, err = _attach_gate(params["attach"])
    if err:
        return None, f"{action}: {err}"
    err = _attach_files_error(paths)
    if err:
        return None, f"{action}: {err}"
    try:
        total = sum(os.path.getsize(p) for p in paths)
    except OSError as exc:  # vanished between isfile and stat
        return None, f"{action}: attachment vanished during validation: {exc}"
    if total > MAX_ATTACH_TOTAL_BYTES:  # D3: 209_715_200
        return None, (
            f"{action}: attachments total {total} bytes exceeds the "
            f"{MAX_ATTACH_TOTAL_BYTES}-byte cap"
        )
    return paths, None


# --- drafts actions: the shared ref check and the body chain (D8 order) ------
#
# The five ungated drafts actions validate their own shapes and never run the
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


MAIL_FORMAT_ACTIONS = frozenset({"send", "drafts_create", "reply_draft", "drafts_update"})
FORMAT_VALUES = ("text", "html")

# --- recipients parity (design §5 rule 5, §6) --------------------------------
#
# `to` takes a string (one recipient) or an array; `cc` and `bcc` are arrays.
# The tool layer normalises all three to lists before building argv. An array
# is the whole list; a string is a one-element list. An empty array is legal
# and emits no flag on the composing actions (on a reply an empty Cc/Bcc adds
# nothing to the derived lists). 100 entries at most across the three
# combined.
RECIPIENT_KEYS = (("to", "--to"), ("cc", "--cc"), ("bcc", "--bcc"))
RECIPIENT_CAP = 100


def _recipient_list_error(action: str, key: str, value) -> tuple[list[str] | None, str | None]:
    """Validate and normalise one recipient parameter to a list of strings.

    A bare string is one recipient (for `to` only; `cc` and `bcc` are arrays);
    an array is the list. Every entry must be a non-empty string with visible
    characters (an empty or whitespace-only entry parses to no recipient in the
    CLI, which trims entries, and would silently clear a list). Non-string,
    non-list values are refused, never coerced.
    """
    if key == "to" and isinstance(value, str):
        if not value.strip():
            return None, f"{action}: '{key}' must be a non-empty recipient address"
        return [value], None
    if not isinstance(value, list):
        expected = (
            "a string or a list of strings" if key == "to" else "a list of strings"
        )
        return None, (
            f"{action}: '{key}' must be {expected}, got {type(value).__name__}"
        )
    bad = [v for v in value if not isinstance(v, str) or not v.strip()]
    if bad:
        return None, (
            f"{action}: every '{key}' entry must be a non-empty string, got: "
            + ", ".join(type(v).__name__ for v in bad[:3])
        )
    return list(value), None


def _recipient_lists(action: str, params: dict) -> tuple[dict[str, list[str]] | None, str | None]:
    """Normalise the recipient params present into lists of strings.

    Returns ({key: [addresses]}, None) with absent keys omitted, or (None,
    error). Enforces the combined cap of 100 entries across to/cc/bcc.
    """
    lists: dict[str, list[str]] = {}
    for key, _flag in RECIPIENT_KEYS:
        if key not in params:
            continue
        items, err = _recipient_list_error(action, key, params[key])
        if err:
            return None, err
        lists[key] = items
    total = sum(len(items) for items in lists.values())
    if total > RECIPIENT_CAP:
        return None, (
            f"{action} accepts at most {RECIPIENT_CAP} recipients across "
            f"'to', 'cc' and 'bcc', got {total}"
        )
    return lists, None


def _recipient_flags(lists: dict[str, list[str]]) -> list[str]:
    """The `--to`/`--cc`/`--bcc` flags for the normalised lists, in that fixed
    order, one flag per address. An empty list emits no flag."""
    flags: list[str] = []
    for key, flag in RECIPIENT_KEYS:
        for address in lists.get(key, []):
            flags += [flag, address]
    return flags


# --- cross-action parameter scope (design §5 rule 10) ------------------------
#
# Per-parameter clauses with explicit allowed-action sets, never one blanket
# allowlist: shipped multi-action keys (`body_path` on drafts_create and
# reply_draft, `refs` on trash/move/label/unlabel/mark and the mailbox
# actions, `format` scoped by _format_error against MAIL_FORMAT_ACTIONS) are
# legitimate and must never be swept up by a generic "only these actions"
# rule. PR A lands this hook beside the paging check; PR C adds the `attach`
# clause and PR B adds `permanent`, `detach` and the drafts_delete filter
# refusal.


ATTACH_ACTIONS = frozenset(
    {"send", "drafts_create", "reply_draft", "drafts_update"}
)

DRAFTS_DELETE_REF_CAP = 150


def _detach_error(action: str, detach) -> str | None:
    """Shape check for `detach`: a list of non-empty strings (attachment
    names or ids, passed verbatim to --detach; not paths, not gate-checked)."""
    if not isinstance(detach, list):
        return (
            f"{action}: 'detach' must be a list of attachment names or ids, "
            f"got {type(detach).__name__}"
        )
    bad = [d for d in detach if not isinstance(d, str) or not d]
    if bad:
        return (
            f"{action}: 'detach' items must be non-empty strings, got: "
            + ", ".join(type(d).__name__ for d in bad[:3])
        )
    return None


def _drafts_delete_refs_error(action: str, params: dict) -> str | None:
    """Rule 9: drafts_delete `refs` is present, a list, non-empty, at most 150
    entries, every entry a non-empty string (deliberately stricter than the
    shipped `_refs_error`, which also accepts ints)."""
    if "refs" not in params:
        return f"{action} requires 'refs' (a list of draft ids)"
    refs = params["refs"]
    if not isinstance(refs, list):
        return (
            f"{action}: 'refs' must be a list of draft ids, "
            f"got {type(refs).__name__}"
        )
    if not refs:
        return f"{action} requires at least one draft id in 'refs'"
    bad = [r for r in refs if not isinstance(r, str) or not r]
    if bad:
        return (
            f"{action}: every 'refs' entry must be a non-empty string, got: "
            + ", ".join(type(r).__name__ for r in bad[:3])
        )
    if len(refs) > DRAFTS_DELETE_REF_CAP:
        return (
            f"{action} accepts at most {DRAFTS_DELETE_REF_CAP} draft ids per "
            f"call, got {len(refs)}"
        )
    return None


def _draft_preview_row(row: dict) -> dict:
    """The drafts_delete listing row shape: id, subject, from_address, time,
    num_attachments; absent keys omitted (the _mailbox_row precedent)."""
    return {
        k: row[k]
        for k in ("id", "subject", "from_address", "time", "num_attachments")
        if k in row
    }


def _cross_action_param_error(action: str, params: dict) -> str | None:
    """Refuse a parameter the target action cannot honour.

    Per-parameter clauses with explicit allowed sets. PR C lands the `attach`
    clause; PR B adds `permanent`, `detach` (including the `attach` clause's
    `drafts_update` member) and the `drafts_delete` filter refusal.
    """
    if "attach" in params and action not in ATTACH_ACTIONS:
        return (
            f"{action}: 'attach' does not apply to this action; attach is "
            "accepted on send, drafts_create, reply_draft and drafts_update"
        )
    if "detach" in params and action != "drafts_update":
        return (
            f"{action}: 'detach' does not apply to this action; detach is "
            "accepted on drafts_update only"
        )
    if "permanent" in params and action != "drafts_delete":
        return (
            f"{action}: 'permanent' does not apply to this action; permanent "
            "is accepted on drafts_delete only"
        )
    if action == "drafts_delete" and ("filter" in params or "all" in params):
        return (
            f"{action}: 'filter' and 'all' do not apply to drafts_delete; "
            "pass the draft ids in 'refs' (a filter would trash drafts the "
            "membership check never saw and the preview never showed)"
        )
    return None


# --- folder management: mail folders/labels and drive folders (design §3) ----
#
# One action per CLI argv shape. The mail tree noun comes from `kind`: folders
# and labels are the same command with a different noun (the CLI builds both
# trees from one function), so five actions cover both. Every reference a
# caller gives is resolved against one list read before the mutation runs
# (D6), so only ids reach argv and a name can never resolve differently inside
# the CLI than it did in the preview.

MAILBOX_KINDS = {"folder": "folders", "label": "labels"}
MAILBOX_REF_CAP = 100
DRIVE_PATH_CAP = 50

MAILBOX_ACTIONS = frozenset(
    {"mailbox_create", "mailbox_update", "mailbox_delete", "mailbox_reorder"}
)
DRIVE_FOLDER_ACTIONS = frozenset({"create", "move", "copy", "rename"})

# Drive's narrowing flags, in the order design §3.1 prints them. `recursive`
# and `all` are bare switches; the rest take a value.
DRIVE_FILTER_VALUE_FLAGS = (
    ("keyword", "--keyword"),
    ("pattern", "--pattern"),
    ("larger_than", "--larger-than"),
    ("smaller_than", "--smaller-than"),
    ("older_than", "--older-than"),
    ("newer_than", "--newer-than"),
    ("scope", "--scope"),
)
DRIVE_FILTER_KEYS = tuple(k for k, _ in DRIVE_FILTER_VALUE_FLAGS) + (
    "recursive",
    "all",
    "limit",
)
# Keys that name a selection. `recursive` only widens one and `limit` only
# caps it, so neither can stand alone (design §3.3 step 1).
DRIVE_SELECTION_KEYS = tuple(k for k, _ in DRIVE_FILTER_VALUE_FLAGS)

DRIVE_WHOLE_DRIVE_NOTE = (
    "`all: true` is set with no narrowing key: the selection is the whole "
    "drive. Check the preview's count and ids before approving."
)


def _mailbox_tree(params: dict) -> tuple[str | None, str | None]:
    """Resolve `kind` to the CLI's tree noun; ('folders'|'labels', None)."""
    kind = params.get("kind")
    if not isinstance(kind, str) or kind not in MAILBOX_KINDS:
        return None, (
            "'kind' must be 'folder' or 'label' (which tree the action "
            f"targets), got {kind!r}"
        )
    return MAILBOX_KINDS[kind], None


def _mailbox_ref_list(action: str, params: dict) -> tuple[list[str] | None, str | None]:
    """The reference list for delete/reorder: `refs`, or `ref` as a one-item
    alias. Strings only (names and ids), non-empty, capped at 100 (D9)."""
    if "refs" in params:
        refs = params["refs"]
        if not isinstance(refs, list):
            return None, (
                f"{action}: 'refs' must be a list of references, "
                f"got {type(refs).__name__}"
            )
        items = list(refs)
    elif "ref" in params:
        items = [params["ref"]]
    else:
        return None, f"{action} requires 'refs' (a list of references) or 'ref'"
    if not items:
        return None, f"{action} requires at least one reference"
    bad = [r for r in items if not isinstance(r, str) or not r.strip()]
    if bad:
        return None, (
            f"{action}: every reference must be a non-empty string, got: "
            + ", ".join(type(r).__name__ for r in bad[:3])
        )
    if len(items) > MAILBOX_REF_CAP:
        return None, (
            f"{action} accepts at most {MAILBOX_REF_CAP} references per call, "
            f"got {len(items)}"
        )
    return items, None


def _mailbox_row(row: dict) -> dict:
    """The preview's row shape: {id, name, path, color}, absent keys omitted
    (a label has no path; design §3.4)."""
    return {k: row[k] for k in ("id", "name", "path", "color") if k in row}


def _mailbox_fields_error(action: str, params: dict, folder: bool) -> str | None:
    """Type checks for the fields create and update pass through to CLI flags.

    A present-but-empty name is refused rather than silently dropped (design
    §3.3 step 3); `parent`/`notify` never reach a label's argv (the caller's
    tree check runs first).
    """
    if "name" in params:
        name = params["name"]
        if not isinstance(name, str) or not name.strip():
            return f"{action}: 'name' must be a non-empty string"
    if "color" in params:
        color = params["color"]
        if not isinstance(color, str) or not color.strip():
            return (
                f"{action}: 'color' must be a non-empty string "
                "(an accent name or #RRGGBB)"
            )
    if folder and "parent" in params:
        parent = params["parent"]
        if not isinstance(parent, str) or not parent.strip():
            return (
                f"{action}: 'parent' must be a non-empty folder id or name "
                "('none' for the top level)"
            )
    if "notify" in params and not isinstance(params["notify"], bool):
        return f"{action}: 'notify' must be a boolean"
    return None


def _drive_paths_error(action: str, paths) -> tuple[list[str] | None, str | None]:
    """`paths` shape: a list of absolute ('/'-leading) paths, at most 50."""
    if paths is None:
        return [], None
    if not isinstance(paths, list):
        return None, (
            f"{action}: 'paths' must be a list of drive paths, "
            f"got {type(paths).__name__}"
        )
    bad = [p for p in paths if not isinstance(p, str) or not p.startswith("/")]
    if bad:
        return None, (
            f"{action}: every 'paths' entry must be an absolute drive path "
            f"starting with '/', got {bad[0]!r}"
        )
    if len(paths) > DRIVE_PATH_CAP:
        return None, (
            f"{action} accepts at most {DRIVE_PATH_CAP} paths per call, "
            f"got {len(paths)}"
        )
    return list(paths), None


def _drive_filter_argv(
    action: str, filt: dict, has_paths: bool
) -> tuple[list[str], dict | None, str | None, str | None]:
    """Map a drive `filter` object to its CLI flags, echoed, with the rail.

    Returns (argv flags, echo, note, error). Key order follows design §3.1;
    a path-less filter must name a selection, `recursive` and `limit` alone
    are refused, `limit` must be positive (0 is the CLI's no-cap value), and
    a filtered call defaults to --limit 150 (the CLI's own default).
    """
    unknown = [k for k in filt if k not in DRIVE_FILTER_KEYS]
    if unknown:
        return [], None, None, (
            f"{action}: unknown 'filter' key(s): {', '.join(sorted(unknown))}; "
            "allowed: " + ", ".join(DRIVE_FILTER_KEYS)
        )
    if filt.get("all") is not None and not isinstance(filt.get("all"), bool):
        return [], None, None, (
            f"{action}: filter 'all' must be a boolean, "
            f"got {type(filt['all']).__name__}"
        )
    argv: list[str] = []
    echo: dict = {}
    for key, flag in DRIVE_FILTER_VALUE_FLAGS:
        value = filt.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            return [], None, None, (
                f"{action}: filter '{key}' must be a string, "
                f"got {type(value).__name__}"
            )
        argv += [flag, value]
        echo[key] = value
    if filt.get("recursive") is not None:
        if not isinstance(filt["recursive"], bool):
            return [], None, None, (
                f"{action}: filter 'recursive' must be a boolean, "
                f"got {type(filt['recursive']).__name__}"
            )
        if filt["recursive"]:
            argv.append("--recursive")
            echo["recursive"] = True
    limit = filt.get("limit")
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int):
            return [], None, None, (
                f"{action}: filter 'limit' must be an integer, "
                f"got {type(limit).__name__}"
            )
        if limit <= 0:
            return [], None, None, (
                f"{action}: filter 'limit' must be positive (0 is the CLI's "
                "no-cap value and would act on an unbounded selection; use "
                "'all': true to say so explicitly)"
            )

    narrowed = any(
        isinstance(filt.get(k), str) and filt.get(k) for k in DRIVE_SELECTION_KEYS
    )
    selects_all = filt.get("all") is True
    if not has_paths and not narrowed and not selects_all:
        return [], None, None, (
            f"{action}: a filter with no 'paths' must name a selection "
            "(keyword, pattern, larger_than, smaller_than, older_than, "
            "newer_than, scope, or all: true); 'recursive' and 'limit' only "
            "modify one"
        )

    note = None
    if selects_all:
        argv.append("--all")
        echo["all"] = True
        if not narrowed:
            note = DRIVE_WHOLE_DRIVE_NOTE
    elif limit is not None:
        argv += ["--limit", str(limit)]
        echo["limit"] = limit
    else:
        argv += ["--limit", str(DEFAULT_BULK_LIMIT)]
        echo["limit"] = DEFAULT_BULK_LIMIT
    return argv, echo, note, None


class MailTool(_BaseTool):
    """Actions on `proton mail`."""

    GATED_ACTIONS = frozenset(
        {
            "send", "move", "label", "unlabel", "mark", "trash", "drafts_send",
            "drafts_delete",
            "mailbox_create", "mailbox_update", "mailbox_delete", "mailbox_reorder",
        }
    )
    FORMAT_ACTIONS = MAIL_FORMAT_ACTIONS

    def _param_scope_error(self, action: str, params: dict) -> str | None:
        """Refuse parameters the action cannot honour, before anything runs.

        Paging is an allowlist: an action that does not page refuses it. The
        cross-action check runs beside it (design §5 rule 10), not in place of
        it.
        """
        err = _paging_scope_error(action, params)
        if err:
            return err
        return _cross_action_param_error(action, params)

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
        there has to force it with ``--html=false``. `drafts_update` may
        target a stored HTML body, so it also forces ``--html=false`` when
        ``format: text`` is supplied.
        """
        value = params.get("format")
        if value == "html":
            return ["--html"]
        if value == "text" and action in ("reply_draft", "drafts_update"):
            return ["--html=false"]
        return []

    def _read(self, action: str, params: dict) -> dict:
        if action == "mailboxes_list":
            # The account's own folders or labels, by kind: one list command
            # per tree, the same read the reference resolution uses.
            tree, err = _mailbox_tree(params)
            if err:
                return self._validation_error(err)
            return self._run(["mail", "settings", tree, "list"])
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
            err = _paging_error(action, params) or _filter_rail_error(action, params)
            if err:
                return self._validation_error(err)
            if "filter" in params:
                args += _map_filter(params["filter"])
            args += _paging_flags(params)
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
            err = _paging_error(action, params) or _filter_rail_error(action, params)
            if err:
                return self._validation_error(err)
            if "filter" in params:
                args += _map_filter(params["filter"])
            args += _paging_flags(params)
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
            # subject passes to argv (the CLI does not require one). At least
            # one recipient across to/cc/bcc is required (design §5 rule 5):
            # a Cc-only message is legal.
            lists, err = _recipient_lists(action, params)
            if err:
                return self._validation_error(err)
            if not any(lists.values()):
                return self._validation_error(
                    "drafts_create requires at least one recipient across "
                    "'to', 'cc' and 'bcc'"
                )
            subject = params.get("subject")
            if subject is None or not isinstance(subject, str):
                return self._validation_error(
                    "drafts_create requires 'subject' (a string; it may be empty)"
                )
            stdin_text, err = _drafts_body_chain(action, params)
            if err:
                return self._validation_error(err)
            paths, err = _attach_paths(action, params)
            if err:
                return self._validation_error(err)
            args = ["mail", "drafts", "create"]
            args += _recipient_flags(lists)
            args += ["--subject", str(subject), "--body", "-"]
            args += self._format_flags(action, params)
            args += [f"--attach={p}" for p in paths]
            return self._run(
                args,
                stdin_text=stdin_text,
                timeout=300 if paths else None,
            )
        if action == "reply_draft":
            # Message-level reply saved as a draft: the id check first, then
            # the everyone shape, then the recipient shape, then the body
            # chain (D8's parameter-shape-first order, parity with
            # drafts_create). A reply derives its To/Cc/Bcc; supplied lists
            # add to or replace them on the CLI side (design §3.4).
            err = _drafts_ref_error(action, params)
            if err:
                return self._validation_error(err)
            if "everyone" in params and not isinstance(params["everyone"], bool):
                return self._validation_error(
                    f"{action}: 'everyone' must be a boolean, "
                    f"got {type(params['everyone']).__name__}"
                )
            lists, err = _recipient_lists(action, params)
            if err:
                return self._validation_error(err)
            stdin_text, err = _drafts_body_chain(action, params)
            if err:
                return self._validation_error(err)
            paths, err = _attach_paths(action, params)
            if err:
                return self._validation_error(err)
            args = ["mail", "messages", "reply", "--draft", "--body", "-"]
            args += self._format_flags(action, params)
            args += _recipient_flags(lists)
            args += [f"--attach={p}" for p in paths]
            if params.get("everyone"):
                args.append("--everyone")
            # The ref comes last: flags first, then `--`, then positionals.
            args.append("--")
            args.append(params["id"])
            return self._run(
                args,
                stdin_text=stdin_text,
                timeout=300 if paths else None,
            )
        if action == "drafts_update":
            # The partial-overlay editor (design §3.1, §5-§6). Ungated: it
            # takes the _read path only, and every mutating argv carries --yes
            # (D1). Local validation runs before any CLI call; the membership
            # read is the last pre-flight, and its failure rides through
            # untagged.
            err = _drafts_ref_error(action, params)
            if err:
                return self._validation_error(err)
            if "subject" in params and not isinstance(params["subject"], str):
                return self._validation_error(
                    f"{action}: 'subject' must be a string, got "
                    f"{type(params['subject']).__name__}"
                )
            lists, err = _recipient_lists(action, params)
            if err:
                return self._validation_error(err)
            has_body = "body" in params or "body_path" in params
            if "format" in params and not has_body:
                return self._validation_error(
                    f"{action}: 'format' requires a body in the same call "
                    "(pass 'body' or 'body_path')"
                )
            stdin_text = None
            if has_body:
                stdin_text, err = _drafts_body_chain(action, params)
                if err:
                    return self._validation_error(err)
            paths, err = _attach_paths(action, params)
            if err:
                return self._validation_error(err)
            detach: list[str] = []
            if "detach" in params:
                err = _detach_error(action, params["detach"])
                if err:
                    return self._validation_error(err)
                detach = list(params["detach"])
            has_mutable = (
                any(
                    k in params
                    for k in (
                        "subject", "to", "cc", "bcc", "body", "body_path", "format",
                    )
                )
                or bool(paths)
                or bool(detach)
            )
            if not has_mutable:
                return self._validation_error(
                    f"{action} requires at least one of 'subject', 'to', 'cc', "
                    "'bcc', 'body', 'body_path', 'format', or a non-empty "
                    "'attach' or 'detach'"
                )
            _rows, failure = self._drafts_membership(action, [params["id"]])
            if failure is not None:
                return failure
            args = ["mail", "drafts", "update", "--yes"]
            if "subject" in params:
                args += ["--subject", params["subject"]]
            for key, flag in RECIPIENT_KEYS:
                if key not in lists:
                    continue
                if lists[key]:
                    for address in lists[key]:
                        args += [flag, address]
                else:
                    # An empty value clears the list while the flag still
                    # counts as set (`--cc=` parses to no recipients).
                    args.append(f"{flag}=")
            args += [f"--attach={p}" for p in paths]
            for item in detach:
                args += ["--detach", item]
            if has_body:
                args += ["--body", "-"]
            args += self._format_flags(action, params)
            args += ["--", params["id"]]
            return self._run(
                args,
                stdin_text=stdin_text,
                timeout=300 if paths else None,
            )
        raise ValueError(f"unknown read action {action!r} for mail")

    def _drafts_membership(
        self, action: str, refs: list[str]
    ) -> tuple[list[dict] | None, dict | None]:
        """One `mail drafts list --limit 0` read, matched by id (§5 rule 1).

        Returns (preview rows, None) or (None, result). A failed or
        unparseable listing read is returned unchanged, never reported as a
        refusal (an empty row set must not read as "your draft does not
        exist"). A ref absent from the listing refuses with its id and
        "not a draft".
        """
        res = self._run(["mail", "drafts", "list", "--limit", "0"])
        if not res.get("success"):
            return None, res
        data = res.get("data")
        rows = data.get("drafts") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return None, res
        by_id = {
            str(r.get("id")): r for r in rows if isinstance(r, dict) and "id" in r
        }
        resolved: list[dict] = []
        for ref in refs:
            row = by_id.get(ref)
            if row is None:
                return None, self._validation_error(
                    f"{action}: {ref!r} is not a draft (not found in the "
                    "Drafts listing); drafts_list shows draft ids"
                )
            resolved.append(_draft_preview_row(row))
        return resolved, None

    def _preview_extra(
        self, action: str, params: dict, preview: dict, extra: dict | None
    ) -> dict | None:
        """Drafts-delete preview fields (design §7): permanent at the top
        level, and the operational next_step wording on a successful preview.
        """
        if action != "drafts_delete":
            return extra
        permanent = params.get("permanent") is True
        out = dict(extra or {})
        out["permanent"] = permanent
        if preview.get("success") and not preview.get("validation"):
            out["next_step"] = (
                "Nothing changed. Ask user to approve, then call again with "
                "confirm=true; "
                + (
                    "confirming cannot be undone."
                    if permanent
                    else "the drafts move to Trash and can be restored."
                )
            )
        return out

    # -- mail folders and labels (design §3.1-§3.4) --------------------------

    def _mailbox_read(self, tree: str) -> tuple[list | None, dict | None]:
        """One list read of the chosen tree: (rows, None) or (None, result).

        A read that ran and failed is returned untagged (the download
        pre-flight precedent): the CLI's own error, never a validation
        failure. A success the wrapper cannot parse is the same kind of
        answer and is handed back rather than guessed at.
        """
        res = self._run(["mail", "settings", tree, "list"])
        if not res.get("success"):
            return None, res
        data = res.get("data")
        rows = data.get(tree) if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return None, res
        return rows, None

    def _match_ref(self, tree: str, ref: str, rows: list) -> tuple[dict | None, dict | None]:
        """Resolve one reference: full id first, then case-insensitive name.

        No match is a not_found validation refusal; two matches an ambiguous
        one carrying the candidate ids (design §3.3 step 4, D6).
        """
        thing = "folder" if tree == "folders" else "label"
        by_id = [r for r in rows if isinstance(r, dict) and r.get("id") == ref]
        matches = by_id or [
            r
            for r in rows
            if isinstance(r, dict)
            and str(r.get("name", "")).casefold() == ref.casefold()
        ]
        if len(matches) == 1:
            return matches[0], None
        if not matches:
            kind = "folder" if tree == "folders" else "label"
            err = self._validation_error(
                f"no {thing} matches {ref!r} (by id or name); "
                f"mailboxes_list with kind '{kind}' shows the ids"
            )
            err["reason"] = "not_found"
            return None, err
        ids = [str(r.get("id")) for r in matches]
        err = self._validation_error(
            f"{ref!r} matches {len(matches)} {thing}s ({', '.join(ids)}); "
            "use the id"
        )
        err["reason"] = "ambiguous"
        err["candidates"] = ids
        return None, err

    def _resolve_refs(
        self, tree: str, refs: list[str]
    ) -> tuple[list[dict] | None, dict | None]:
        """Resolve every reference against one list read."""
        rows, failure = self._mailbox_read(tree)
        if failure is not None:
            return None, failure
        resolved: list[dict] = []
        for ref in refs:
            row, err = self._match_ref(tree, ref, rows)
            if err is not None:
                return None, err
            resolved.append(row)
        return resolved, None

    def _mailbox_mutate(self, action: str, params: dict, dry_run: bool) -> dict:
        tree, err = _mailbox_tree(params)
        if err:
            return self._validation_error(err)
        folder = tree == "folders"
        if not folder:
            # Labels do not nest and are not a landing place for mail, so the
            # folder-only switches are refused rather than dropped (D3).
            for key in ("parent", "notify"):
                if key in params:
                    return self._validation_error(
                        f"{action}: '{key}' applies to folders only "
                        "(labels do not nest and are not a landing place for mail)"
                    )
        if action == "mailbox_create":
            return self._mailbox_create(tree, folder, params, dry_run)
        if action == "mailbox_update":
            return self._mailbox_update(tree, folder, params, dry_run)
        if action == "mailbox_delete":
            return self._mailbox_delete(tree, params, dry_run)
        if action == "mailbox_reorder":
            return self._mailbox_reorder(tree, params, dry_run)
        raise ValueError(f"unknown gated action {action!r} for mail")

    def _mailbox_create(self, tree: str, folder: bool, params: dict, dry_run: bool) -> dict:
        """`create --name NAME [--color C] [--parent F] [--notify=<bool>]`.

        No positionals, so no `--`. `--notify` is emitted whenever the caller
        passes it (the CLI's own default is true); `--color` is a pass-through
        (absent, the CLI applies its default accent, D11).
        """
        if "name" not in params:
            return self._validation_error("mailbox_create requires a non-empty 'name'")
        err = _mailbox_fields_error("mailbox_create", params, folder)
        if err:
            return self._validation_error(err)
        name = params["name"]
        args = ["mail", "settings", tree, "create", "--name", name]
        if "color" in params:
            args += ["--color", params["color"]]
        if folder and "parent" in params:
            args += ["--parent", params["parent"]]
        if folder and "notify" in params:
            args.append(f"--notify={'true' if params['notify'] else 'false'}")
        res = self._run(args, dry_run=dry_run)
        out = dict(res)
        requested = {"name": name}
        # `color` applies to both trees, so it is echoed for a label too;
        # `parent`/`notify` are folder-only and never reach a label's argv.
        if "color" in params:
            requested["color"] = params["color"]
        if folder:
            for key in ("parent", "notify"):
                if key in params:
                    requested[key] = params[key]
        out["requested"] = requested
        return out

    def _mailbox_update(self, tree: str, folder: bool, params: dict, dry_run: bool) -> dict:
        """`update [--name N] [--color C] [--parent F|none] [--notify=<bool>] -- ID`.

        The positional is the resolved id, never the caller's name: the CLI
        looks the positional up as a label id verbatim (fact 5, §3.1).
        """
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            return self._validation_error(
                "mailbox_update requires 'ref' (the folder or label id, or its name)"
            )
        fields = [k for k in ("name", "color", "parent", "notify") if k in params]
        if not fields:
            return self._validation_error(
                "mailbox_update requires at least one of 'name', 'color', "
                "'parent', 'notify'"
            )
        err = _mailbox_fields_error("mailbox_update", params, folder)
        if err:
            return self._validation_error(err)
        rows, failure = self._mailbox_read(tree)
        if failure is not None:
            return failure
        row, err_res = self._match_ref(tree, ref, rows)
        if err_res is not None:
            return err_res
        args = ["mail", "settings", tree, "update"]
        if "name" in params:
            args += ["--name", params["name"]]
        if "color" in params:
            args += ["--color", params["color"]]
        if folder and "parent" in params:
            args += ["--parent", params["parent"]]
        if folder and "notify" in params:
            # The CLI acts only on a flag it saw changed (`c.Changed`), so the
            # value is always spelled out: `--notify=false` alone would leave
            # notify true as a silent no-op (design §3.1).
            args.append(f"--notify={'true' if params['notify'] else 'false'}")
        args += ["--", str(row.get("id", ref))]
        res = self._run(args, dry_run=dry_run)
        out = dict(res)
        out["resolved_row"] = _mailbox_row(row)
        out["requested"] = {k: params[k] for k in fields}
        return out

    def _mailbox_delete(self, tree: str, params: dict, dry_run: bool) -> dict:
        """`delete -- ID...` with resolved ids; `--yes` on the real run only.

        The CLI classes a delete as Forever and refuses without `--yes` under
        `--no-input`; the wrapper adds the flag itself, so an agent cannot
        skip the consent by omitting it (D5). The preview passes nothing: the
        CLI consults consent only on the real path (S08).
        """
        refs, err = _mailbox_ref_list("mailbox_delete", params)
        if err:
            return self._validation_error(err)
        resolved, failure = self._resolve_refs(tree, refs)
        if failure is not None:
            return failure
        ids = [str(r.get("id", "")) for r in resolved]
        args = ["mail", "settings", tree, "delete", "--", *ids]
        res = self._run(
            args, dry_run=dry_run, extra_flags=None if dry_run else ["--yes"]
        )
        out = dict(res)
        out["resolved_rows"] = [_mailbox_row(r) for r in resolved]
        return out

    def _mailbox_reorder(self, tree: str, params: dict, dry_run: bool) -> dict:
        """`reorder [--alphabetical] -- ID...`; refs xor alphabetical.

        Proton keeps one sequence per list, so naming items from different
        parents is the CLI's own refusal; the wrapper resolves the refs but
        never reorders them (design §3.3 step 3).
        """
        alphabetical = params.get("alphabetical")
        if alphabetical is not None and not isinstance(alphabetical, bool):
            return self._validation_error(
                "mailbox_reorder: 'alphabetical' must be a boolean"
            )
        has_refs = "refs" in params or "ref" in params
        if alphabetical is True and has_refs:
            return self._validation_error(
                "mailbox_reorder names references or passes 'alphabetical', not both"
            )
        if alphabetical is True:
            return self._run(
                ["mail", "settings", tree, "reorder", "--alphabetical", "--"],
                dry_run=dry_run,
            )
        refs, err = _mailbox_ref_list("mailbox_reorder", params)
        if err:
            return self._validation_error(err)
        resolved, failure = self._resolve_refs(tree, refs)
        if failure is not None:
            return failure
        ids = [str(r.get("id", "")) for r in resolved]
        args = ["mail", "settings", tree, "reorder", "--", *ids]
        res = self._run(args, dry_run=dry_run)
        out = dict(res)
        # The CLI's answer carries the ids in the resulting order; when it
        # does, the preview lists the rows in that order rather than the
        # caller's (design §3.4).
        data = res.get("data")
        order: list = resolved
        if isinstance(data, dict) and isinstance(data.get("ids"), list):
            by_id = {str(r.get("id")): r for r in resolved}
            order = [by_id[str(i)] for i in data["ids"] if str(i) in by_id]
            seen = {str(r.get("id")) for r in order}
            order += [r for r in resolved if str(r.get("id")) not in seen]
        out["resolved_rows"] = [_mailbox_row(r) for r in order]
        return out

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

    def _drafts_delete(self, params: dict, dry_run: bool) -> dict:
        """Gated draft deletion (design D2, §6-§7).

        Defaults to Trash (`mail messages trash --yes -- REF...`, restorable);
        `permanent: true` calls `mail drafts delete --yes -- REF...`, which no
        Proton client can undo. Both argvs carry --yes, and refs are deduped
        before the membership read and the call (matching kit.Select), so the
        preview rows, the argv and `data.missing` all line up.
        """
        action = "drafts_delete"
        err = _drafts_delete_refs_error(action, params)
        if err:
            return self._validation_error(err)
        if "permanent" in params and not isinstance(params["permanent"], bool):
            return self._validation_error(
                f"{action}: 'permanent' must be a boolean, got "
                f"{type(params['permanent']).__name__}"
            )
        permanent = params.get("permanent", False)
        unique = list(dict.fromkeys(params["refs"]))
        rows, failure = self._drafts_membership(action, unique)
        if failure is not None:
            return failure
        if permanent:
            args = ["mail", "drafts", "delete", "--yes", "--", *unique]
        else:
            args = ["mail", "messages", "trash", "--yes", "--", *unique]
        res = self._run(args, dry_run=dry_run)
        out = dict(res)
        if dry_run:
            # The preview rows join the runner result; a failed dry run (a
            # deny policy in particular) carries no preview.drafts.
            if res.get("success"):
                out["drafts"] = rows
            return out
        data = out.get("data")
        if out.get("success") and isinstance(data, dict):
            data = dict(data)
            data["drafts"] = rows
            reported = data.get("ids")
            reported_ids = (
                {str(i) for i in reported} if isinstance(reported, list) else set()
            )
            data["missing"] = [r for r in unique if r not in reported_ids]
            out["data"] = data
            count = data.get("count")
            out["applied"] = (
                not isinstance(count, bool)
                and isinstance(count, (int, float))
                and int(count) == len(unique)
            )
        return out

    def _mutate(self, action: str, params: dict, dry_run: bool = False) -> dict:
        if action in MAILBOX_ACTIONS:
            return self._mailbox_mutate(action, params, dry_run)
        if action == "send":
            # At least one recipient across To, Cc and Bcc (design §5 rule 5,
            # matching the CLI's Content.HasRecipients): a Cc-only message is
            # legal, so `to` is no longer required on its own.
            lists, err = _recipient_lists(action, params)
            if err:
                return self._validation_error(err)
            if not any(lists.values()):
                return self._validation_error(
                    "send requires at least one recipient across 'to', 'cc' and 'bcc'"
                )
            subject, body = params.get("subject"), params.get("body")
            if subject is None:
                return self._validation_error("send requires 'subject'")
            if not isinstance(body, str) or not body:
                return self._validation_error(
                    "send requires a non-empty 'body' (piped over stdin)"
                )
            paths, err = _attach_paths(action, params)
            if err:
                return self._validation_error(err)
            timeout = 300 if paths else None  # an empty list adds no attachments
            args = ["mail", "messages", "send"]
            args += _recipient_flags(lists)
            args += ["--subject", str(subject), "--body", "-"]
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

        if action == "drafts_delete":
            return self._drafts_delete(params, dry_run)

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
            # mark's direction is positional: it has to follow the verb.
            args += argv_extra
        if refs:
            args += [str(r) for r in refs]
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
        # The action's own flag goes on once, whichever scope selected the
        # messages. Doing this per branch is how a filter-scoped label lost
        # its --label while the refs-scoped one kept it.
        if action != "mark":
            args += argv_extra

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

    GATED_ACTIONS = frozenset(
        {"upload", "trash", "create", "move", "copy", "rename"}
    )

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
        if action in DRIVE_FOLDER_ACTIONS:
            return self._drive_folder(action, params, dry_run)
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

    # -- drive folders (design §3.1-§3.4) ------------------------------------

    def _drive_folder(self, action: str, params: dict, dry_run: bool) -> dict:
        if action == "create":
            return self._drive_create(params, dry_run)
        if action == "rename":
            return self._drive_rename(params, dry_run)
        return self._drive_relocate(action, params, dry_run)

    def _drive_create(self, params: dict, dry_run: bool) -> dict:
        """`drive items create -- PATH`, idempotent by pre-check (D7).

        The CLI's plan appends the leaf path unconditionally and turns the
        server's already-exists answer into a refusal (S15), so a repeat
        create's outcome would be unprobed; one `get` first turns it into a
        clean short-circuit that also supplies the existing folder's id.
        """
        path = params.get("path")
        if not isinstance(path, str) or not path.startswith("/"):
            return self._validation_error(
                "create requires 'path' (an absolute drive folder path "
                "starting with '/')"
            )
        check = self._run(["drive", "items", "get", path])
        if check.get("success"):
            data = check.get("data")
            item = data if isinstance(data, dict) else {}
            if str(item.get("type", "")).lower() == "file":
                # A file at the path is a conflict, not a folder to report:
                # without the pre-check the CLI would plan the creation and
                # the server would answer with a folder-exists refusal (S15).
                return {
                    "success": False,
                    "conflict": True,
                    "error": (
                        f"create: a file already exists at {path!r}; refusing "
                        "to create a folder over it"
                    ),
                }
            out = {
                "success": True,
                "applied": False,
                "already_exists": True,
                "data": {
                    "action": "created",
                    "count": 0,
                    "dry_run": bool(dry_run),
                    "kind": "folder",
                    "name": path,
                },
            }
            if item.get("link_id"):
                out["ids"] = [str(item["link_id"])]
            return out
        if not (
            check.get("exit_code") == 3 or check.get("meaning") == "not-found"
        ):
            # Anything but a clean not-found is the CLI's own error, untagged:
            # a read ran, so the validation tag's invariant does not hold.
            return check
        return self._run(["drive", "items", "create", "--", path], dry_run=dry_run)

    def _drive_rename(self, params: dict, dry_run: bool) -> dict:
        """`drive items update --name NAME -- PATH`.

        Renaming is `update --name`, not a verb of its own (D10); the name is
        a bare name, so a '/' is refused before the CLI sees it.
        """
        path = params.get("path")
        if not isinstance(path, str) or not path.startswith("/"):
            return self._validation_error(
                "rename requires 'path' (an absolute drive item path "
                "starting with '/')"
            )
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return self._validation_error("rename requires a non-empty 'name'")
        if "/" in name:
            return self._validation_error(
                "rename: 'name' is a bare name, so it cannot contain '/' "
                "(move the item instead)"
            )
        res = self._run(
            ["drive", "items", "update", "--name", name, "--", path],
            dry_run=dry_run,
        )
        out = dict(res)
        out["requested_name"] = name
        return out

    def _drive_relocate(self, action: str, params: dict, dry_run: bool) -> dict:
        """`drive items move|copy --into DEST [FILTER] -- PATH...`.

        Paths and a filter selection are both accepted (D8); a path-less
        filter must name a selection, `limit` must be positive, a filtered
        call carries the 150 cap rail, and `all: true` runs only on the
        confirm call (D14).
        """
        into = params.get("into")
        if not isinstance(into, str) or not into.startswith("/"):
            return self._validation_error(
                f"{action} requires 'into' (an absolute destination folder "
                "path starting with '/')"
            )
        paths, err = _drive_paths_error(action, params.get("paths"))
        if err:
            return self._validation_error(err)
        filt = params.get("filter")
        if filt is not None and not isinstance(filt, dict):
            return self._validation_error(
                f"{action}: 'filter' must be an object, got {type(filt).__name__}"
            )
        if not paths and filt is None:
            return self._validation_error(
                f"{action} requires 'paths' (a list of drive paths) or a "
                "'filter' selection"
            )
        flags: list[str] = []
        echo = None
        note = None
        if filt is not None:
            flags, echo, note, err = _drive_filter_argv(action, filt, bool(paths))
            if err:
                return self._validation_error(err)
            if filt.get("all") is True and not dry_run and params.get("confirm") is not True:
                return self._validation_error(
                    f"{action}: 'all': true covers an uncapped selection, so "
                    "the real run needs confirm=true (the preview call is "
                    "how the scope is seen)"
                )
        args = ["drive", "items", action, "--into", into, *flags, "--", *paths]
        res = self._run(args, dry_run=dry_run)
        out = dict(res)
        out["into"] = into
        if echo is not None:
            out["filter"] = echo
        if note:
            out["note"] = note
        return out


MAIL_TOOL = MailTool()
CALENDAR_TOOL = CalendarTool()
DRIVE_TOOL = DriveTool()
