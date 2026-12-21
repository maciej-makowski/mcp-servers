"""Shared tool-layer helpers, split out of tools.py to break a circular import.

photos.py needs _BaseTool/_result/_limit_error/_validation_error; tools.py
imports photos for PHOTOS_TOOL. Keeping the shared helpers here (importing
nothing from either module) makes every module importable directly:
base <- photos, base <- tools -> photos -> base (no cycle back into tools).

tools.py re-exports these names so `proton_mcp.tools._BaseTool` (etc.) keeps
working for existing callers.
"""

from __future__ import annotations

from . import runner

DEFAULT_BULK_LIMIT = 150

NEXT_STEP = "Nothing changed. Ask user to approve, then call again with confirm=true."

# Short-circuit wording for an idempotent action that found the target already
# there (drive create, design §3.3 step 3): the normal approval wording would
# invite a confirm call that changes nothing.
ALREADY_EXISTS_NEXT_STEP = "Nothing changed: the folder already exists."

# Dry-run argv check: the LAST_ARGV check is post-hoc -- it reads the runner's
# recorded argv *after* subprocess.run has returned, never during. A
# single-loop (non-threaded) MCP server therefore never races on it; if the
# server ever gains a thread pool, this check needs its own lock instead.
#
# Boolean CLI flags: read/unread/starred/has-attachments (and --all) are bare
# switches per `proton mail messages list --help` -- they take no value, so
# booleans are emitted as flag-present (a False value omits the flag), never
# as `--flag True`.
FILTER_FLAG_MAP = {
    "folder": "--folder",
    "from": "--from",
    "to": "--to",
    "subject": "--subject",
    "keyword": "--keyword",
    "after": "--after",
    "before": "--before",
    "older_than": "--older-than",
    "newer_than": "--newer-than",
    "limit": "--limit",
    "all": "--all",
}

# Bare-switch flags: emitted when truthy, omitted when falsy/None.
BOOLEAN_FILTER_FLAG_MAP = {
    "has_attachments": "--has-attachments",
    "read": "--read",
    "unread": "--unread",
    "starred": "--starred",
}

# Keys of a filter object (limit/all handled separately by bulk rails).
FILTER_ONLY_KEYS = [k for k in FILTER_FLAG_MAP if k not in ("limit", "all")]


def _map_filter(f: dict) -> list[str]:
    """Map a filter object's keys to CLI flags (snake_case -> kebab)."""
    argv: list[str] = []
    for key in FILTER_ONLY_KEYS:
        if key in f and f[key] is not None:
            argv += [FILTER_FLAG_MAP[key], str(f[key])]
    for key, flag in BOOLEAN_FILTER_FLAG_MAP.items():
        if f.get(key):
            argv.append(flag)  # bare switch: no value
    return argv


def _limit_error(f: dict) -> str | None:
    """Validate the 'limit' rail: must be a plain int (bool excluded) or absent."""
    limit = f.get("limit")
    if limit is None:
        return None
    if isinstance(limit, bool) or not isinstance(limit, int):
        return f"'limit' must be an integer, got {type(limit).__name__}"
    return None


# -- paging (list and search) ------------------------------------------------

PAGE_SIZE_MAX = 200

# Actions that page by adding --page/--limit to the argv.
PAGING_READ_ACTIONS = frozenset({"list", "search"})

# Actions that may carry the two parameters at all. drafts_list passes both
# through on its own terms (its adopted contract, including limit: 0), so it
# is in the allowlist but not in PAGING_READ_ACTIONS.
PAGING_ACTIONS = frozenset({"list", "search", "drafts_list"})


def _paging_scope_error(action: str, params: dict) -> str | None:
    """Refuse page/limit on any action outside the paging allowlist.

    Stated as an allowlist because the action set grows: an action that does
    not page must refuse the pair rather than accept it and drop it.
    """
    present = [k for k in ("page", "limit") if k in params]
    if not present or action in PAGING_ACTIONS:
        return None
    names = " and ".join(repr(k) for k in present)
    return f"{action}: {names} does not apply to this action; paging is accepted on list, search and drafts_list"


def _paging_error(action: str, params: dict) -> str | None:
    """Validate the two page parameters on the read actions (design §3.3)."""
    if action not in PAGING_READ_ACTIONS:
        return None
    if "page" in params:
        page = params["page"]
        if isinstance(page, bool) or not isinstance(page, int):
            return f"{action}: 'page' must be an integer, got {type(page).__name__}"
        if page < 0:
            return f"{action}: --page counts from zero: page must be 0 or more, got {page}"
    if "limit" in params:
        limit = params["limit"]
        if isinstance(limit, bool) or not isinstance(limit, int):
            return f"{action}: 'limit' must be an integer, got {type(limit).__name__}"
        if limit == 0:
            return (
                f"{action}: limit 0 is refused here: the CLI reads it as the whole "
                f"collection, which for this account is 47,895 messages in one answer. "
                f"Use a page size of 1 to {PAGE_SIZE_MAX}."
            )
        if limit < 0:
            return f"{action}: 'limit' must be positive, got {limit}"
        if limit > PAGE_SIZE_MAX:
            return f"{action}: 'limit' is a page size, at most {PAGE_SIZE_MAX}, got {limit}"
    return None


def _filter_rail_error(action: str, params: dict) -> str | None:
    """Refuse the filter keys that a read would accept and then drop."""
    if action not in PAGING_READ_ACTIONS:
        return None
    filt = params.get("filter") or {}
    if filt.get("limit") is not None:
        return (
            f"{action}: filter.limit does not page; set the top-level 'limit' "
            "as the page size on list and search"
        )
    if filt.get("all"):
        return (
            f"{action}: filter.all does not apply to list or search; the CLI "
            "registers no --all on a listing, so set 'limit' and 'page' instead"
        )
    return None


def _paging_flags(params: dict) -> list[str]:
    """The argv flags the two validated parameters imply (limit, then page)."""
    out: list[str] = []
    if params.get("limit") is not None:
        out += ["--limit", str(params["limit"])]
    if params.get("page") is not None:
        out += ["--page", str(params["page"])]
    return out


def _result(data: dict, **extra) -> dict:
    out = dict(data)
    out.update(extra)
    return out


DRY_RUN_FAILED_NEXT_STEP = (
    "Nothing changed. The dry-run failed: fix the cause (see preview) before retrying."
)

VALIDATION_FAILED_NEXT_STEP = (
    "Nothing changed and the CLI was never run: local validation failed. "
    "Fix the parameters (see preview), then call again."
)


def _is_validation_error(res: dict) -> bool:
    """Local (pre-CLI) validation failure, tagged by _validation_error."""
    return res.get("validation") is True


def _dry_run_envelope(action: str, preview: dict, extra: dict | None = None) -> dict:
    if _is_validation_error(preview):
        return {
            "success": False,
            "applied": False,
            "dry_run": True,
            "action": action,
            "preview": preview,
            "next_step": VALIDATION_FAILED_NEXT_STEP,
            **(extra or {}),
        }
    failed = not preview.get("success", False)
    already_exists = bool(preview.get("already_exists"))
    out = {
        "success": preview.get("success", False),
        "applied": False,
        "dry_run": True,
        "action": action,
        "preview": preview,
        "next_step": (
            DRY_RUN_FAILED_NEXT_STEP
            if failed
            else (ALREADY_EXISTS_NEXT_STEP if already_exists else NEXT_STEP)
        ),
    }
    if already_exists:
        # An idempotent short-circuit is a successful dry run, but it is not
        # an approval prompt: nothing would change on a confirm call.
        out["already_exists"] = True
    out.update(extra or {})
    return out


def _affected_count(data) -> int | None:
    """Pull an affected/count value from the CLI's JSON output, if present."""
    if not isinstance(data, dict):
        return None
    for key in ("affected", "affected_count", "count", "moved", "labeled", "trashed", "deleted"):
        if key in data and isinstance(data[key], (int, float)):
            return int(data[key])
    return None


def _refs_error(refs) -> str | None:
    """Validate a refs parameter before it is iterated into CLI argv.

    I1: a bare string refs="ca_1" must never be iterated per-character (that
    once fed ['c','a','_','1'] to a PERMANENT delete). refs must be a list;
    each item must be a str or int (strs kept as-is, ints stringified).
    """
    if not isinstance(refs, list):
        return f"'refs' must be a list of ids, got {type(refs).__name__}"
    bad = [r for r in refs if not isinstance(r, (str, int)) or isinstance(r, bool)]
    if bad:
        return "'refs' items must be strings or integers, got: " + ", ".join(
            f"{type(r).__name__}" for r in bad[:3]
        )
    return None


class _BaseTool:
    GATED_ACTIONS: frozenset[str] = frozenset()
    # Actions that accept the optional ``format`` body parameter. Empty by
    # default: a tool opts in and implements _format_error/_format_flags.
    FORMAT_ACTIONS: frozenset[str] = frozenset()

    def dispatch(self, action: str, params: dict | None = None, confirm: bool | None = None) -> dict:
        params = dict(params or {})
        if confirm is not None:
            params["confirm"] = confirm
        fmt_err = self._format_error(action, params)
        if fmt_err:
            # A gated action's refusal rides the same shape every other
            # pre-run refusal on that action produces: the result envelope
            # when the caller asked to act, the dry-run envelope otherwise.
            refusal = self._validation_error(fmt_err)
            if action not in self.GATED_ACTIONS:
                return refusal
            if bool(params.get("confirm", False)):
                return _result(refusal, applied=False, dry_run=False, action=action)
            return _dry_run_envelope(
                action, refusal, self._dry_run_extra(action, params, refusal)
            )
        scope_err = self._param_scope_error(action, params)
        if scope_err:
            refusal = self._validation_error(scope_err)
            if action not in self.GATED_ACTIONS:
                return refusal
            if bool(params.get("confirm", False)):
                return _result(refusal, applied=False, dry_run=False, action=action)
            return _dry_run_envelope(
                action, refusal, self._dry_run_extra(action, params, refusal)
            )
        if action not in self.GATED_ACTIONS:
            return self._read(action, params)
        confirm = bool(params.get("confirm", False))
        if confirm:
            res = self._mutate(action, params)
            return _result(
                res,
                # A tool may answer applied: false on a successful
                # short-circuit (drive create's already-exists path, design
                # §3.3 step 4); success alone would claim a change that never
                # happened.
                applied=res.get("applied", res.get("success", False)),
                dry_run=False,
                action=action,
            )
        res = self._mutate(action, params, dry_run=True)
        return _dry_run_envelope(
            action, res, self._dry_run_extra(action, params, res)
        )

    # -- internals overridden per family -------------------------------------

    def _read(self, action: str, params: dict) -> dict:  # pragma: no cover - abstract
        raise ValueError(f"unknown action {action!r} for {type(self).__name__}")

    def _mutate(self, action: str, params: dict, dry_run: bool = False) -> dict:  # pragma: no cover
        raise ValueError(f"unknown action {action!r} for {type(self).__name__}")

    def _param_scope_error(self, action: str, params: dict) -> str | None:
        """Refuse a parameter the action cannot honour, before anything runs."""
        return None

    def _format_error(self, action: str, params: dict) -> str | None:
        """Refuse a ``format`` the tool cannot honour; None means fine."""
        return None

    def _format_flags(self, action: str, params: dict) -> list[str]:
        """The argv flags a ``format`` value implies for this action."""
        return []

    def _format_echo(self, action: str, params: dict) -> dict | None:
        """The preview-envelope field for a format-carrying gated action."""
        if action in self.FORMAT_ACTIONS and isinstance(params.get("format"), str):
            return {"format": params["format"]}
        return None

    def _preview_extra(
        self, action: str, params: dict, preview: dict, extra: dict | None
    ) -> dict | None:
        """Hook for per-action preview-envelope extras; a no-op by default."""
        return extra

    def _dry_run_extra(
        self, action: str, params: dict, preview: dict
    ) -> dict | None:
        """The extra dict merged into a dry-run envelope: the format echo,
        plus any per-action preview extras (drafts_delete's permanent and
        next_step override)."""
        return self._preview_extra(
            action, params, preview, self._format_echo(action, params)
        )

    # -- shared helpers -------------------------------------------------------

    def _run(
        self,
        args: list[str],
        dry_run: bool = False,
        stdin_text: str | None = None,
        timeout: int | None = None,
        extra_flags: list[str] | None = None,
    ) -> dict:
        # Optional timeout seam: forward a non-default budget to the runner
        # (long-running download actions pass timeout=300); when absent, keep
        # the runner's own 60 s default intact for every existing caller.
        #
        # `extra_flags` is the same kind of seam for a global flag an action
        # needs (mailbox_delete's --yes on the real run only, design §3.4);
        # absent, the runner's argv layout is unchanged.
        kwargs: dict = {"stdin_text": stdin_text, "dry_run": dry_run}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if extra_flags is not None:
            kwargs["extra_flags"] = extra_flags
        res = runner.run(args, **kwargs)
        # Dry-run argv check: the runner prepends its persistent global flags
        # before the verb argv (--output json --no-input, plus --dry-run for
        # gated calls), so assert that prepended region as a whole prefix — a
        # post-hoc verification that a requested --dry-run actually reached
        # the argv the subprocess saw.
        if dry_run:
            prefix = [str(runner.PROTON_BIN), "--output", "json", "--no-input", "--dry-run"]
            if (runner.LAST_ARGV or [])[: len(prefix)] != prefix:
                raise RuntimeError(
                    "runner dropped --dry-run; refusing to proceed (dry-run argv check)."
                )
        return res

    def _validation_error(self, msg: str) -> dict:
        # Tagged so the dry-run envelope can word next_step correctly
        # (validation failed, CLI never ran).
        return {"success": False, "validation": True, "error": msg, "exit_code": None, "auth_required": False}
