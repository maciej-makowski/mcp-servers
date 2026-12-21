"""Tests for the MCP tools layer (all mocked subprocess, no network, no real proton)."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from proton_mcp import runner, tools

NEXT_STEP = "Nothing changed. Ask user to approve, then call again with confirm=true."


def _with_real_upload(tmp_path, params: dict) -> dict:
    """Upload needs a real local file; substitute a temp path when requested."""
    params = dict(params)
    if params.get("path") and not Path(params["path"]).exists():
        f = tmp_path / "f.txt"
        f.write_text("x")
        params["path"] = str(f)
    return params


def make_proc(stdout: str = '{"ok": true}', returncode: int = 0):
    from types import SimpleNamespace

    return SimpleNamespace(
        stdout=stdout.encode(), stderr=b"", returncode=returncode
    )


@pytest.fixture
def rec(monkeypatch, tmp_path):
    """Recorder over subprocess.run with a fake PROTON_BIN."""
    fake_bin = tmp_path / "proton"
    fake_bin.write_text("#!/bin/sh\ntrue\n")
    monkeypatch.setattr(runner, "PROTON_BIN", fake_bin)
    calls = {"argv": []}

    def fake_run(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        calls["argv"] = list(args)
        calls["input"] = input
        calls["timeout"] = timeout
        return calls.get("proc", make_proc())

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def tail_without_globals(argv: list[str]) -> list[str]:
    """Strip the runner's PREPENDED region — binary path, --output json
    --no-input, and --dry-run for gated calls — and return the verb argv."""
    assert argv[:4] == [str(runner.PROTON_BIN), "--output", "json", "--no-input"]
    argv = list(argv)[4:]
    if argv and argv[0] == "--dry-run":
        argv = argv[1:]
    return argv


def proc_json(payload: dict):
    import json

    return make_proc(stdout=json.dumps(payload))


# --- filter flag mapping ------------------------------------------------------


def test_filter_flag_mapping_snake_to_kebab(rec):
    tools.MAIL_TOOL.dispatch(
        "list", {"filter": {"has_attachments": True, "older_than": "30d"}}
    )
    args = tail_without_globals(rec["argv"])
    assert "--has-attachments" in args
    assert "--older-than" in args
    assert "30d" in args
    assert "--has_attachments" not in args
    assert "--older_than" not in args


def test_filter_keys_cover_contract(rec):
    f = {
        "folder": "Inbox",
        "from": "a@b.c",
        "to": "d@e.f",
        "subject": "hi",
        "keyword": "kw",
        "has_attachments": True,
        "read": True,
        "unread": True,
        "starred": True,
        "after": "2026-01-01",
        "before": "2026-02-01",
        "older_than": "2w",
        "newer_than": "1h",
    }
    tools.MAIL_TOOL.dispatch("list", {"filter": f})
    args = tail_without_globals(rec["argv"])
    for flag in [
        "--folder",
        "--from",
        "--to",
        "--subject",
        "--keyword",
        "--has-attachments",
        "--read",
        "--unread",
        "--starred",
        "--after",
        "--before",
        "--older-than",
        "--newer-than",
    ]:
        assert flag in args, flag


# --- reads: never --dry-run ----------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        (tools.MAIL_TOOL, "status", {}),
        (tools.MAIL_TOOL, "list", {}),
        (tools.MAIL_TOOL, "search", {"query": "x"}),
        (tools.MAIL_TOOL, "get", {"id": "42"}),
        (tools.CALENDAR_TOOL, "calendars", {}),
        (tools.CALENDAR_TOOL, "events_list", {}),
        (tools.CALENDAR_TOOL, "events_get", {"id": "42"}),
        (tools.DRIVE_TOOL, "list", {}),
        (tools.DRIVE_TOOL, "get", {"id": "42"}),
    ],
)
def test_reads_never_dry_run(rec, call):
    tool, action, params = call
    r = tool.dispatch(action, params)
    assert r["success"] is True
    assert "--dry-run" not in rec["argv"]
    assert runner.LAST_ARGV == rec["argv"]


# --- status/search remap to real CLI verbs --------------------------------------


def test_status_remaps_to_mail_messages_count(rec):
    """`status` doesn't exist in the CLI; remap to `mail messages count`."""
    tools.MAIL_TOOL.dispatch("status", {})
    assert tail_without_globals(rec["argv"]) == ["mail", "messages", "count"]


def test_status_with_folder_filter_maps_to_count_folder(rec):
    tools.MAIL_TOOL.dispatch("status", {"filter": {"folder": "Receipts"}})
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["mail", "messages", "count"]
    assert ["--folder", "Receipts"] == args[3:]


def test_status_ignores_non_folder_filter_keys(rec):
    """count only supports --folder; other filter keys don't apply."""
    tools.MAIL_TOOL.dispatch("status", {"filter": {"folder": "Inbox", "limit": 5}})
    assert tail_without_globals(rec["argv"]) == [
        "mail",
        "messages",
        "count",
        "--folder",
        "Inbox",
    ]


def test_search_remaps_to_list_keyword(rec):
    """The CLI has no `search` verb; search is `mail messages list --keyword`."""
    tools.MAIL_TOOL.dispatch("search", {"query": "invoice"})
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["mail", "messages", "list"]
    assert "--keyword" in args
    assert "invoice" in args


def test_search_requires_query(rec):
    r = tools.MAIL_TOOL.dispatch("search", {})
    assert r["success"] is False
    assert r["validation"] is True
    assert "query" in r["error"]


def test_search_with_filter_passthrough(rec):
    """Filter flags pass through verbatim."""
    tools.MAIL_TOOL.dispatch(
        "search", {"query": "invoice", "filter": {"folder": "all"}}
    )
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["mail", "messages", "list"]
    assert ["--keyword", "invoice", "--folder", "all"] == args[3:]


def test_search_refuses_filter_limit(rec):
    """filter.limit was validated and dropped on reads; it is refused now, and
    the top-level limit is the page size (proton-list-pagination-design D1-D4)."""
    res = tools.MAIL_TOOL.dispatch(
        "search", {"query": "invoice", "filter": {"limit": 50}}
    )
    assert res.get("validation") is True
    assert rec["argv"] == []


def test_read_with_confirm_param_ignores_it(rec):
    """Reads must not gain --dry-run even if a stray confirm key is present."""
    tools.MAIL_TOOL.dispatch("list", {"confirm": False})
    assert "--dry-run" not in rec["argv"]


# --- gating: confirm=False -> dry_run envelope ---------------------------------


@pytest.mark.parametrize(
    "tool,action,params",
    [
        (tools.MAIL_TOOL, "send", {"to": "x@y.z", "subject": "s", "body": "b"}),
        (tools.MAIL_TOOL, "move", {"refs": ["1"], "into": "Archive"}),
        (tools.MAIL_TOOL, "label", {"refs": ["1"], "label": "Work"}),
        (tools.MAIL_TOOL, "unlabel", {"refs": ["1"], "label": "Work"}),
        (tools.MAIL_TOOL, "mark", {"refs": ["1"], "read": True}),
        (tools.MAIL_TOOL, "trash", {"refs": ["1"]}),
        (tools.CALENDAR_TOOL, "events_create", {"title": "t", "start": "s", "end": "e"}),
        (tools.CALENDAR_TOOL, "events_delete", {"id": "42"}),
        (tools.DRIVE_TOOL, "upload", {"path": "/tmp/f.txt", "dir": "/dir"}),
        (tools.DRIVE_TOOL, "trash", {"refs": ["42"]}),
    ],
)
def test_gated_dry_run_envelope(rec, tmp_path, tool, action, params):
    rec["proc"] = proc_json({"affected": 1})
    params = _with_real_upload(tmp_path, params)
    r = tool.dispatch(action, dict(params, confirm=False))
    assert r["success"] is True
    assert r["applied"] is False
    assert r["dry_run"] is True
    assert r["action"] == action
    assert r["next_step"] == NEXT_STEP
    assert r["preview"] is not None
    assert "--dry-run" in rec["argv"]
    # Belt-and-braces: runner must not have dropped the flag.
    assert "--dry-run" in runner.LAST_ARGV


@pytest.mark.parametrize(
    "tool,action,params",
    [
        (tools.MAIL_TOOL, "send", {"to": "x@y.z", "subject": "s", "body": "b"}),
        (tools.MAIL_TOOL, "trash", {"refs": ["1"]}),
        (tools.CALENDAR_TOOL, "events_delete", {"id": "42"}),
        (tools.DRIVE_TOOL, "upload", {"path": "/tmp/f.txt", "dir": "/dir"}),
    ],
)
def test_gated_confirm_true_real_run(rec, tmp_path, tool, action, params):
    rec["proc"] = proc_json({"affected": 1})
    params = _with_real_upload(tmp_path, params)
    r = tool.dispatch(action, dict(params, confirm=True))
    assert "--dry-run" not in rec["argv"]
    assert r["applied"] is True
    assert r["dry_run"] is False


# --- dry-run argv check: RuntimeError if the runner drops --dry-run -------------


def test_dry_run_argv_check_runtime_error_if_flag_dropped(rec, monkeypatch):
    """The check asserts the runner's prepended region as a whole prefix
    ([bin, --output, json, --no-input, --dry-run]); a runner that drops the
    flag breaks the prefix and the call refuses."""
    def fake_run(args, **kw):
        # Simulate a runner that drops --dry-run from its recorded argv too.
        if "--dry-run" in args:
            args = [a for a in args if a != "--dry-run"]
            runner.LAST_ARGV = list(args)
        rec["argv"] = list(args)
        return make_proc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError):
        tools.MAIL_TOOL.dispatch("trash", {"refs": ["1"], "confirm": False})


# --- bulk rails -----------------------------------------------------------------


def test_bulk_explicit_refs_no_limit_injection(rec):
    rec["proc"] = proc_json({"affected": 2})
    r = tools.MAIL_TOOL.dispatch("trash", {"refs": ["1", "2"], "confirm": True})
    args = tail_without_globals(rec["argv"])
    assert "trash" in args and "1" in args and "2" in args
    assert "--limit" not in args
    assert r["applied"] is True
    assert r["affected_count"] == 2
    assert r["refs"] == ["1", "2"]


def test_bulk_filter_limit_default_150(rec):
    rec["proc"] = proc_json({"affected": 150})
    tools.MAIL_TOOL.dispatch(
        "trash", {"filter": {"subject": "spam"}, "confirm": True}
    )
    args = tail_without_globals(rec["argv"])
    i = args.index("--limit")
    assert args[i + 1] == "150"


def test_bulk_filter_explicit_limit_respected(rec):
    tools.MAIL_TOOL.dispatch(
        "trash", {"filter": {"limit": 5, "subject": "x"}, "confirm": True}
    )
    args = tail_without_globals(rec["argv"])
    i = args.index("--limit")
    assert args[i + 1] == "5"
    assert args.count("--limit") == 1


def test_bulk_all_requires_confirm(rec):
    rec["proc"] = proc_json({"affected": 999})
    r = tools.MAIL_TOOL.dispatch("trash", {"filter": {"all": True}, "confirm": False})
    assert r["applied"] is False and r["dry_run"] is True
    assert "--dry-run" in rec["argv"]

    r2 = tools.MAIL_TOOL.dispatch("trash", {"filter": {"all": True}, "confirm": True})
    assert "--dry-run" not in rec["argv"]
    assert r2["applied"] is True


def test_bulk_filter_echo_and_affected_count(rec):
    rec["proc"] = proc_json({"count": 7})
    r = tools.MAIL_TOOL.dispatch(
        "move", {"filter": {"folder": "Inbox", "older_than": "30d"}, "into": "Archive", "confirm": True}
    )
    assert r["applied"] is True
    assert r["affected_count"] == 7
    assert r["filter"] == {"folder": "Inbox", "older_than": "30d"}


def test_bulk_affected_count_absent_when_cli_omits_it(rec):
    rec["proc"] = make_proc(stdout='{"ok": true}')
    r = tools.MAIL_TOOL.dispatch("trash", {"refs": ["1"], "confirm": True})
    assert r["affected_count"] is None


def test_bulk_dry_run_also_respects_limit_default(rec):
    tools.MAIL_TOOL.dispatch("trash", {"filter": {"subject": "x"}, "confirm": False})
    args = tail_without_globals(rec["argv"])
    i = args.index("--limit")
    assert args[i + 1] == "150"


# --- validation errors -----------------------------------------------------------


def test_move_requires_into(rec):
    r = tools.MAIL_TOOL.dispatch("move", {"refs": ["1"], "confirm": True})
    assert r["success"] is False
    assert "into" in r["error"]
    assert rec["argv"] == []  # never invoked the CLI


def test_label_requires_label(rec):
    r = tools.MAIL_TOOL.dispatch("label", {"refs": ["1"], "confirm": True})
    assert r["success"] is False and "label" in r["error"]


def test_mark_requires_read_or_unread(rec):
    r = tools.MAIL_TOOL.dispatch("mark", {"refs": ["1"], "confirm": True})
    assert r["success"] is False


def test_bulk_needs_refs_or_filter(rec):
    r = tools.MAIL_TOOL.dispatch("trash", {"confirm": True})
    assert r["success"] is False


def test_upload_validates_local_path(rec, tmp_path):
    r = tools.DRIVE_TOOL.dispatch("upload", {"path": str(tmp_path / "nope.txt"), "dir": "/x", "confirm": True})
    assert r["success"] is False
    assert "not found" in r["error"]
    assert rec["argv"] == []


def test_upload_existing_path_uses_positional_args(rec, tmp_path):
    f = tmp_path / "real.txt"
    f.write_text("hi")
    rec["proc"] = proc_json({"id": "9"})
    r = tools.DRIVE_TOOL.dispatch("upload", {"path": str(f), "dir": "/docs", "confirm": True})
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["drive", "items", "upload"] and str(f) in args
    assert args[-1] == "/docs" and "--file" not in args and "--dir" not in args
    assert r["applied"] is True


def test_upload_if_exists_passthrough(rec, tmp_path):
    f = tmp_path / "real.txt"
    f.write_text("hi")
    rec["proc"] = proc_json({"id": "9"})
    r = tools.DRIVE_TOOL.dispatch(
        "upload", {"path": str(f), "dir": "/docs", "if_exists": "replace", "confirm": True}
    )
    args = tail_without_globals(rec["argv"])
    i = args.index("--if-exists")
    assert args[i + 1] == "replace"
    assert r["applied"] is True


def test_upload_if_exists_invalid_value_rejected(rec, tmp_path):
    f = tmp_path / "real.txt"
    f.write_text("hi")
    r = tools.DRIVE_TOOL.dispatch(
        "upload", {"path": str(f), "if_exists": "clobber", "confirm": True}
    )
    assert r["success"] is False
    assert "if_exists" in r["error"]
    assert rec["argv"] == []


# --- CLI timeout resolution (the offsite nightly's large uploads) -----------


def test_drive_upload_pins_1800s_timeout(rec, tmp_path):
    """Upload hands the runner an explicit 1800 s budget (the relay helpers'
    MCP-side contract); the argv itself is unchanged."""
    f = tmp_path / "big.bin"
    f.write_text("x")
    rec["proc"] = proc_json({"id": "9"})
    r = tools.DRIVE_TOOL.dispatch(
        "upload", {"path": str(f), "dir": "/docs", "confirm": True}
    )
    assert rec["timeout"] == 1800
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["drive", "items", "upload"] and str(f) in args
    assert args[-1] == "/docs" and "--file" not in args and "--dir" not in args
    assert r["applied"] is True


def test_env_timeout_reaches_subprocess_on_reads(rec, monkeypatch):
    """PROTON_CLI_TIMEOUT widens the budget for calls that carry no explicit
    timeout: a read action's subprocess runs at the env's seconds."""
    monkeypatch.setenv("PROTON_CLI_TIMEOUT", "99")
    tools.DRIVE_TOOL.dispatch("list", {"dir": "/docs"})
    assert rec["timeout"] == 99


def test_unset_env_keeps_60s_default(rec, monkeypatch):
    """No env var: byte-identical to the pre-change runner (60 s)."""
    monkeypatch.delenv("PROTON_CLI_TIMEOUT", raising=False)
    tools.DRIVE_TOOL.dispatch("list", {"dir": "/docs"})
    assert rec["timeout"] == 60


def test_explicit_timeout_beats_env(rec, monkeypatch):
    """An explicit timeout argument wins over PROTON_CLI_TIMEOUT."""
    monkeypatch.setenv("PROTON_CLI_TIMEOUT", "99")
    rec["proc"] = make_proc()
    runner.run(["mail", "messages", "list"], timeout=5)
    assert rec["timeout"] == 5


def test_malformed_env_falls_back_to_default(rec, monkeypatch):
    """Malformed or non-positive env values land on 60 (the download-budget
    helper's parsing rule): the wrapper never crashes on a bad env value."""
    for bad in ("nonsense", "0", "-5", "  "):
        monkeypatch.setenv("PROTON_CLI_TIMEOUT", bad)
        tools.DRIVE_TOOL.dispatch("list", {"dir": "/docs"})
        assert rec["timeout"] == 60


def test_drive_get_accepts_path_target(rec):
    rec["proc"] = proc_json({"name": "DESIGN-INDEX.md"})
    tools.DRIVE_TOOL.dispatch("get", {"path": "/hermes-designs/DESIGN-INDEX.md"})
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["drive", "items", "get"]
    assert args[3] == "/hermes-designs/DESIGN-INDEX.md"


# --- argv shape for key verbs -----------------------------------------------------


def test_mail_move_argv(rec):
    tools.MAIL_TOOL.dispatch("move", {"refs": ["5"], "into": "Archive", "confirm": True})
    args = tail_without_globals(rec["argv"])
    assert args[:4] == ["mail", "messages", "move", "5"]
    assert "--into" in args and "Archive" in args


def test_mark_read_argv(rec):
    tools.MAIL_TOOL.dispatch("mark", {"refs": ["5"], "read": True, "confirm": True})
    args = tail_without_globals(rec["argv"])
    assert args[:4] == ["mail", "messages", "mark", "read"]


def test_send_uses_stdin_for_body(rec):
    rec["proc"] = proc_json({"sent": True})
    tools.MAIL_TOOL.dispatch(
        "send", {"to": "x@y.z", "subject": "Hi", "body": "secret-body"}, confirm=True
    )
    args = tail_without_globals(rec["argv"])
    assert "secret-body" not in " ".join(args)
    assert rec["input"] is not None and "secret-body" in rec["input"]
    assert "x@y.z" in args and "--subject" in args and "Hi" in args


def test_calendar_events_create_argv(rec):
    rec["proc"] = proc_json({"id": "1"})
    tools.CALENDAR_TOOL.dispatch(
        "events_create",
        {"calendar": "Personal", "title": "Sync", "start": "2026-11-01T10:00:00Z", "end": "2026-11-01T11:00:00Z"},
        confirm=True,
    )
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["calendar", "events", "create"]
    for flag in ["--calendar", "--title", "--start", "--end"]:
        assert flag in args


def test_calendar_events_list_passes_calendar(rec):
    tools.CALENDAR_TOOL.dispatch("events_list", {"calendar": "Work"})
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["calendar", "events", "list"]
    assert "--calendar" in args and "Work" in args


def test_drive_list_and_trash_argv(rec):
    tools.DRIVE_TOOL.dispatch("list", {"dir": "/docs"})
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["drive", "items", "list"] and "/docs" in args and "--dir" not in args

    rec["argv"] = []
    tools.DRIVE_TOOL.dispatch("trash", {"refs": ["9"], "confirm": True})
    args = tail_without_globals(rec["argv"])
    assert args[:4] == ["drive", "items", "trash", "9"]


# --- drive list paging: optional --limit/--page (the relay's whole-folder +
# paged reads; the CLI counts pages from zero and treats limit 0 as "all") ----


def test_drive_list_paging_argv(rec):
    """Both params map to the CLI's flags: `--limit` then `--page` (the
    photos/drafts list flag order), after the dir positional."""
    tools.DRIVE_TOOL.dispatch(
        "list", {"dir": "/matrix-backups", "limit": 100, "page": 2}
    )
    assert tail_without_globals(rec["argv"]) == [
        "drive", "items", "list", "/matrix-backups", "--limit", "100", "--page", "2",
    ]


def test_drive_list_paging_absent_unchanged_argv(rec):
    """Neither param present: the argv is byte-identical to the pre-paging
    shape, with and without a dir positional."""
    tools.DRIVE_TOOL.dispatch("list", {"dir": "/docs"})
    assert tail_without_globals(rec["argv"]) == ["drive", "items", "list", "/docs"]
    tools.DRIVE_TOOL.dispatch("list", {})
    assert tail_without_globals(rec["argv"]) == ["drive", "items", "list"]


def test_drive_list_limit_zero_lists_whole_folder(rec):
    """limit 0 is legal (the CLI's '0 for all of them')."""
    tools.DRIVE_TOOL.dispatch("list", {"dir": "/matrix-backups", "limit": 0})
    args = tail_without_globals(rec["argv"])
    i = args.index("--limit")
    assert args[i + 1] == "0"
    assert "--page" not in args


def test_drive_list_page_zero_emitted(rec):
    """page 0 is an explicit first page and still reaches argv (a present 0
    is not treated as absent)."""
    tools.DRIVE_TOOL.dispatch("list", {"limit": 50, "page": 0})
    args = tail_without_globals(rec["argv"])
    assert args == ["drive", "items", "list", "--limit", "50", "--page", "0"]


@pytest.mark.parametrize(
    "params, needle",
    [
        ({"limit": -1}, "limit"),
        ({"page": -1}, "page"),
        ({"limit": "50"}, "limit"),
        ({"limit": 1.5}, "limit"),
        ({"limit": True}, "limit"),
        ({"page": "1"}, "page"),
        ({"page": 2.5}, "page"),
        ({"page": False}, "page"),
    ],
)
def test_drive_list_paging_validation(rec, params, needle):
    """Non-integer or negative paging params refuse with a structured
    validation error before the CLI runs (the CLI would refuse negatives
    itself, but never at the cost of a spent CLI call)."""
    r = tools.DRIVE_TOOL.dispatch("list", dict(params, dir="/matrix-backups"))
    assert r["success"] is False
    assert r["validation"] is True
    assert needle in r["error"]
    assert r["exit_code"] is None
    assert r["auth_required"] is False
    assert rec["argv"] == []


# --- unknown action ----------------------------------------------------------------


def test_unknown_action_raises(rec):
    with pytest.raises(ValueError):
        tools.MAIL_TOOL.dispatch("explode", {})


# --- review fixes: applied/success correctness ----------------------------------


def test_failed_real_run_sets_applied_false(rec):
    rec["proc"] = make_proc(stdout="boom", returncode=5)
    r = tools.MAIL_TOOL.dispatch("trash", {"refs": ["1"], "confirm": True})
    assert r["success"] is False
    assert r["applied"] is False


def test_unknown_exit_code_branch(rec):
    rec["proc"] = make_proc(stdout="weird", returncode=9)
    r = tools.MAIL_TOOL.dispatch("trash", {"refs": ["1"], "confirm": True})
    assert r["success"] is False
    assert r["exit_code"] == 9
    assert r["meaning"] is None
    assert "Unexpected exit code" in r["error"]
    assert r["applied"] is False


def test_failed_dry_run_envelope_not_success(rec):
    rec["proc"] = make_proc(stdout="bad", returncode=1)
    r = tools.MAIL_TOOL.dispatch("trash", {"refs": ["1"], "confirm": False})
    assert r["success"] is False
    assert r["applied"] is False
    assert r["dry_run"] is True
    assert "fix" in r["next_step"].lower()
    assert "approve" not in r["next_step"].lower()


def test_success_dry_run_envelope_invites_approval(rec):
    rec["proc"] = proc_json({"affected": 1})
    r = tools.MAIL_TOOL.dispatch("trash", {"refs": ["1"], "confirm": False})
    assert r["success"] is True
    assert r["next_step"] == NEXT_STEP


def test_empty_stdout_success_path(rec):
    rec["proc"] = make_proc(stdout="")
    r = tools.MAIL_TOOL.dispatch("trash", {"refs": ["1"], "confirm": True})
    assert r["success"] is True
    assert r["applied"] is True
    assert r["raw"] == ""


# --- boolean filter flags are bare switches -------------------------------------


def test_boolean_flags_have_no_value_string(rec):
    f = {
        "has_attachments": True,
        "read": True,
        "unread": True,
        "starred": True,
        "subject": "x",
    }
    tools.MAIL_TOOL.dispatch("list", {"filter": f})
    args = tail_without_globals(rec["argv"])
    for flag in ["--has-attachments", "--read", "--unread", "--starred"]:
        i = args.index(flag)
        assert i + 1 == len(args) or not args[i + 1] in ("True", "False"), (flag, args[i:i + 2])
    assert "True" not in args and "False" not in args


def test_boolean_flag_false_is_omitted(rec):
    tools.MAIL_TOOL.dispatch("list", {"filter": {"read": False, "starred": False, "subject": "x"}})
    args = tail_without_globals(rec["argv"])
    assert "--read" not in args and "--starred" not in args
    assert "--subject" in args


# --- null limit rails to default -------------------------------------------------


def test_null_limit_defaults_to_150(rec):
    tools.MAIL_TOOL.dispatch("trash", {"filter": {"subject": "x", "limit": None}, "confirm": True})
    args = tail_without_globals(rec["argv"])
    i = args.index("--limit")
    assert args[i + 1] == "150"


# --- missing id -> validation error, not KeyError --------------------------------


@pytest.mark.parametrize(
    "tool,action",
    [
        (tools.MAIL_TOOL, "get"),
        (tools.CALENDAR_TOOL, "events_get"),
        (tools.DRIVE_TOOL, "get"),
    ],
)
def test_missing_id_is_validation_error(rec, tool, action):
    r = tool.dispatch(action, {})
    assert r["success"] is False
    assert "id" in r["error"]
    assert rec["argv"] == []


# --- mark: explicit read/unread semantics ----------------------------------------


def test_mark_unread_true_uses_unread(rec):
    tools.MAIL_TOOL.dispatch("mark", {"refs": ["5"], "unread": True, "confirm": True})
    args = tail_without_globals(rec["argv"])
    assert args[:4] == ["mail", "messages", "mark", "unread"]


def test_mark_read_false_unread_true(rec):
    tools.MAIL_TOOL.dispatch("mark", {"refs": ["5"], "read": False, "unread": True, "confirm": True})
    args = tail_without_globals(rec["argv"])
    assert args[3] == "unread"


def test_mark_needs_a_true_flag(rec):
    r = tools.MAIL_TOOL.dispatch("mark", {"refs": ["5"], "read": False, "unread": False, "confirm": True})
    assert r["success"] is False


# --- drive download (read action) -------------------------------------------------


def test_drive_download_argv_shape(rec):
    rec["proc"] = make_proc(stdout="")
    r = tools.DRIVE_TOOL.dispatch("download", {"path": "/Documents/report.pdf", "dest_dir": "/tmp/out"})
    args = tail_without_globals(rec["argv"])
    assert args[:4] == ["drive", "items", "download", "/Documents/report.pdf"]
    i = args.index("--dest-dir")
    assert args[i + 1] == "/tmp/out"
    assert "--dry-run" not in rec["argv"]
    assert r["success"] is True


def test_drive_download_recursive(rec):
    tools.DRIVE_TOOL.dispatch(
        "download", {"path": "/Docs", "dest_dir": ".", "recursive": True, "force": True}
    )
    args = tail_without_globals(rec["argv"])
    assert "--recursive" in args and "--force" in args


def test_drive_download_requires_dest_dir(rec):
    r = tools.DRIVE_TOOL.dispatch("download", {"path": "/x"})
    assert r["success"] is False
    assert "dest_dir" in r["error"]
    assert rec["argv"] == []


def test_drive_download_requires_path(rec):
    r = tools.DRIVE_TOOL.dispatch("download", {"dest_dir": "."})
    assert r["success"] is False
    assert "path" in r["error"]


def test_drive_download_never_in_dispatched_dry_run(rec):
    tools.DRIVE_TOOL.dispatch("download", {"path": "/x", "dest_dir": ".", "confirm": False})
    assert "--dry-run" not in rec["argv"]


def test_drive_download_chmods_single_target(rec, tmp_path):
    dest = tmp_path / "out"
    dest.mkdir()
    target = dest / "report.pdf"
    target.write_bytes(b"x")
    target.chmod(0o600)
    rec["proc"] = make_proc(stdout="")
    r = tools.DRIVE_TOOL.dispatch("download", {"path": "/Documents/report.pdf", "dest_dir": str(dest)})
    assert r["success"] is True
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_drive_download_recursive_leaves_modes(rec, tmp_path):
    dest = tmp_path / "out"
    dest.mkdir()
    target = dest / "keep.bin"
    target.write_bytes(b"x")
    target.chmod(0o600)
    tools.DRIVE_TOOL.dispatch("download", {"path": "/Docs", "dest_dir": str(dest), "recursive": True})
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


# --- Task 4a polish: re-review fixes ----------------------------------------------

def test_refs_and_filter_not_combined(rec):
    """refs + filter together is ambiguous -> validation error, no CLI run."""
    r = tools.MAIL_TOOL.dispatch(
        "move", {"refs": ["1", "2"], "filter": {"folder": "Inbox"}, "into": "Archive", "confirm": True}
    )
    assert r["success"] is False
    assert r["exit_code"] is None
    assert "refs" in r["error"] and "filter" in r["error"]
    assert rec["argv"] == []


def test_filter_echo_includes_boolean_filters(rec):
    rec["proc"] = proc_json({"affected": 3})
    r = tools.MAIL_TOOL.dispatch(
        "move",
        {"filter": {"subject": "x", "read": True, "starred": True}, "into": "Archive", "confirm": True},
    )
    assert r["filter"]["subject"] == "x"
    assert r["filter"]["read"] is True
    assert r["filter"]["starred"] is True
    assert "unread" not in r["filter"]
    assert "has_attachments" not in r["filter"]


@pytest.mark.parametrize("limit", ["50", 1.5, True])
def test_non_int_limit_is_validation_error(rec, limit):
    r = tools.MAIL_TOOL.dispatch("trash", {"filter": {"subject": "x", "limit": limit}, "confirm": True})
    assert r["success"] is False
    assert r["exit_code"] is None
    assert "limit" in r["error"]
    assert rec["argv"] == []  # raw string never reaches argv


def test_non_int_limit_rejected_on_reads_too(rec):
    r = tools.MAIL_TOOL.dispatch("list", {"filter": {"limit": "50"}})
    assert r["success"] is False
    assert "limit" in r["error"]
    assert rec["argv"] == []


def test_int_limit_still_works(rec):
    rec["proc"] = proc_json({"affected": 5})
    r = tools.MAIL_TOOL.dispatch("trash", {"filter": {"subject": "x", "limit": 10}, "confirm": True})
    assert r["success"] is True
    args = tail_without_globals(rec["argv"])
    i = args.index("--limit")
    assert args[i + 1] == "10"


def test_dry_run_validation_failure_next_step_says_validation(rec):
    """Gated confirm=False + local validation error -> envelope says validation failed."""
    r = tools.MAIL_TOOL.dispatch("move", {"refs": ["1"]})  # missing 'into', no confirm
    assert r["success"] is False
    assert r["applied"] is False
    assert r["dry_run"] is True
    assert r["preview"]["error"]
    assert "validation" in r["next_step"].lower()
    assert "dry-run failed" not in r["next_step"].lower()
    assert rec["argv"] == []


# --- calendar CLI contract (verified against `proton calendar ... --help`) --------


def test_calendars_maps_to_settings_calendars_list(rec):
    """There is no `proton calendar calendars` command; the real list lives
    under `calendar settings calendars list`."""
    tools.CALENDAR_TOOL.dispatch("calendars", {})
    args = tail_without_globals(rec["argv"])
    assert args[:4] == ["calendar", "settings", "calendars", "list"]
    assert "--limit" not in args and "--page" not in args


def test_calendars_limit_page(rec):
    tools.CALENDAR_TOOL.dispatch("calendars", {"limit": 20, "page": 1})
    args = tail_without_globals(rec["argv"])
    i = args.index("--limit")
    assert args[i + 1] == "20"
    j = args.index("--page")
    assert args[j + 1] == "1"


def test_calendars_non_int_limit_rejected(rec):
    r = tools.CALENDAR_TOOL.dispatch("calendars", {"limit": "20"})
    assert r["success"] is False and "limit" in r["error"]
    assert rec["argv"] == []


def test_events_list_full_flag_map(rec):
    tools.CALENDAR_TOOL.dispatch(
        "events_list",
        {"after": "2026-04-01", "before": "2026-04-30", "calendar": "Work",
         "keyword": "dentist", "limit": 50, "page": 0},
    )
    args = tail_without_globals(rec["argv"])
    assert args[:3] == ["calendar", "events", "list"]
    for flag, val in [
        ("--after", "2026-04-01"), ("--before", "2026-04-30"),
        ("--calendar", "Work"), ("--keyword", "dentist"),
        ("--limit", "50"), ("--page", "0"),
    ]:
        i = args.index(flag)
        assert args[i + 1] == val


def test_events_list_non_int_limit_rejected(rec):
    r = tools.CALENDAR_TOOL.dispatch("events_list", {"limit": "50"})
    assert r["success"] is False and "limit" in r["error"]
    assert rec["argv"] == []


# --- attachment actions (design §5 items 1-15; items 16-17 in test_mcp_tools) ---
#
# All hermetic: monkeypatched runner, no network, no real Proton calls.
# Downloads run real directory mechanics against tmp paths; the default spool
# destination is repointed at a tmp dir so tests never touch
# /srv/mcp_files/receive.


@pytest.fixture
def tmp_dest(monkeypatch, tmp_path):
    """Point the attachment download default dest at a tmp dir."""
    dest = tmp_path / "receive"
    monkeypatch.setattr(tools, "DEFAULT_ATTACHMENT_DEST_DIR", str(dest))
    return dest


def _downloaded_payload(count: int = 0, **extra) -> dict:
    """The CLI's download-all JSON result (fact 6: kind, count, no name)."""
    payload = {"action": "downloaded", "count": count, "dry_run": False, "kind": "attachment"}
    payload.update(extra)
    return payload


def _download_sweep_cases() -> list[tuple[str, dict]]:
    """Every attachments_download / conversation_attachments_download argv
    variant exercised by this module's download tests (items 3-6, 9, 11)."""
    return [
        ("attachments_download", {"id": "abc123"}),
        ("attachments_download", {"id": "abc123", "attachment": "att-1", "force": True, "include_inline": True}),
        ("conversation_attachments_download", {"id": "conv9", "force": True}),
        ("attachments_download", {"id": "-abc123"}),
        ("attachments_download", {"id": "--abc123"}),
        ("attachments_download", {"id": "abc123", "attachment": "-weird"}),
        ("attachments_download", {"id": "abc123", "force": True}),
        ("attachments_download", {"id": "abc123", "include_inline": True}),
    ]


def test_attachments_list_argv_id_only(rec):
    """Item 1: exact argv — no flags, `--`, then the positional."""
    rec["proc"] = proc_json({"attachments": [], "count": 0})
    tools.MAIL_TOOL.dispatch("attachments_list", {"id": "abc123"})
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "attachments", "list", "--", "abc123",
    ]


def test_attachments_list_argv_include_inline_flag(rec):
    """Item 2: the flag after `list`, then the `--`, then the positional."""
    rec["proc"] = proc_json({"attachments": [], "count": 0})
    tools.MAIL_TOOL.dispatch("attachments_list", {"id": "abc123", "include_inline": True})
    args = tail_without_globals(rec["argv"])
    assert args[:5] == ["mail", "messages", "attachments", "list", "--include-inline"]
    assert args[5:] == ["--", "abc123"]


def test_attachments_download_argv_flags_first(rec, tmp_dest):
    """Item 3: flags-first argv — --dest-dir present, then `--`, then the
    positional."""
    rec["proc"] = proc_json(_downloaded_payload())
    tools.MAIL_TOOL.dispatch("attachments_download", {"id": "abc123"})
    args = tail_without_globals(rec["argv"])
    assert args == [
        "mail", "messages", "attachments", "download",
        "--dest-dir", str(tmp_dest), "--", "abc123",
    ]


def test_attachments_download_argv_attachment_and_force(rec, tmp_dest):
    """Items 4 + 11 (asserted here per the design): --force present,
    --include-inline absent even though the parameter was passed, both
    positionals after the `--` in order."""
    rec["proc"] = proc_json(_downloaded_payload(1, name="a.pdf"))
    tools.MAIL_TOOL.dispatch(
        "attachments_download",
        {"id": "abc123", "attachment": "att-1", "force": True, "include_inline": True},
    )
    args = tail_without_globals(rec["argv"])
    assert args == [
        "mail", "messages", "attachments", "download",
        "--dest-dir", str(tmp_dest), "--force", "--", "abc123", "att-1",
    ]
    assert "--include-inline" not in args


def test_conversation_attachments_download_argv_shape(rec, tmp_dest):
    """Item 5: `mail conversations attachments ...` argv, same flag positions
    and `--` placement."""
    rec["proc"] = proc_json(_downloaded_payload())
    tools.MAIL_TOOL.dispatch(
        "conversation_attachments_download", {"id": "conv9", "force": True}
    )
    args = tail_without_globals(rec["argv"])
    assert args == [
        "mail", "conversations", "attachments", "download",
        "--dest-dir", str(tmp_dest), "--force", "--", "conv9",
    ]


@pytest.mark.parametrize(
    "rid, att",
    [
        ("abc123", "-weird"),  # leading-dash attachment name
        ("-abc123", None),  # single-dash id
        ("--abc123", None),  # double-dash id
    ],
)
def test_attachment_refs_after_separator_land_as_positionals(rec, tmp_dest, rid, att):
    """Item 6: after the `--` every ref shape lands as a literal positional
    element; the region before the `--` stays exactly the wrapper's own flags
    (the CLI's shape-guessing never runs on these calls)."""
    rec["proc"] = proc_json(_downloaded_payload())
    params = {"id": rid}
    if att is not None:
        params["attachment"] = att
    tools.MAIL_TOOL.dispatch("attachments_download", params)
    args = tail_without_globals(rec["argv"])
    sep = args.index("--")
    assert args[:sep] == [
        "mail", "messages", "attachments", "download", "--dest-dir", str(tmp_dest),
    ]
    assert args[sep] == "--"
    assert args[sep + 1:] == ([rid, att] if att else [rid])


def test_attachments_download_default_dest_dir_emits_module_constant(rec, monkeypatch, tmp_path):
    """Item 7: omitting dest_dir emits the module constant's value in argv;
    the constant itself pins /srv/mcp_files/receive."""
    assert tools.DEFAULT_ATTACHMENT_DEST_DIR == "/srv/mcp_files/receive"  # the pin
    dest = tmp_path / "receive"
    monkeypatch.setattr(tools, "DEFAULT_ATTACHMENT_DEST_DIR", str(dest))  # hermetic stand-in
    rec["proc"] = proc_json(_downloaded_payload())
    tools.MAIL_TOOL.dispatch("attachments_download", {"id": "abc123"})
    args = tail_without_globals(rec["argv"])
    assert args[args.index("--dest-dir") + 1] == str(dest)  # the constant's value in argv


def test_attachments_download_dir_diff_reports_new_files_and_chmods(rec, monkeypatch, tmp_path):
    """Item 8: pre-seed dest_dir with an unrelated file and a colliding name;
    the fake CLI writes the "downloaded" files (collision renamed, as the CLI
    does). The diff reports exactly the new files, chmod lands 0644 on each,
    and .proton-cli-* residue is excluded from both the report and the chmod."""
    dest = tmp_path / "out"
    dest.mkdir()
    unrelated = dest / "notes.txt"
    unrelated.write_bytes(b"unrelated")
    unrelated.chmod(0o600)
    collision = dest / "invoice.pdf"
    collision.write_bytes(b"old-bytes")
    collision.chmod(0o600)

    def fake_cli(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        rec["argv"] = list(args)
        renamed = dest / "invoice (2).pdf"  # the CLI renames the collision
        renamed.write_bytes(b"new-invoice-bytes")
        sig = dest / "sig.png"
        sig.write_bytes(b"sig-bytes")
        residue = dest / ".proton-cli-77.tmp"  # a killed CLI skips its cleanup
        residue.write_bytes(b"partial-temp")
        residue.chmod(0o600)
        return proc_json(_downloaded_payload(2))

    monkeypatch.setattr(subprocess, "run", fake_cli)
    r = tools.MAIL_TOOL.dispatch("attachments_download", {"id": "abc123", "dest_dir": str(dest)})
    assert r["success"] is True
    assert [f["name"] for f in r["files"]] == ["invoice (2).pdf", "sig.png"]
    assert r["files"][0] == {"name": "invoice (2).pdf", "size": len(b"new-invoice-bytes")}
    assert r["files"][1]["size"] == len(b"sig-bytes")
    assert r["count"] == 2
    assert r["dest_dir"] == str(dest)
    assert "note" not in r
    assert stat.S_IMODE((dest / "invoice (2).pdf").stat().st_mode) == 0o644
    assert stat.S_IMODE((dest / "sig.png").stat().st_mode) == 0o644
    # Untouched files stay untouched: not reported, not chmod'd.
    assert stat.S_IMODE(unrelated.stat().st_mode) == 0o600
    assert unrelated.read_bytes() == b"unrelated"
    assert stat.S_IMODE(collision.stat().st_mode) == 0o600
    assert collision.read_bytes() == b"old-bytes"
    assert all(f["name"] != ".proton-cli-77.tmp" for f in r["files"])
    assert stat.S_IMODE((dest / ".proton-cli-77.tmp").stat().st_mode) == 0o600


def test_attachments_download_force_overwrite_lists_changed_file(rec, monkeypatch, tmp_path):
    """Item 9: a --force overwrite of a pre-existing target reports as
    changed (not new) and is still listed."""
    dest = tmp_path / "out"
    dest.mkdir()
    target = dest / "invoice.pdf"
    target.write_bytes(b"old-bytes")
    target.chmod(0o600)

    def fake_cli(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        rec["argv"] = list(args)
        target.write_bytes(b"brand-new-bytes")  # --force overwrite in place
        return proc_json(_downloaded_payload(1))

    monkeypatch.setattr(subprocess, "run", fake_cli)
    r = tools.MAIL_TOOL.dispatch(
        "attachments_download", {"id": "abc123", "dest_dir": str(dest), "force": True}
    )
    assert r["success"] is True
    assert r["files"] == [
        {"name": "invoice.pdf", "size": len(b"brand-new-bytes"), "changed": True}
    ]
    assert r["count"] == 1
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert "--force" in tail_without_globals(rec["argv"])


def test_attachments_download_partial_failure_files_kept_and_count_note(rec, monkeypatch, tmp_path):
    """Item 10: a CLI failure mid-loop keeps success:false with the partial
    file set (no applied key on reads); a success run whose diff count
    disagrees with data.count sets the direction-neutral note in both
    directions (inflated and deflated)."""
    dest = tmp_path / "out"
    dest.mkdir()

    # Partial failure: one file written before the CLI aborts.
    def failing_cli(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        rec["argv"] = list(args)
        (dest / "first.pdf").write_bytes(b"part-one")
        return make_proc(stdout="", returncode=5)

    monkeypatch.setattr(subprocess, "run", failing_cli)
    r = tools.MAIL_TOOL.dispatch("attachments_download", {"id": "abc123", "dest_dir": str(dest)})
    assert r["success"] is False
    assert r["exit_code"] == 5
    assert [f["name"] for f in r["files"]] == ["first.pdf"]
    assert r["count"] == 1
    assert stat.S_IMODE((dest / "first.pdf").stat().st_mode) == 0o644
    assert "applied" not in r
    assert "note" not in r  # the note is a success-run signal

    # Inflated: a concurrent spool writer adds a file between run and diff.
    def inflating_cli(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        rec["argv"] = list(args)
        (dest / "only.pdf").write_bytes(b"mine")
        (dest / "stray-by-other-container.txt").write_bytes(b"not mine")
        return proc_json(_downloaded_payload(1))

    monkeypatch.setattr(subprocess, "run", inflating_cli)
    r = tools.MAIL_TOOL.dispatch("attachments_download", {"id": "abc123", "dest_dir": str(dest)})
    assert r["success"] is True
    assert r["count"] == 2 and r["data"]["count"] == 1
    assert r["note"] == "the number of files differs from the CLI's reported count"

    # Deflated: the CLI planned two, one vanished between write and diff.
    def deflating_cli(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        rec["argv"] = list(args)
        (dest / "only2.pdf").write_bytes(b"mine")
        (dest / "stray-by-other-container.txt").unlink()
        return proc_json(_downloaded_payload(2))

    monkeypatch.setattr(subprocess, "run", deflating_cli)
    r = tools.MAIL_TOOL.dispatch("attachments_download", {"id": "abc123", "dest_dir": str(dest)})
    assert r["success"] is True
    assert r["count"] == 1 and r["data"]["count"] == 2
    assert "note" in r


def test_attachments_download_include_inline_omitted_when_attachment_set(rec, tmp_dest):
    """Item 11: with `attachment` given, --include-inline is omitted regardless
    of the parameter; without it, a truthy include_inline emits the flag."""
    rec["proc"] = proc_json(_downloaded_payload(1, name="a.pdf"))
    for include in (True, False):
        tools.MAIL_TOOL.dispatch(
            "attachments_download",
            {"id": "abc123", "attachment": "att-9", "include_inline": include},
        )
        assert "--include-inline" not in tail_without_globals(rec["argv"])
    tools.MAIL_TOOL.dispatch("attachments_download", {"id": "abc123", "include_inline": True})
    assert "--include-inline" in tail_without_globals(rec["argv"])


def test_run_timeout_seam_forwards_to_runner(rec, tmp_dest, monkeypatch):
    """Item 12: _run forwards its timeout kwarg to runner.run with the 60 s
    default intact for existing callers; both download actions pass
    timeout=300 through _run and the list actions use the default."""
    seen: list = []
    real_run = runner.run

    def spy_run(args, stdin_text=None, timeout=None, dry_run=False):
        seen.append(timeout)
        if timeout is None:
            return real_run(args, stdin_text=stdin_text, dry_run=dry_run)
        return real_run(args, stdin_text=stdin_text, dry_run=dry_run, timeout=timeout)

    monkeypatch.setattr(runner, "run", spy_run)

    # Direct forwarding through _run.
    tools.MAIL_TOOL._run(["probe"], timeout=300)
    assert seen == [300]

    # Downloads pass 300 (both families), visible at subprocess level too.
    rec["timeout"] = None
    tools.MAIL_TOOL.dispatch("attachments_download", {"id": "abc123"})
    assert seen[-1] == 300
    assert rec["timeout"] == 300
    tools.MAIL_TOOL.dispatch("conversation_attachments_download", {"id": "conv9"})
    assert seen[-1] == 300

    # Lists and existing callers keep the runner's own 60 s default.
    seen.clear()
    rec["timeout"] = None
    tools.MAIL_TOOL.dispatch("attachments_list", {"id": "abc123"})
    tools.MAIL_TOOL.dispatch("conversation_attachments_list", {"id": "conv9"})
    tools.MAIL_TOOL.dispatch("status", {})
    assert seen == [None, None, None]
    assert rec["timeout"] == 60


@pytest.mark.parametrize(
    "case, params, needle",
    [
        ("missing-id", {}, "id"),
        ("attachment-as-list", {"id": "abc123", "attachment": ["a.pdf"]}, "attachment"),
        ("empty-dest-dir", {"id": "abc123", "dest_dir": ""}, "dest_dir"),
        ("makedirs-failure", None, "dest_dir"),
    ],
)
def test_attachments_download_validation_errors(rec, tmp_path, case, params, needle):
    """Item 13: structured validation errors before any argv build: a
    missing id; attachment given as a list (a stringified list would smuggle
    itself into one argv element); the empty dest_dir string (aligned with
    the drive download's refusal); an un-creatable dest_dir naming the path.
    The CLI never runs."""
    if case == "makedirs-failure":
        blocked = tmp_path / "blocked"
        blocked.write_text("x")  # exists as a file: makedirs refuses
        params = {"id": "abc123", "dest_dir": str(blocked)}
    r = tools.MAIL_TOOL.dispatch("attachments_download", params)
    assert r["success"] is False
    assert r["validation"] is True
    assert needle in r["error"]
    if case == "makedirs-failure":
        assert str(blocked) in r["error"]
    assert r["exit_code"] is None
    assert r["auth_required"] is False
    assert rec["argv"] == []


def test_attachments_download_never_dry_run_sweep(rec, tmp_dest):
    """Item 14: downloads never receive --dry-run in any argv (sweep over
    every download case in this module)."""
    for action, params in _download_sweep_cases():
        rec["argv"] = []
        rec["proc"] = proc_json(_downloaded_payload())
        r = tools.MAIL_TOOL.dispatch(action, params)
        assert r["success"] is True, (action, params, r)
        assert rec["argv"], (action, params)
        assert "--dry-run" not in rec["argv"], (action, params)
        assert "--dry-run" not in (runner.LAST_ARGV or [])


def test_attachments_download_dest_dir_sweep(rec, tmp_dest):
    """Item 15: every download argv carries --dest-dir (explicit or the module
    default), so the CLI's write-into-CWD behavior is unreachable; the bare
    single-file --dest variant is never emitted (D5)."""
    for action, params in _download_sweep_cases():
        rec["argv"] = []
        rec["proc"] = proc_json(_downloaded_payload())
        tools.MAIL_TOOL.dispatch(action, params)
        assert "--dest-dir" in rec["argv"], (action, params)
        i = rec["argv"].index("--dest-dir")
        expected = params.get("dest_dir") or str(tmp_dest)
        assert rec["argv"][i + 1] == expected
        assert "--dest" not in tail_without_globals(rec["argv"])


# --- send with attachments (design §5 tests 1-12 and 14; test 13 lives in
# test_mcp_tools.py) ---
#
# All hermetic: monkeypatched runner, no network, no real Proton calls. The
# spool gate root and the size cap are repointed at tmp paths, so no test
# touches /srv/mcp_files/send and no test needs a 200 MiB fixture.


@pytest.fixture
def spool(monkeypatch, tmp_path):
    """Point the attach gate's spool root at a tmp dir (the module constants
    are read at call time, so monkeypatching works)."""
    root = tmp_path / "send"
    root.mkdir()
    monkeypatch.setattr(tools, "ATTACH_SPOOL_ROOT", root)
    return root


def _staged(root: Path, name: str, size: int = 4) -> Path:
    f = root / name
    f.write_bytes(b"x" * size)
    return f


def _sent_payload() -> dict:
    """The CLI's real-send JSON result (fact 6's Create shape, sent side)."""
    return {
        "action": "sent", "count": 1, "dry_run": False,
        "kind": "message", "name": "Hi", "ids": ["m123"],
    }


def _spy_on_runner(monkeypatch, seen: list):
    """Wrap runner.run recording the timeout it received (the sibling spec's
    seam-spy pattern)."""
    real_run = runner.run

    def spy_run(args, stdin_text=None, timeout=None, dry_run=False, **kw):
        seen.append(timeout)
        if timeout is None:
            return real_run(args, stdin_text=stdin_text, dry_run=dry_run, **kw)
        return real_run(args, stdin_text=stdin_text, dry_run=dry_run, timeout=timeout, **kw)

    monkeypatch.setattr(runner, "run", spy_run)


def test_send_plain_argv_carries_body_dash(rec):
    """Test 1: exact argv; the body rides stdin via `--body -`. The shipped
    branch carried no --body flag at all, and the CLI reads stdin only when
    the flag value is exactly `-`, so every send through the MCP exited 1
    with 'A body is required.'; this is that defect's regression test."""
    rec["proc"] = proc_json(_sent_payload())
    r = tools.MAIL_TOOL.dispatch(
        "send", {"to": "x@y.z", "subject": "Hi", "body": "secret-body"}, confirm=True
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "send", "--to", "x@y.z", "--subject", "Hi", "--body", "-",
    ]
    assert rec["input"] == "secret-body"
    assert r["success"] is True and r["applied"] is True


def test_send_attach_argv_shape(rec, spool):
    """Test 2: one staged file; the argv ends with `--attach=<resolved path>`
    after the body flag; no positional elements anywhere (the equals form
    binds each value at the token level)."""
    f = _staged(spool, "report.pdf")
    rec["proc"] = proc_json(_sent_payload())
    tools.MAIL_TOOL.dispatch(
        "send", {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": [str(f)]},
        confirm=True,
    )
    args = tail_without_globals(rec["argv"])
    assert args == [
        "mail", "messages", "send", "--to", "x@y.z", "--subject", "Hi",
        "--body", "-", f"--attach={f.resolve()}",
    ]
    assert rec["input"] == "b"


def test_send_attach_multiple_paths_order(rec, spool):
    """Test 3: two files; both `--attach=` flags present, in parameter
    order."""
    a = _staged(spool, "a.txt")
    b = _staged(spool, "b.txt")
    rec["proc"] = proc_json(_sent_payload())
    tools.MAIL_TOOL.dispatch(
        "send",
        {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": [str(a), str(b)]},
        confirm=True,
    )
    args = tail_without_globals(rec["argv"])
    assert f"--attach={a.resolve()}" in args
    assert f"--attach={b.resolve()}" in args
    assert args.index(f"--attach={a.resolve()}") < args.index(f"--attach={b.resolve()}")


def test_send_empty_attach_list_is_plain_send(rec, spool, monkeypatch):
    """Test 4: `attach: []` emits no --attach flags and keeps the default
    timeout; the 300 s budget binds to paths, not to the branch."""
    seen: list = []
    _spy_on_runner(monkeypatch, seen)
    rec["proc"] = proc_json(_sent_payload())
    tools.MAIL_TOOL.dispatch(
        "send", {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": []},
        confirm=True,
    )
    args = tail_without_globals(rec["argv"])
    assert not [a for a in args if a.startswith("--attach")]
    assert args == [
        "mail", "messages", "send", "--to", "x@y.z", "--subject", "Hi", "--body", "-",
    ]
    assert seen == [None]


def test_send_attach_containment_refusals(rec, spool, tmp_path):
    """Test 5: a path under a tmp dir outside the root; a `..` traversal
    string; a symlink inside the root pointing outside; each a structured
    validation error naming the path. The CLI never runs."""
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "f.txt"
    outside_file.write_text("x")
    link = spool / "link.txt"
    link.symlink_to(outside_file)  # inside the root, target outside
    for raw in (str(outside_file), f"{spool}/../f.txt", str(link)):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch(
            "send",
            {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": [raw]},
            confirm=True,
        )
        assert r["success"] is False, raw
        assert r["validation"] is True, raw
        assert "must live under" in r["error"], (raw, r["error"])
        assert raw in r["error"], raw  # the offending path is named
        assert r["exit_code"] is None and r["auth_required"] is False, raw
        assert rec["argv"] == [], raw


def test_send_attach_existence_refusals(rec, spool):
    """Test 6: a missing file refuses with the drive-upload wording ('local
    file not found'); the spool root itself and a directory refuse as 'not a
    regular file'."""
    sub = spool / "subdir"
    sub.mkdir()
    for raw, needle in (
        (str(spool / "missing.txt"), "local file not found"),
        (str(spool), "not a regular file"),
        (str(sub), "not a regular file"),
    ):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch(
            "send",
            {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": [raw]},
            confirm=True,
        )
        assert r["success"] is False, raw
        assert r["validation"] is True, raw
        assert needle in r["error"], (raw, r["error"])
        assert rec["argv"] == [], raw


def test_send_attach_cap_refusal_and_boundary(rec, spool, monkeypatch):
    """Test 7 (the cap monkeypatched small): one byte over refuses with the
    total and the cap named; exactly at the cap passes to argv."""
    monkeypatch.setattr(tools, "MAX_ATTACH_TOTAL_BYTES", 10)
    rec["proc"] = proc_json(_sent_payload())
    over = _staged(spool, "over.bin", 11)
    r = tools.MAIL_TOOL.dispatch(
        "send",
        {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": [str(over)]},
        confirm=True,
    )
    assert r["success"] is False and r["validation"] is True
    assert "11 bytes exceeds the 10-byte cap" in r["error"]
    assert rec["argv"] == []  # the CLI never runs

    at = _staged(spool, "at.bin", 10)  # exactly at the cap: passes
    tools.MAIL_TOOL.dispatch(
        "send",
        {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": [str(at)]},
        confirm=True,
    )
    assert f"--attach={at.resolve()}" in tail_without_globals(rec["argv"])


def test_send_body_required_validation(rec):
    """Test 8: body absent, empty string, and non-string each refuse as
    structured validation errors; the shipped observable contract (a send
    without a body fails) preserved, moved in front of the CLI."""
    for body in (None, "", 5):
        params = {"to": "x@y.z", "subject": "Hi"}
        if body is not None:
            params["body"] = body
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("send", params, confirm=True)
        assert r["success"] is False, body
        assert r["validation"] is True, body
        assert "non-empty 'body'" in r["error"], body
        assert rec["argv"] == [], body


def test_send_shape_error_on_bare_string_attach(rec, spool):
    """Test 9: `attach: \"<path>\"` refuses; a stringified path must never
    become one argv element (the _refs_error lesson at the boundary)."""
    f = _staged(spool, "real.pdf")
    r = tools.MAIL_TOOL.dispatch(
        "send", {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": str(f)},
        confirm=True,
    )
    assert r["success"] is False and r["validation"] is True
    assert "'attach' must be a list" in r["error"]
    assert "str" in r["error"]
    assert rec["argv"] == []


def test_send_attach_timeout_seam(rec, spool, monkeypatch):
    """Test 10: an attach-carrying send passes timeout=300 to the runner; a
    plain send passes no timeout (the 60 s default intact)."""
    seen: list = []
    _spy_on_runner(monkeypatch, seen)
    rec["proc"] = proc_json(_sent_payload())
    f = _staged(spool, "big.bin")
    tools.MAIL_TOOL.dispatch(
        "send", {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": [str(f)]},
        confirm=True,
    )
    assert seen[-1] == 300
    assert rec["timeout"] == 300

    rec["timeout"] = None
    tools.MAIL_TOOL.dispatch(
        "send", {"to": "x@y.z", "subject": "Hi", "body": "b"}, confirm=True
    )
    assert seen[-1] is None
    assert rec["timeout"] == 60  # the runner's own default intact


def test_send_resolved_path_in_argv(rec, spool):
    """Test 11: a symlink inside the root pointing deeper inside resolves, and
    the argv carries the resolved target; the path the CLI will actually
    read."""
    sub = spool / "sub"
    sub.mkdir()
    actual = sub / "actual.pdf"
    actual.write_bytes(b"x")
    link = spool / "link.pdf"
    link.symlink_to(actual)
    rec["proc"] = proc_json(_sent_payload())
    tools.MAIL_TOOL.dispatch(
        "send", {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": [str(link)]},
        confirm=True,
    )
    assert tail_without_globals(rec["argv"])[-1] == f"--attach={actual.resolve()}"


def _send_sweep_cases(spool: Path) -> list[dict]:
    """Every send argv variant exercised by this module's send tests."""
    plain = {"to": "x@y.z", "subject": "Hi", "body": "b"}
    return [
        plain,
        dict(plain, attach=[str(_staged(spool, "one.pdf"))]),
        dict(plain, attach=[str(_staged(spool, "two-a.pdf")), str(_staged(spool, "two-b.pdf"))]),
        dict(plain, attach=[]),
    ]


def test_send_forbidden_flags_sweep(rec, spool):
    """Test 12: for calls supplying a bare `to` and no `cc`/`bcc`, no send argv
    carries `--cc` or `--bcc` (wired by the recipients-parity change, and absent
    here because no case supplies them), any flag send does not wire (D7), or a
    bare `--attach` element (attach values ride the equals form). ``--html`` is
    wired as of the body-format change, but only a caller that asks for
    ``format: html`` gets it, and none of these cases does."""
    rec["proc"] = proc_json(_sent_payload())
    forbidden = [
        "--cc", "--bcc", "--attach-inline", "--html", "--eml", "--from",
        "--no-signature", "--request-receipt", "--send-at", "--expires",
    ]
    for params in _send_sweep_cases(spool):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("send", params, confirm=True)
        assert r["success"] is True, (params, r)
        args = rec["argv"]
        for flag in forbidden:
            assert flag not in args, (params, flag)
        assert not [a for a in args if a.startswith("--eo-password")], params
        assert "--attach" not in args, params


def test_send_validation_order_pinning(rec, spool, monkeypatch):
    """Test 14: calls tripping adjacent chain stages together pin the order
    (the cap monkeypatched small, test 7's pattern): containment wins over
    existence; existence wins over the cap; shape wins over everything."""
    monkeypatch.setattr(tools, "MAX_ATTACH_TOTAL_BYTES", 5)
    big = _staged(spool, "big.bin", 9)  # over the small cap
    outside = spool.parent / "outside"
    outside.mkdir(exist_ok=True)
    outside_file = outside / "f.txt"
    outside_file.write_text("x")

    # Containment + existence: an out-of-root path plus a missing in-root
    # path; the containment wording wins.
    r = tools.MAIL_TOOL.dispatch(
        "send",
        {"to": "x@y.z", "subject": "Hi", "body": "b",
         "attach": [str(spool / "missing.txt"), str(outside_file)]},
        confirm=True,
    )
    assert r["validation"] is True
    assert "must live under" in r["error"]
    assert "local file not found" not in r["error"]
    assert rec["argv"] == []

    # Existence + cap: a missing in-root path plus an over-cap file; the
    # existence wording wins.
    r = tools.MAIL_TOOL.dispatch(
        "send",
        {"to": "x@y.z", "subject": "Hi", "body": "b",
         "attach": [str(spool / "missing.txt"), str(big)]},
        confirm=True,
    )
    assert r["validation"] is True
    assert "local file not found" in r["error"]
    assert "exceeds" not in r["error"]
    assert rec["argv"] == []

    # Shape + everything: a present non-list attach wins over every later
    # stage, to/subject/body being valid.
    r = tools.MAIL_TOOL.dispatch(
        "send", {"to": "x@y.z", "subject": "Hi", "body": "b", "attach": str(big)},
        confirm=True,
    )
    assert r["validation"] is True
    assert "'attach' must be a list" in r["error"]
    assert rec["argv"] == []


# --- drafts actions (design §5 tests 1-19 and 22-23; tests 20-21 live in
# test_mcp_tools.py) ---
#
# All hermetic: monkeypatched runner, no network, no real Proton calls. The
# spool fixture repoints ATTACH_SPOOL_ROOT at a tmp dir, so the body_path
# gate never touches /srv/mcp_files/send; the cap is monkeypatched small
# where it matters (tests 11 and the cap refusals).


def _drafts_list_payload(count: int = 0) -> dict:
    """The CLI's drafts listing envelope (fact 15)."""
    return {"drafts": [], "count": count}


def _created_payload() -> dict:
    """The CLI's created envelope (fact 3)."""
    return {
        "action": "created", "count": 1, "dry_run": False,
        "kind": "draft", "name": "Hi", "ids": ["d123"],
    }


def _saved_payload() -> dict:
    """The CLI's saved envelope for a reply saved as a draft (fact 8)."""
    return {
        "action": "saved", "count": 1, "dry_run": False,
        "kind": "draft", "name": "Re: Hi", "ids": ["d124"],
    }


def _sent_draft_payload() -> dict:
    """The CLI's sent envelope for a delivered draft (fact 6: the draft's
    own id rides in both the dry-run preview and the real run)."""
    return {
        "action": "sent", "count": 1, "dry_run": False,
        "kind": "message", "name": "Hi", "ids": ["d123"],
    }


def _updated_payload(name: str = "New subject", draft_id: str = "d1") -> dict:
    """The CLI's updated envelope for `mail drafts update` (design §3.1)."""
    out = {
        "action": "updated", "count": 1, "dry_run": False,
        "kind": "draft", "ids": [draft_id],
    }
    if name:
        out["name"] = name
    return out


# The drafts_delete membership listing rows (design D7: id, subject,
# from_address, time, num_attachments; the extra keys are trimmed).
DRAFT_ROWS = [
    {
        "id": "d1", "subject": "Draft one", "from_address": "me@x.z",
        "time": "2026-12-20T10:00:00Z", "num_attachments": 1,
        "labels": ["Drafts"], "size": 100,
    },
    {
        "id": "d2", "subject": "Draft two", "from_address": "me@x.z",
        "time": "2026-12-20T11:00:00Z", "num_attachments": 0,
        "labels": ["Drafts"], "size": 50,
    },
]


def _drafts_rows_payload(rows=None) -> dict:
    rows = DRAFT_ROWS if rows is None else rows
    return {"drafts": rows, "count": len(rows)}


def _queued(monkeypatch, rec, procs):
    """Replace the rec fixture's single canned proc with a queue consumed one
    subprocess call at a time; returns the list of calls with argv/input/timeout."""
    queue = list(procs)
    seen: list[dict] = []

    def fake_run(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        seen.append({"argv": list(args), "input": input, "timeout": timeout})
        rec["argv"] = list(args)
        rec["input"] = input
        rec["timeout"] = timeout
        if queue:
            return queue.pop(0)
        return make_proc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


# --- argv shape (tests 1-6) ------------------------------------------------------


def test_drafts_list_argv_defaults(rec):
    """Test 1: bare `mail drafts list`; no flags when no params."""
    rec["proc"] = proc_json(_drafts_list_payload())
    tools.MAIL_TOOL.dispatch("drafts_list", {})
    assert tail_without_globals(rec["argv"]) == ["mail", "drafts", "list"]


def test_drafts_list_argv_passthrough(rec):
    """Test 2: `--sort size --desc --limit 5 --page 1` land in parameter
    order after `list`."""
    rec["proc"] = proc_json(_drafts_list_payload())
    tools.MAIL_TOOL.dispatch(
        "drafts_list", {"sort": "size", "desc": True, "limit": 5, "page": 1}
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "drafts", "list",
        "--sort", "size", "--desc", "--limit", "5", "--page", "1",
    ]


@pytest.mark.parametrize("rid", ["abc123", "-abc123", "--abc123"])
def test_drafts_get_argv_marks_ref(rec, rid):
    """Test 3: `mail messages get -- <id>`; a dash-leading id and a
    double-dash id land as literal positionals after the `--`."""
    rec["proc"] = proc_json({"id": rid, "subject": "Hi", "body": "hello"})
    tools.MAIL_TOOL.dispatch("drafts_get", {"id": rid})
    assert tail_without_globals(rec["argv"]) == ["mail", "messages", "get", "--", rid]


def test_drafts_create_argv_basic(rec):
    """Test 4: exact `mail drafts create --to <t> --subject <s> --body -`,
    stdin_text carrying the body."""
    rec["proc"] = proc_json(_created_payload())
    r = tools.MAIL_TOOL.dispatch(
        "drafts_create", {"to": "x@y.z", "subject": "Hi", "body": "secret-body"}
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "drafts", "create", "--to", "x@y.z", "--subject", "Hi", "--body", "-",
    ]
    assert rec["input"] == "secret-body"
    assert r["success"] is True


def test_reply_draft_argv_basic(rec):
    """Test 5: exact `mail messages reply --draft --body - -- <id>`,
    stdin_text carrying the text."""
    rec["proc"] = proc_json(_saved_payload())
    r = tools.MAIL_TOOL.dispatch("reply_draft", {"id": "m9", "body": "my reply text"})
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "reply", "--draft", "--body", "-", "--", "m9",
    ]
    assert rec["input"] == "my reply text"
    assert r["success"] is True


def test_reply_draft_everyone_flag(rec):
    """Test 6: `--everyone` present when true, absent otherwise, always
    before the `--`."""
    rec["proc"] = proc_json(_saved_payload())
    tools.MAIL_TOOL.dispatch("reply_draft", {"id": "m9", "body": "t", "everyone": True})
    args = tail_without_globals(rec["argv"])
    assert args == [
        "mail", "messages", "reply", "--draft", "--body", "-", "--everyone", "--", "m9",
    ]
    rec["proc"] = proc_json(_saved_payload())
    tools.MAIL_TOOL.dispatch("reply_draft", {"id": "m9", "body": "t", "everyone": False})
    args = tail_without_globals(rec["argv"])
    assert "--everyone" not in args
    assert args == ["mail", "messages", "reply", "--draft", "--body", "-", "--", "m9"]


def test_recipients_parity_argv(rec):
    """Design §9 test 19: string and array `to`, plus `cc`/`bcc`, on send,
    drafts_create and reply_draft, including a Cc-only message with no To, a
    reply carrying a Cc flag that the CLI appends to its derived Cc (the
    wrapper emits the flag; the CLI's reply builder merges it additively, so
    nothing derived is replaced), and empty arrays emitting no flag on send
    and drafts_create."""
    rec["proc"] = proc_json(_sent_payload())

    # send: a string `to` keeps the single --to shape.
    tools.MAIL_TOOL.dispatch(
        "send", {"to": "a@x.z", "subject": "Hi", "body": "b"}, confirm=True
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "send", "--to", "a@x.z", "--subject", "Hi", "--body", "-",
    ]

    # send: array to, cc and bcc -> repeated flags in fixed to/cc/bcc order.
    rec["proc"] = proc_json(_sent_payload())
    tools.MAIL_TOOL.dispatch(
        "send",
        {
            "to": ["a@x.z", "b@x.z"],
            "cc": ["c@x.z"],
            "bcc": ["d@x.z", "e@x.z"],
            "subject": "Hi",
            "body": "b",
        },
        confirm=True,
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "send",
        "--to", "a@x.z", "--to", "b@x.z",
        "--cc", "c@x.z",
        "--bcc", "d@x.z", "--bcc", "e@x.z",
        "--subject", "Hi", "--body", "-",
    ]

    # send: Cc-only with no To is legal (at least one across the three).
    rec["proc"] = proc_json(_sent_payload())
    r = tools.MAIL_TOOL.dispatch(
        "send", {"cc": ["c@x.z"], "subject": "Hi", "body": "b"}, confirm=True
    )
    assert r["success"] is True
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "send", "--cc", "c@x.z", "--subject", "Hi", "--body", "-",
    ]

    # send: empty cc/bcc arrays emit no recipient flag (the supplied To stays).
    rec["proc"] = proc_json(_sent_payload())
    tools.MAIL_TOOL.dispatch(
        "send",
        {"to": "a@x.z", "cc": [], "bcc": [], "subject": "Hi", "body": "b"},
        confirm=True,
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "send", "--to", "a@x.z", "--subject", "Hi", "--body", "-",
    ]

    # drafts_create: string to.
    rec["proc"] = proc_json(_created_payload())
    tools.MAIL_TOOL.dispatch(
        "drafts_create", {"to": "a@x.z", "subject": "Hi", "body": "b"}
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "drafts", "create", "--to", "a@x.z", "--subject", "Hi", "--body", "-",
    ]

    # drafts_create: array to, cc and bcc.
    rec["proc"] = proc_json(_created_payload())
    tools.MAIL_TOOL.dispatch(
        "drafts_create",
        {
            "to": ["a@x.z", "b@x.z"],
            "cc": ["c@x.z", "c2@x.z"],
            "bcc": ["d@x.z"],
            "subject": "Hi",
            "body": "b",
        },
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "drafts", "create",
        "--to", "a@x.z", "--to", "b@x.z",
        "--cc", "c@x.z", "--cc", "c2@x.z",
        "--bcc", "d@x.z",
        "--subject", "Hi", "--body", "-",
    ]

    # drafts_create: Cc-only with no To is legal.
    rec["proc"] = proc_json(_created_payload())
    r = tools.MAIL_TOOL.dispatch(
        "drafts_create", {"cc": ["c@x.z"], "subject": "Hi", "body": "b"}
    )
    assert r["success"] is True
    assert tail_without_globals(rec["argv"]) == [
        "mail", "drafts", "create", "--cc", "c@x.z", "--subject", "Hi", "--body", "-",
    ]

    # drafts_create: empty cc/bcc arrays emit no recipient flag.
    rec["proc"] = proc_json(_created_payload())
    tools.MAIL_TOOL.dispatch(
        "drafts_create",
        {"to": "a@x.z", "cc": [], "bcc": [], "subject": "Hi", "body": "b"},
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "drafts", "create", "--to", "a@x.z", "--subject", "Hi", "--body", "-",
    ]

    # reply_draft: a bare string to is one recipient; an array replaces the
    # derived To; cc is emitted as a flag beside it (the CLI appends it to the
    # derived Cc, never replacing the derived list), bcc likewise, and all
    # flags stay before the `--` ref separator.
    rec["proc"] = proc_json(_saved_payload())
    tools.MAIL_TOOL.dispatch(
        "reply_draft", {"id": "m9", "body": "t", "to": "a@x.z"}
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "reply", "--draft", "--body", "-",
        "--to", "a@x.z", "--", "m9",
    ]
    rec["proc"] = proc_json(_saved_payload())
    tools.MAIL_TOOL.dispatch(
        "reply_draft",
        {
            "id": "m9",
            "body": "t",
            "to": ["a@x.z", "b@x.z"],
            "cc": ["extra@x.z"],
            "bcc": ["blind@x.z"],
        },
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "reply", "--draft", "--body", "-",
        "--to", "a@x.z", "--to", "b@x.z",
        "--cc", "extra@x.z",
        "--bcc", "blind@x.z",
        "--", "m9",
    ]

    # reply_draft: a Cc-only override adds Cc without a --to flag, and empty
    # arrays add nothing (no recipient flag, no error).
    rec["proc"] = proc_json(_saved_payload())
    tools.MAIL_TOOL.dispatch(
        "reply_draft", {"id": "m9", "body": "t", "cc": ["extra@x.z"]}
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "reply", "--draft", "--body", "-",
        "--cc", "extra@x.z", "--", "m9",
    ]
    rec["proc"] = proc_json(_saved_payload())
    tools.MAIL_TOOL.dispatch(
        "reply_draft", {"id": "m9", "body": "t", "to": [], "cc": [], "bcc": []}
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "messages", "reply", "--draft", "--body", "-", "--", "m9",
    ]


def test_recipients_validation(rec):
    """Design §5 rule 5: a non-string/non-list recipient, an empty entry, an
    empty bare string, and over the combined 100-entry cap each refuse before
    argv; send/drafts_create with no recipient across the three refuse; a
    reply needs no recipient of its own."""
    bad_params = [
        {"to": 5},
        {"to": True},
        {"to": ["a@x.z", ""]},
        {"to": [" "]},
        {"to": "   ", "subject": "Hi", "body": "b"},
        {"cc": ["a@x.z", 5]},
        {"bcc": "b@x.z"},
        {"to": "", "subject": "Hi", "body": "b"},
        {"to": [f"u{i}@x.z" for i in range(60)], "cc": [f"c{i}@x.z" for i in range(41)]},
    ]
    for action in ("send", "drafts_create", "reply_draft"):
        for params in bad_params:
            given = dict(params)
            if action == "drafts_create":
                given.setdefault("subject", "Hi")
                given.setdefault("body", "b")
            elif action == "send":
                given.setdefault("subject", "Hi")
                given.setdefault("body", "b")
            else:
                given.setdefault("id", "m9")
                given.setdefault("body", "t")
            rec["argv"] = []
            r = tools.MAIL_TOOL.dispatch(action, given, confirm=True)
            assert r["success"] is False, (action, params)
            assert r["validation"] is True, (action, params)
            assert rec["argv"] == [], (action, params)

    # No recipient at all refuses on send and drafts_create.
    for action, base in (
        ("send", {"subject": "Hi", "body": "b"}),
        ("drafts_create", {"subject": "Hi", "body": "b"}),
    ):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch(action, base, confirm=True)
        assert r["success"] is False and r["validation"] is True, action
        assert "at least one recipient" in r["error"], (action, r["error"])
        assert rec["argv"] == [], action

    # The combined cap is inclusive: exactly 100 entries across to/cc/bcc
    # is accepted and reaches argv (101 refuses in bad_params above).
    rec["proc"] = proc_json(_created_payload())
    rec["argv"] = []
    r = tools.MAIL_TOOL.dispatch(
        "drafts_create",
        {
            "to": [f"u{i}@x.z" for i in range(60)],
            "cc": [f"c{i}@x.z" for i in range(40)],
            "subject": "Hi",
            "body": "b",
        },
    )
    assert r["success"] is True, r
    assert rec["argv"].count("--to") == 60 and rec["argv"].count("--cc") == 40

    # reply_draft derives its own recipients, so none is fine.
    rec["proc"] = proc_json(_saved_payload())
    r = tools.MAIL_TOOL.dispatch("reply_draft", {"id": "m9", "body": "t"})
    assert r["success"] is True


# --- validation: the CLI never runs, the runner is not called (tests 7-11) -------


@pytest.mark.parametrize("bad", [None, "", 5, ["abc"], True])
@pytest.mark.parametrize("action", ["drafts_get", "reply_draft", "drafts_send"])
def test_drafts_get_reply_send_ref_validation(rec, action, bad):
    """Test 7: a missing, empty, non-string, list, and boolean `id` each
    refuse on the three shipped ref-taking actions (test 25 covers
    `drafts_update`)."""
    params = {} if bad is None else {"id": bad}
    if action == "drafts_send":
        rec["proc"] = proc_json(_sent_draft_payload())
    rec["argv"] = []
    r = tools.MAIL_TOOL.dispatch(action, params, confirm=True)
    assert r["success"] is False, (action, bad)
    assert r["validation"] is True, (action, bad)
    assert "id" in r["error"], (action, bad)
    assert r["exit_code"] is None and r["auth_required"] is False, (action, bad)
    assert rec["argv"] == [], (action, bad)


@pytest.mark.parametrize(
    "params, needle",
    [
        ({}, "to"),
        ({"to": ""}, "to"),
        ({"to": "x@y.z"}, "subject"),
        ({"to": "x@y.z", "subject": 5}, "subject"),
    ],
)
def test_drafts_create_validation(rec, params, needle):
    """Test 8: missing `to`, empty `to`, missing `subject`, non-string
    `subject` each refuse; a subject present but empty passes to argv."""
    for given in (params, dict(params, body="b")):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("drafts_create", given)
        assert r["success"] is False, given
        assert r["validation"] is True, given
        assert needle in r["error"], (given, r["error"])
        assert rec["argv"] == [], given
    # Subject present but empty passes to argv (D6: present, may be empty).
    rec["proc"] = proc_json(_created_payload())
    tools.MAIL_TOOL.dispatch("drafts_create", {"to": "x@y.z", "subject": "", "body": "b"})
    args = tail_without_globals(rec["argv"])
    assert args[args.index("--subject") + 1] == ""


@pytest.mark.parametrize("action", ["drafts_create", "reply_draft"])
def test_body_exclusivity(rec, spool, action):
    """Test 9: both `body` and `body_path` refuse; neither refuses, on
    `drafts_create` and `reply_draft` (the `drafts_update` body chain is covered by the update tests;
    upstream shape checks passing first)."""
    staged = _staged(spool, "body.txt")
    if action == "drafts_create":
        base = {"to": "x@y.z", "subject": "Hi"}
    else:
        base = {"id": "m9"}
    for extra in ({"body": "inline", "body_path": str(staged)}, {}):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch(action, dict(base, **extra))
        assert r["success"] is False, (action, extra)
        assert r["validation"] is True, (action, extra)
        assert "body" in r["error"] and "body_path" in r["error"], (action, extra)
        assert rec["argv"] == [], (action, extra)


def test_body_path_gate(rec, spool, tmp_path):
    """Test 10: out-of-root path, `..` traversal, and an outside-pointing
    symlink each refuse with the companion's wording; a directory and the
    spool root refuse as not-a-regular-file."""
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "f.txt"
    outside_file.write_text("x")
    link = spool / "link.txt"
    link.symlink_to(outside_file)  # inside the root, target outside
    sub = spool / "subdir"
    sub.mkdir()
    containment_cases = [
        (str(outside_file), "must live under"),
        (f"{spool}/../f.txt", "must live under"),
        (str(link), "must live under"),
    ]
    regular_file_cases = [
        (str(sub), "not a regular file"),
        (str(spool), "not a regular file"),
    ]
    for action in ("drafts_create", "reply_draft"):
        base = {"to": "x@y.z", "subject": "Hi"} if action == "drafts_create" else {"id": "m9"}
        for raw, needle in containment_cases + regular_file_cases:
            rec["argv"] = []
            r = tools.MAIL_TOOL.dispatch(action, dict(base, body_path=raw))
            assert r["success"] is False, (action, raw)
            assert r["validation"] is True, (action, raw)
            assert needle in r["error"], (action, raw, r["error"])
            assert r["exit_code"] is None and r["auth_required"] is False, (action, raw)
            assert rec["argv"] == [], (action, raw)
        for raw, _ in containment_cases:
            r = tools.MAIL_TOOL.dispatch(action, dict(base, body_path=raw))
            assert raw in r["error"], raw  # the offending path is named


def test_body_path_cap_and_content(rec, spool, monkeypatch):
    """Test 11: a file over the monkeypatched cap refuses with the total and
    cap named; at the cap the content rides stdin_text and the argv carries
    `--body -`; a file grown between the stat and the read refuses at the
    read with the same wording."""
    monkeypatch.setattr(tools, "MAX_ATTACH_TOTAL_BYTES", 10)
    rec["proc"] = proc_json(_created_payload())
    over = _staged(spool, "over.txt", 11)
    r = tools.MAIL_TOOL.dispatch(
        "drafts_create", {"to": "x@y.z", "subject": "Hi", "body_path": str(over)}
    )
    assert r["success"] is False and r["validation"] is True
    assert "11 bytes exceeds the 10-byte cap" in r["error"]
    assert rec["argv"] == []  # the CLI never runs

    at = _staged(spool, "at.txt", 10)  # exactly at the cap: content rides stdin
    tools.MAIL_TOOL.dispatch(
        "drafts_create", {"to": "x@y.z", "subject": "Hi", "body_path": str(at)}
    )
    args = tail_without_globals(rec["argv"])
    assert args == [
        "mail", "drafts", "create", "--to", "x@y.z", "--subject", "Hi", "--body", "-",
    ]
    assert rec["input"] == "x" * 10

    # Grown between the stat and the read: the stat reports under-cap, the
    # read holds over-cap, and the read's re-check refuses with the same
    # over-cap wording.
    grown = _staged(spool, "grown.txt", 12)
    real_getsize = os.path.getsize
    monkeypatch.setattr(os.path, "getsize", lambda p: 9)
    rec["argv"] = []
    r = tools.MAIL_TOOL.dispatch(
        "drafts_create", {"to": "x@y.z", "subject": "Hi", "body_path": str(grown)}
    )
    assert r["success"] is False and r["validation"] is True
    assert "12 bytes exceeds the 10-byte cap" in r["error"]
    assert rec["argv"] == []
    assert real_getsize(grown) == 12  # the file was never modified


# --- behavior (tests 12-18) --------------------------------------------------------


def test_drafts_send_gated_flow(rec, monkeypatch):
    """Test 12: confirm=false produces the preview envelope with --dry-run
    in the prepended region and data.ids present; confirm=true runs without
    --dry-run; the dry-run argv check still refuses a dropped flag."""
    rec["proc"] = proc_json(_sent_draft_payload())
    r = tools.MAIL_TOOL.dispatch("drafts_send", {"id": "d123"}, confirm=False)
    assert r["success"] is True
    assert r["applied"] is False and r["dry_run"] is True
    assert r["action"] == "drafts_send"
    assert r["preview"]["data"]["ids"] == ["d123"]  # fact 6: the draft's own id
    assert rec["argv"][:5] == [
        str(runner.PROTON_BIN), "--output", "json", "--no-input", "--dry-run",
    ]
    assert tail_without_globals(rec["argv"]) == ["mail", "drafts", "send", "--", "d123"]

    r2 = tools.MAIL_TOOL.dispatch("drafts_send", {"id": "d123"}, confirm=True)
    assert "--dry-run" not in rec["argv"]
    assert r2["applied"] is True and r2["dry_run"] is False
    assert r2["data"]["ids"] == ["d123"]

    # The dry-run argv check still refuses a runner that drops the flag.
    def stripping_run(args, **kw):
        if "--dry-run" in args:
            runner.LAST_ARGV = [a for a in args if a != "--dry-run"]
        rec["argv"] = list(args)
        return make_proc()

    monkeypatch.setattr(subprocess, "run", stripping_run)
    with pytest.raises(RuntimeError):
        tools.MAIL_TOOL.dispatch("drafts_send", {"id": "d123"}, confirm=False)


def test_drafts_send_argv(rec):
    """Test 13: exact `mail drafts send -- <id>`."""
    rec["proc"] = proc_json(_sent_draft_payload())
    tools.MAIL_TOOL.dispatch("drafts_send", {"id": "d123"}, confirm=True)
    assert tail_without_globals(rec["argv"]) == ["mail", "drafts", "send", "--", "d123"]


def test_drafts_send_forbidden_flags_sweep(rec):
    """Test 14: no argv carries --send-at, --expires, --eo-password-file, or
    --eo-password-hint (D7: delivery flags unwired), in either confirm
    mode."""
    rec["proc"] = proc_json(_sent_draft_payload())
    forbidden = ["--send-at", "--expires", "--eo-password-file", "--eo-password-hint"]
    for params in ({"id": "d123"}, {"id": "-d123"}, {"id": "--d123"}):
        for confirm in (False, True):
            rec["argv"] = []
            r = tools.MAIL_TOOL.dispatch("drafts_send", params, confirm=confirm)
            assert r["success"] is True, (params, confirm, r)
            for flag in forbidden:
                assert flag not in rec["argv"], (params, flag)
            assert not [a for a in rec["argv"] if a.startswith("--eo-password")], params


def test_reply_draft_forbidden_flags_sweep(rec, spool):
    """Test 15: for calls that supply no recipients, no reply_draft argv carries
    --to, --cc or --bcc, any other flag a reply does not wire, any delivery or
    EO flag, or --no-quote (D7); --draft always present, before the `--`.
    ``--html`` and ``--html=false`` are the body-format pair and none of these
    cases asks for a format."""
    rec["proc"] = proc_json(_saved_payload())
    forbidden = [
        "--to", "--cc", "--bcc", "--attach", "--attach-inline", "--html",
        "--eml", "--from", "--no-signature", "--request-receipt", "--no-quote",
        "--send-at", "--expires", "--eo-password-file", "--eo-password-hint",
    ]
    staged = _staged(spool, "rb.txt")
    cases = [
        {"id": "m9", "body": "t"},
        {"id": "m9", "body": "t", "everyone": True},
        {"id": "-m9", "body": "t"},
        {"id": "m9", "body_path": str(staged)},
        {"id": "m9", "body_path": str(staged), "everyone": True},
    ]
    for params in cases:
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("reply_draft", params)
        assert r["success"] is True, (params, r)
        args = rec["argv"]
        for flag in forbidden:
            assert flag not in args, (params, flag)
        assert not [a for a in args if a.startswith("--eo-password")], params
        assert "--draft" in args, params
        assert args.index("--") > args.index("--draft"), params


def test_drafts_create_forbidden_flags_sweep(rec, spool):
    """Test 16: for calls supplying a bare `to`, no `cc`/`bcc` and no format,
    no drafts_create argv carries --cc or --bcc (wired by the recipients-parity
    change, absent here because no case supplies them), and none carries
    --attach, --attach-inline, --html, --eml, --from, --no-signature or
    --request-receipt (D7)."""
    rec["proc"] = proc_json(_created_payload())
    forbidden = [
        "--cc", "--bcc", "--attach", "--attach-inline", "--html", "--eml",
        "--from", "--no-signature", "--request-receipt",
    ]
    staged = _staged(spool, "cb.txt")
    cases = [
        {"to": "x@y.z", "subject": "Hi", "body": "b"},
        {"to": "x@y.z", "subject": "", "body": "b"},
        {"to": "x@y.z", "subject": "Hi", "body_path": str(staged)},
    ]
    for params in cases:
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("drafts_create", params)
        assert r["success"] is True, (params, r)
        for flag in forbidden:
            assert flag not in rec["argv"], (params, flag)
        assert not [a for a in rec["argv"] if a.startswith("--eo-password")], params


def test_ungated_drafts_never_dry_run_sweep(rec, spool):
    """Test 17: no argv for drafts_list, drafts_get, drafts_create, or
    reply_draft carries --dry-run in any case (the read class, the download
    precedent)."""
    staged = _staged(spool, "nd.txt")
    cases = [
        ("drafts_list", {}),
        ("drafts_list", {"sort": "size", "desc": True, "limit": 5, "page": 1}),
        ("drafts_list", {"confirm": False}),  # a stray confirm key changes nothing
        ("drafts_get", {"id": "d1"}),
        ("drafts_create", {"to": "x@y.z", "subject": "Hi", "body": "b"}),
        ("drafts_create", {"to": "x@y.z", "subject": "Hi", "body_path": str(staged)}),
        ("reply_draft", {"id": "m9", "body": "t"}),
        ("reply_draft", {"id": "m9", "body_path": str(staged), "everyone": True}),
    ]
    for action, params in cases:
        rec["argv"] = []
        rec["proc"] = proc_json({"drafts": [], "count": 0, "ok": True})
        r = tools.MAIL_TOOL.dispatch(action, params)
        assert r["success"] is True, (action, params, r)
        assert rec["argv"], (action, params)
        assert "--dry-run" not in rec["argv"], (action, params)
        assert "--dry-run" not in (runner.LAST_ARGV or []), (action, params)


def test_drafts_envelope_passthrough(rec):
    """Test 18: the runner's data reaches the envelope unchanged for create,
    reply, send, list, and get (no wrapper keys added)."""
    payloads = {
        "drafts_create": _created_payload(),
        "reply_draft": _saved_payload(),
        "drafts_send": _sent_draft_payload(),
        "drafts_list": _drafts_list_payload(2),
        "drafts_get": {"id": "d123", "subject": "Hi", "body": "hello"},
    }
    params_by_action = {
        "drafts_create": {"to": "x@y.z", "subject": "Hi", "body": "b"},
        "reply_draft": {"id": "m9", "body": "t"},
        "drafts_send": {"id": "d123"},
        "drafts_list": {},
        "drafts_get": {"id": "d123"},
    }
    for action, payload in payloads.items():
        rec["proc"] = proc_json(payload)
        r = tools.MAIL_TOOL.dispatch(
            action, params_by_action[action],
            confirm=True if action == "drafts_send" else None,
        )
        assert r["success"] is True, action
        assert r["data"] == payload, action


# --- list-param validation (test 19) -----------------------------------------------


@pytest.mark.parametrize(
    "params",
    [
        {"limit": "50"},
        {"limit": 1.5},
        {"limit": True},
        {"page": "2"},
        {"page": 2.5},
        {"page": False},
        {"desc": "yes"},
        {"desc": 1},
        {"sort": "subject"},
        {"sort": 5},
    ],
)
def test_drafts_list_validation(rec, params):
    """Test 19: a non-integer limit or page, a boolean limit or page, a
    non-boolean desc, and a sort outside {time, size} each refuse; no junk
    path emits argv."""
    rec["argv"] = []
    r = tools.MAIL_TOOL.dispatch("drafts_list", params)
    assert r["success"] is False, params
    assert r["validation"] is True, params
    assert r["exit_code"] is None, params
    assert rec["argv"] == [], params

    # Valid shapes pass to argv: limit 0 lists all, a False desc omits the
    # bare switch, sort time rides through.
    rec["proc"] = proc_json(_drafts_list_payload())
    tools.MAIL_TOOL.dispatch("drafts_list", {"limit": 0, "desc": False, "sort": "time"})
    assert tail_without_globals(rec["argv"]) == [
        "mail", "drafts", "list", "--sort", "time", "--limit", "0",
    ]


# --- read and shape refusals (tests 22-23) ------------------------------------------


def test_body_path_read_refusals(rec, spool, monkeypatch):
    """Test 22: the vanished refusal is pinned for both sub-windows, vanish
    before the stat and vanish between the stat and the read (monkeypatched
    file calls), each refusing with the shipped vanished wording as a
    structured error; a file that is not valid UTF-8 refuses with a
    structured error; the CLI never runs in any case."""
    real_getsize = os.path.getsize  # captured before any patching
    real_remove = os.remove
    for action in ("drafts_create", "reply_draft"):
        base = {"to": "x@y.z", "subject": "Hi"} if action == "drafts_create" else {"id": "m9"}

        # Sub-window 1: vanish between the existence check and the stat.
        f1 = _staged(spool, "vanish1.txt", 5)

        def vanished_stat(p):
            raise FileNotFoundError(f"vanished: {p}")

        monkeypatch.setattr(os.path, "getsize", vanished_stat)
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch(action, dict(base, body_path=str(f1)))
        assert r["success"] is False, action
        assert r["validation"] is True, action
        assert "vanished during validation" in r["error"], (action, r["error"])
        assert rec["argv"] == [], action

        # Sub-window 2: vanish between the stat and the read. The fake
        # getsize reports the real size and then removes the file, so the
        # read opens into nothing.
        f2 = _staged(spool, "vanish2.txt", 5)

        def vanish_after_stat(p):
            size = real_getsize(p)
            real_remove(p)
            return size

        monkeypatch.setattr(os.path, "getsize", vanish_after_stat)
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch(action, dict(base, body_path=str(f2)))
        assert r["success"] is False, action
        assert r["validation"] is True, action
        assert "vanished during validation" in r["error"], (action, r["error"])
        assert rec["argv"] == [], action
        assert not f2.exists()

    # Non-UTF-8 bytes refuse with a structured error (the stat restored).
    monkeypatch.setattr(os.path, "getsize", real_getsize)
    bad = spool / "bad.bin"
    bad.write_bytes(b"\xff\xfe\x00not utf-8")
    rec["argv"] = []
    r = tools.MAIL_TOOL.dispatch(
        "drafts_create", {"to": "x@y.z", "subject": "Hi", "body_path": str(bad)}
    )
    assert r["success"] is False and r["validation"] is True
    assert "UTF-8" in r["error"]
    assert rec["argv"] == []


@pytest.mark.parametrize("action", ["drafts_create", "reply_draft"])
def test_body_and_everyone_shape_refusals(rec, spool, action):
    """Test 23: an empty inline body string refuses on `drafts_create` and
    `reply_draft` (the `drafts_update` body chain is covered by the update tests); a non-string
    body_path refuses; a zero-byte body_path file refuses with the empty-body
    wording; everyone refuses on reply_draft for any non-boolean, truthy or
    falsy; the CLI never runs in any case."""
    base = {"to": "x@y.z", "subject": "Hi"} if action == "drafts_create" else {"id": "m9"}

    # Empty inline body (D6's non-empty-body guarantee, wrapper-enforced).
    rec["argv"] = []
    r = tools.MAIL_TOOL.dispatch(action, dict(base, body=""))
    assert r["success"] is False, action
    assert r["validation"] is True, action
    assert "non-empty 'body'" in r["error"], (action, r["error"])
    assert rec["argv"] == [], action

    # Non-string body_path.
    rec["argv"] = []
    r = tools.MAIL_TOOL.dispatch(action, dict(base, body_path=5))
    assert r["success"] is False, action
    assert r["validation"] is True, action
    assert "body_path" in r["error"], (action, r["error"])
    assert rec["argv"] == [], action

    # Zero-byte spool file: the same D6 guarantee on the spool path.
    zero = spool / "zero.txt"
    zero.write_bytes(b"")
    rec["argv"] = []
    r = tools.MAIL_TOOL.dispatch(action, dict(base, body_path=str(zero)))
    assert r["success"] is False, action
    assert r["validation"] is True, action
    assert "non-empty 'body'" in r["error"], (action, r["error"])
    assert rec["argv"] == [], action

    if action == "reply_draft":
        # everyone: any non-boolean refuses, falsy ones included, with no
        # silent coercion.
        for bad in (0, "", "x", 1, [], {}):
            rec["argv"] = []
            r = tools.MAIL_TOOL.dispatch(
                "reply_draft", {"id": "m9", "body": "t", "everyone": bad}
            )
            assert r["success"] is False, bad
            assert r["validation"] is True, bad
            assert "everyone" in r["error"], bad
            assert rec["argv"] == [], bad


# --- attachments parity (design §9 tests 26-31; PR C scope) ------------------------


def test_drafts_create_attach_argv(rec, spool):
    """Design test 26: one `--attach=<resolved path>` per path after the
    format flags; absent and `attach: []` emit none."""
    a = _staged(spool, "a.pdf")
    b = _staged(spool, "b.txt")
    rec["proc"] = proc_json(_created_payload())
    tools.MAIL_TOOL.dispatch(
        "drafts_create",
        {
            "to": "x@y.z",
            "subject": "Hi",
            "body": "b",
            "format": "html",
            "attach": [str(a), str(b)],
        },
    )
    assert tail_without_globals(rec["argv"]) == [
        "mail", "drafts", "create", "--to", "x@y.z", "--subject", "Hi",
        "--body", "-", "--html",
        f"--attach={a.resolve()}", f"--attach={b.resolve()}",
    ]

    for attach in (None, []):
        params = {"to": "x@y.z", "subject": "Hi", "body": "b"}
        if attach is not None:
            params["attach"] = attach
        rec["proc"] = proc_json(_created_payload())
        tools.MAIL_TOOL.dispatch("drafts_create", params)
        args = tail_without_globals(rec["argv"])
        assert not [x for x in args if x.startswith("--attach")], attach


def test_reply_draft_attach_argv(rec, spool):
    """Design test 27: `mail messages reply --draft ... --attach=<path> ...
    -- REF`, flags before the separator and attach after the format flags,
    before --everyone."""
    f = _staged(spool, "reply.pdf")
    rec["proc"] = proc_json(_saved_payload())
    tools.MAIL_TOOL.dispatch(
        "reply_draft",
        {
            "id": "m9",
            "body": "t",
            "format": "html",
            "attach": [str(f)],
            "everyone": True,
        },
    )
    args = tail_without_globals(rec["argv"])
    assert args == [
        "mail", "messages", "reply", "--draft", "--body", "-", "--html",
        f"--attach={f.resolve()}", "--everyone", "--", "m9",
    ]
    assert args.index(f"--attach={f.resolve()}") < args.index("--everyone")
    assert args.index("--attach=" + str(f.resolve())) < args.index("--")


def test_composing_attach_validation_shared(rec, spool, tmp_path, monkeypatch):
    """Design test 28: shape, gate, missing file and over-cap refusals on
    drafts_create and reply_draft, CLI not run (the shared helper keeps the
    refusals identical across composing actions)."""
    monkeypatch.setattr(tools, "MAX_ATTACH_TOTAL_BYTES", 10)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "f.txt"
    outside_file.write_text("x")
    over = _staged(spool, "over.bin", 11)
    good = _staged(spool, "good.bin", 4)

    cases = [
        ("shape", str(good), "'attach' must be a list"),
        ("gate", [str(outside_file)], "must live under"),
        ("missing", [str(spool / "missing.pdf")], "local file not found"),
        ("cap", [str(over)], "11 bytes exceeds the 10-byte cap"),
    ]
    for action in ("drafts_create", "reply_draft"):
        base = (
            {"to": "x@y.z", "subject": "Hi", "body": "b"}
            if action == "drafts_create"
            else {"id": "m9", "body": "t"}
        )
        for label, attach, needle in cases:
            rec["argv"] = []
            r = tools.MAIL_TOOL.dispatch(action, dict(base, attach=attach))
            assert r["success"] is False, (action, label)
            assert r["validation"] is True, (action, label)
            assert needle in r["error"], (action, label, r["error"])
            assert r["error"].startswith(f"{action}:"), (action, label, r["error"])
            assert r["exit_code"] is None and r["auth_required"] is False, (action, label)
            assert rec["argv"] == [], (action, label)


def test_attach_timeout_only_when_paths(rec, spool, monkeypatch):
    """Design test 29 (PR B extension): a non-empty attach gives 300 s on send,
    drafts_create, reply_draft and drafts_update; absent or `attach: []`
    keeps the default; `detach` alone does not widen it."""
    seen: list = []
    _spy_on_runner(monkeypatch, seen)
    f = _staged(spool, "big.bin")
    bases = {
        "send": (
            {"to": "x@y.z", "subject": "Hi", "body": "b"},
            _sent_payload(),
            True,
        ),
        "drafts_create": (
            {"to": "x@y.z", "subject": "Hi", "body": "b"},
            _created_payload(),
            None,
        ),
        "reply_draft": (
            {"id": "m9", "body": "t"},
            _saved_payload(),
            None,
        ),
        "drafts_update": (
            {"id": "d1", "subject": "New"},
            _updated_payload(),
            None,
        ),
    }
    for action, (base, payload, confirm) in bases.items():
        # drafts_update runs the membership listing read first; a responder
        # keyed on argv keeps that read distinct from the action's own call.
        current = {"payload": payload}

        def responder(args, input=None, capture_output=True, text=True,
                      timeout=None, **kw):
            rec["argv"] = list(args)
            rec["timeout"] = timeout
            if "list" in args and "drafts" in args:
                return proc_json(_drafts_rows_payload())
            return proc_json(current["payload"])

        monkeypatch.setattr(subprocess, "run", responder)
        cases = [({"attach": [str(f)]}, 300), ({}, None), ({"attach": []}, None)]
        if action == "drafts_update":
            cases.append(({"detach": ["old.pdf"]}, None))  # detach alone does not widen
        for extra, expected in cases:
            params = dict(base, **extra)
            rec["timeout"] = None
            tools.MAIL_TOOL.dispatch(action, params, confirm=confirm)
            assert seen[-1] == expected, (action, extra)
            assert rec["timeout"] == (300 if expected == 300 else 60), (action, extra)


def test_empty_attach_list_is_plain(rec, spool, monkeypatch):
    """Design test 30 (PR B extension): `attach: []` emits no `--attach` on
    the four composing actions; on `drafts_update` it counts as no field
    under rule 4 (an update carrying nothing else refuses)."""
    cases = [
        ("send", {"to": "x@y.z", "subject": "Hi", "body": "b"}, _sent_payload(), True),
        ("drafts_create", {"to": "x@y.z", "subject": "Hi", "body": "b"}, _created_payload(), None),
        ("reply_draft", {"id": "m9", "body": "t"}, _saved_payload(), None),
    ]
    for action, base, payload, confirm in cases:
        rec["proc"] = proc_json(payload)
        r = tools.MAIL_TOOL.dispatch(action, dict(base, attach=[]), confirm=confirm)
        assert r["success"] is True, (action, r)
        args = tail_without_globals(rec["argv"])
        assert not [a for a in args if a.startswith("--attach")], (action, args)

    # drafts_update: attach: [] with another field is a plain update (no
    # --attach); attach: [] alone counts as no field and refuses under rule 4.
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_update", {"id": "d1", "subject": "New", "attach": []}
    )
    assert r["success"] is True, r
    assert tail_without_globals(seen[0]["argv"]) == [
        "mail", "drafts", "list", "--limit", "0",
    ]
    args = tail_without_globals(seen[-1]["argv"])
    assert not [a for a in args if a.startswith("--attach")], args

    seen2 = _queued(monkeypatch, rec, [])
    r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "attach": []})
    assert r["success"] is False and r["validation"] is True
    assert seen2 == []  # no CLI call: refused before the membership read


def test_attach_scope_refused(rec):
    """Design test 31 (PR B extension): `attach` on drafts_delete, trash and
    drafts_get refuses before argv; `detach` on send refuses (cross-action
    clause)."""
    cases = [
        ("drafts_delete", {"refs": ["d1"], "attach": ["/srv/mcp_files/send/x"]}),
        ("trash", {"refs": ["m1"], "attach": ["/srv/mcp_files/send/x"]}),
        ("drafts_get", {"id": "d1", "attach": ["/srv/mcp_files/send/x"]}),
        ("send", {"to": "x@y.z", "subject": "Hi", "body": "b", "detach": ["old.pdf"]}),
    ]
    for action, params in cases:
        for confirm in (None, True):
            rec["argv"] = []
            r = tools.MAIL_TOOL.dispatch(action, params, confirm=confirm)
            refusal = r if r.get("validation") else r.get("preview", r)
            assert r["success"] is False, (action, confirm)
            assert refusal["validation"] is True, (action, confirm, r)
            needle = "attach" if "attach" in params else "detach"
            assert needle in refusal["error"], (action, r["error"])
            assert rec["argv"] == [], (action, confirm)


# --- drafts edit and delete (design PR B, §9 tests 1-18, 20-25, 32) -------------


def test_drafts_update_argv_subject_only(rec, monkeypatch):
    """Test 1: subject-only update emits no body flag at all (the stored body
    is untouched), and runs the membership listing read first."""
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
    )
    r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "subject": "New"})
    assert r["success"] is True, r
    assert tail_without_globals(seen[0]["argv"]) == [
        "mail", "drafts", "list", "--limit", "0",
    ]
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "drafts", "update", "--yes", "--subject", "New", "--", "d1",
    ]
    assert seen[-1]["input"] is None
    assert "--body" not in seen[-1]["argv"]


def test_drafts_update_argv_body_only(rec, monkeypatch):
    """Test 2: `--body -` with the text on stdin; no subject flag."""
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
    )
    r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "body": "new text"})
    assert r["success"] is True, r
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "drafts", "update", "--yes", "--body", "-", "--", "d1",
    ]
    assert seen[-1]["input"] == "new text"
    assert "--subject" not in seen[-1]["argv"]


def test_drafts_update_argv_full(rec, spool, monkeypatch):
    """Test 3: fixed order subject, to, cc, bcc, attach, detach, body, format,
    then `--` and REF."""
    f = _staged(spool, "new.pdf")
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload("Full"))],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_update",
        {
            "id": "d1",
            "subject": "Full",
            "to": ["a@x.z", "b@x.z"],
            "cc": ["c@x.z"],
            "bcc": ["d@x.z"],
            "attach": [str(f)],
            "detach": ["old.pdf"],
            "body": "body text",
            "format": "html",
        },
    )
    assert r["success"] is True, r
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "drafts", "update", "--yes",
        "--subject", "Full",
        "--to", "a@x.z", "--to", "b@x.z",
        "--cc", "c@x.z",
        "--bcc", "d@x.z",
        f"--attach={f.resolve()}",
        "--detach", "old.pdf",
        "--body", "-",
        "--html",
        "--", "d1",
    ]
    assert seen[-1]["input"] == "body text"
    assert seen[-1]["timeout"] == 300


def test_drafts_update_format_tristate(rec, monkeypatch):
    """Test 4: absent emits neither form; html emits --html; text emits
    --html=false (and never --html)."""
    for fmt, expected, forbidden in (
        (None, [], ["--html", "--html=false"]),
        ("html", ["--html"], ["--html=false"]),
        ("text", ["--html=false"], ["--html"]),
    ):
        params = {"id": "d1", "body": "b"}
        if fmt is not None:
            params["format"] = fmt
        seen = _queued(
            monkeypatch, rec,
            [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
        )
        r = tools.MAIL_TOOL.dispatch("drafts_update", params)
        assert r["success"] is True, (fmt, r)
        args = tail_without_globals(seen[-1]["argv"])
        for flag in expected:
            assert flag in args, (fmt, args)
        for flag in forbidden:
            assert flag not in args, (fmt, args)


def test_drafts_update_requires_a_change(rec):
    """Test 5: no mutable field refuses before any CLI call; attach: [] and
    detach: [] alone count as no field."""
    for params in (
        {"id": "d1"},
        {"id": "d1", "attach": []},
        {"id": "d1", "detach": []},
        {"id": "d1", "attach": [], "detach": []},
    ):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("drafts_update", params)
        assert r["success"] is False, params
        assert r["validation"] is True, params
        assert "requires at least one" in r["error"], (params, r["error"])
        assert rec["argv"] == [], params


def test_drafts_update_requires_body_with_format(rec):
    """Test 6: `format` without a body in the same call refuses."""
    for fmt in ("text", "html"):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch(
            "drafts_update", {"id": "d1", "subject": "Hi", "format": fmt}
        )
        assert r["success"] is False, fmt
        assert r["validation"] is True, fmt
        assert "body" in r["error"], (fmt, r["error"])
        assert rec["argv"] == [], fmt


def test_drafts_update_empty_lists(rec, monkeypatch):
    """Test 7: `cc: []` emits `--cc=`, `bcc: []` emits `--bcc=`, `to: []`
    emits `--to=` (the CLI parses an empty value to no recipients while the
    flag still counts as set)."""
    seen = _queued(
        monkeypatch, rec,
        [
            proc_json(_drafts_rows_payload()),
            proc_json(_updated_payload()),
            proc_json(_drafts_rows_payload()),
            proc_json(_updated_payload()),
            proc_json(_drafts_rows_payload()),
            proc_json(_updated_payload()),
        ],
    )
    for key, flag in (("to", "--to="), ("cc", "--cc="), ("bcc", "--bcc=")):
        r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", key: []})
        assert r["success"] is True, (key, r)
        args = tail_without_globals(seen[-1]["argv"])
        assert flag in args, (key, args)

    # All three cleared in one call: fixed to/cc/bcc order.
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
    )
    tools.MAIL_TOOL.dispatch(
        "drafts_update", {"id": "d1", "to": [], "cc": [], "bcc": []}
    )
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "drafts", "update", "--yes",
        "--to=", "--cc=", "--bcc=", "--", "d1",
    ]


def test_drafts_update_recipient_shape(rec):
    """Test 8: non-list non-string, empty entry, and over the combined cap
    each refuse before argv."""
    bad = [
        {"to": 5},
        {"cc": "c@x.z"},
        {"to": ["a@x.z", ""]},
        {"to": ["a@x.z", " "]},
        {"bcc": ["b@x.z", 5]},
        {
            "to": [f"u{i}@x.z" for i in range(60)],
            "cc": [f"c{i}@x.z" for i in range(41)],
        },
    ]
    for extra in bad:
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("drafts_update", dict({"id": "d1"}, **extra))
        assert r["success"] is False, extra
        assert r["validation"] is True, extra
        assert rec["argv"] == [], extra


def test_drafts_update_membership_guard(rec, monkeypatch):
    """Test 9: an absent ref refuses with its id and "not a draft"; a failed
    listing read passes the CLI result through unrefused."""
    seen = _queued(monkeypatch, rec, [proc_json(_drafts_rows_payload())])
    r = tools.MAIL_TOOL.dispatch(
        "drafts_update", {"id": "ghost", "subject": "New"}
    )
    assert r["success"] is False
    assert r["validation"] is True
    assert "ghost" in r["error"] and "not a draft" in r["error"]
    assert len(seen) == 1  # the listing read ran; the update did not

    failing = make_proc(stdout="server down", returncode=5)
    seen = _queued(monkeypatch, rec, [failing])
    r = tools.MAIL_TOOL.dispatch(
        "drafts_update", {"id": "d1", "subject": "New"}
    )
    assert r["success"] is False
    assert r.get("validation") is not True
    assert r["exit_code"] == 5
    assert r["meaning"] == "network-or-server-error"
    assert len(seen) == 1


def test_drafts_delete_membership_on_confirm(rec, monkeypatch):
    """Test 10: confirm=true runs the membership check too, so the deleting
    call cannot skip it."""
    seen = _queued(
        monkeypatch, rec,
        [
            proc_json(_drafts_rows_payload()),
            proc_json({"action": "trashed", "count": 1, "dry_run": False,
                       "kind": "message", "ids": ["d1"]}),
        ],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1"]}, confirm=True
    )
    assert r["success"] is True, r
    assert len(seen) == 2
    assert tail_without_globals(seen[0]["argv"]) == [
        "mail", "drafts", "list", "--limit", "0",
    ]
    assert tail_without_globals(seen[1]["argv"]) == [
        "mail", "messages", "trash", "--yes", "--", "d1",
    ]

    # Confirm with a non-draft ref refuses before the delete call.
    seen = _queued(monkeypatch, rec, [proc_json(_drafts_rows_payload(rows=[]))])
    r = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["m1"]}, confirm=True
    )
    assert r["success"] is False
    assert r["validation"] is True
    assert "m1" in r["error"] and "not a draft" in r["error"]
    assert len(seen) == 1


def test_drafts_update_body_chain(rec, spool, tmp_path, monkeypatch):
    """Test 11: both forms refuse; body_path goes through the gate, cap,
    UTF-8 and zero-byte checks; a valid body_path rides stdin."""
    # Both forms refuse.
    rec["argv"] = []
    r = tools.MAIL_TOOL.dispatch(
        "drafts_update", {"id": "d1", "body": "x", "body_path": str(_staged(spool, "a.txt"))}
    )
    assert r["success"] is False and r["validation"] is True
    assert "body" in r["error"] and "body_path" in r["error"]
    assert rec["argv"] == []

    # Gate: outside root and symlink pointing out.
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    link = spool / "link.txt"
    link.symlink_to(outside)
    for raw in (str(outside), f"{spool}/../outside.txt", str(link)):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "body_path": raw})
        assert r["success"] is False and r["validation"] is True, raw
        assert "must live under" in r["error"], (raw, r["error"])
        assert rec["argv"] == []

    # Cap: over the monkeypatched cap, and non-UTF-8, and zero-byte.
    monkeypatch.setattr(tools, "MAX_ATTACH_TOTAL_BYTES", 10)
    over = _staged(spool, "over.txt", 11)
    r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "body_path": str(over)})
    assert r["success"] is False and r["validation"] is True
    assert "11 bytes exceeds the 10-byte cap" in r["error"]
    bad = spool / "bad.bin"
    bad.write_bytes(b"\xff\xfe\x00")
    r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "body_path": str(bad)})
    assert r["success"] is False and r["validation"] is True
    assert "UTF-8" in r["error"]
    zero = spool / "zero.txt"
    zero.write_bytes(b"")
    r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "body_path": str(zero)})
    assert r["success"] is False and r["validation"] is True
    assert "non-empty 'body'" in r["error"]

    # Valid body_path: content rides stdin and argv carries `--body -`.
    monkeypatch.setattr(tools, "MAX_ATTACH_TOTAL_BYTES", 209_715_200)
    good = spool / "good.txt"
    good.write_text("from spool")
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
    )
    r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "body_path": str(good)})
    assert r["success"] is True, r
    assert seen[-1]["input"] == "from spool"
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "drafts", "update", "--yes", "--body", "-", "--", "d1",
    ]


def test_drafts_update_attachments(rec, spool, tmp_path, monkeypatch):
    """Test 12: attach through the gate/cap, detach passed verbatim (not
    gate-checked), and the combined per-call cap across attach files."""
    monkeypatch.setattr(tools, "MAX_ATTACH_TOTAL_BYTES", 10)
    good = _staged(spool, "good.bin", 4)
    over = _staged(spool, "over.bin", 11)
    outside = tmp_path / "outside.bin"
    outside.write_text("x")

    for attach, needle in (
        ([str(outside)], "must live under"),
        ([str(spool / "missing.pdf")], "local file not found"),
        ([str(over)], "11 bytes exceeds the 10-byte cap"),
        ([str(good), str(good), str(good)], "12 bytes exceeds the 10-byte cap"),
    ):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "attach": attach})
        assert r["success"] is False and r["validation"] is True, attach
        assert needle in r["error"], (attach, r["error"])
        assert r["error"].startswith("drafts_update:"), r["error"]
        assert rec["argv"] == []

    # Rule 8 shape guards on update: attach and detach are lists of non-empty
    # strings; a bare string, number, empty entry or non-string refuses before
    # any CLI call, with the action prefix and no argv (a string detach is
    # never iterated character by character).
    bad_shapes = {
        "attach": ("path", 5, [""], [5]),
        "detach": ("name", 5, [""], [5], [None]),
    }
    for key, values in bad_shapes.items():
        for value in values:
            rec["argv"] = []
            r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", key: value})
            assert r["success"] is False, (key, value)
            assert r["validation"] is True, (key, value)
            assert r["error"].startswith("drafts_update:"), (key, value, r["error"])
            if isinstance(value, list):
                assert "items must be non-empty strings" in r["error"], (key, value, r["error"])
            else:
                expected = (
                    "list of spool paths" if key == "attach"
                    else "list of attachment names or ids"
                )
                assert expected in r["error"], (key, value, r["error"])
            assert r["exit_code"] is None and r["auth_required"] is False, (key, value)
            assert rec["argv"] == [], (key, value)

    # Detach is verbatim (names or ids, never path-gated) and repeated.
    monkeypatch.setattr(tools, "MAX_ATTACH_TOTAL_BYTES", 209_715_200)
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_update", {"id": "d1", "detach": ["invoice.pdf", "/not/a/path", "att-id-9"]}
    )
    assert r["success"] is True, r
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "drafts", "update", "--yes",
        "--detach", "invoice.pdf", "--detach", "/not/a/path", "--detach", "att-id-9",
        "--", "d1",
    ]


def test_drafts_update_attach_only(rec, spool, monkeypatch):
    """Design test 12/rule 4: a non-empty attach alone is a mutable field and
    gets the 300 s upload budget; listing read then update argv."""
    f = _staged(spool, "only.bin")
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
    )
    r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "attach": [str(f)]})
    assert r["success"] is True, r
    assert "list" in seen[0]["argv"], seen[0]["argv"]
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "drafts", "update", "--yes", f"--attach={f.resolve()}", "--", "d1",
    ]
    assert seen[-1]["timeout"] == 300


def test_drafts_update_forbidden_flags_sweep(rec, spool, monkeypatch):
    """Test 13: no drafts_update argv carries --eml, --from, --no-signature,
    --request-receipt or --attach-inline."""
    f = _staged(spool, "ok.pdf")
    forbidden = [
        "--eml", "--from", "--no-signature", "--request-receipt", "--attach-inline",
    ]
    for params in (
        {"id": "d1", "subject": "S"},
        {"id": "d1", "body": "B"},
        {"id": "d1", "subject": "S", "attach": [str(f)], "detach": ["old.pdf"],
         "body": "B", "format": "text"},
    ):
        seen = _queued(
            monkeypatch, rec,
            [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
        )
        r = tools.MAIL_TOOL.dispatch("drafts_update", params)
        assert r["success"] is True, (params, r)
        args = seen[-1]["argv"]
        for flag in forbidden:
            assert flag not in args, (params, flag)
        assert not [a for a in args if a.startswith("--attach-inline")], params


def test_drafts_update_ungated_no_dry_run(rec, monkeypatch):
    """Test 14: drafts_update is not in GATED_ACTIONS; no argv carries
    --dry-run, with confirm absent or true."""
    assert "drafts_update" not in tools.MAIL_TOOL.GATED_ACTIONS
    for confirm in (None, True):
        seen = _queued(
            monkeypatch, rec,
            [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
        )
        r = tools.MAIL_TOOL.dispatch(
            "drafts_update", {"id": "d1", "subject": "New"}, confirm=confirm
        )
        assert r["success"] is True, (confirm, r)
        for call in seen:
            assert "--dry-run" not in call["argv"], (confirm, call["argv"])
        assert "preview" not in r, confirm


def test_drafts_delete_paths_and_wording(rec, monkeypatch):
    """Test 15: trash argv for permanent false, `delete --yes` argv for true,
    `permanent` echoed top level, both next_step wordings asserted, and the
    confirming call applies."""
    trashed = {"action": "trashed", "count": 1, "dry_run": False,
               "kind": "message", "ids": ["d1"]}
    deleted = {"action": "deleted", "count": 1, "dry_run": False,
               "kind": "draft", "ids": ["d1"]}
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(trashed)],
    )
    preview = tools.MAIL_TOOL.dispatch("drafts_delete", {"refs": ["d1"]})
    assert preview["success"] is True
    assert preview["dry_run"] is True and preview["applied"] is False
    assert preview["permanent"] is False
    assert preview["next_step"].endswith(
        "the drafts move to Trash and can be restored."
    )
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "messages", "trash", "--yes", "--", "d1",
    ]

    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(trashed)],
    )
    real = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1"]}, confirm=True
    )
    assert real["success"] is True and real["applied"] is True
    assert real["dry_run"] is False
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "messages", "trash", "--yes", "--", "d1",
    ]

    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(deleted)],
    )
    preview = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1"], "permanent": True}
    )
    assert preview["success"] is True
    assert preview["permanent"] is True
    assert preview["next_step"].endswith("confirming cannot be undone.")
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "drafts", "delete", "--yes", "--", "d1",
    ]

    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(deleted)],
    )
    real = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1"], "permanent": True}, confirm=True
    )
    assert real["success"] is True and real["applied"] is True
    assert tail_without_globals(seen[-1]["argv"]) == [
        "mail", "drafts", "delete", "--yes", "--", "d1",
    ]


def test_drafts_delete_rows_both_paths(rec, monkeypatch):
    """Test 16: preview.data is the CLI object and preview.drafts carries a
    subject per unique ref (deduped) on the dry run; data.drafts carries the
    same rows on the confirming call, with data.missing beside them."""
    expected_rows = [
        {k: DRAFT_ROWS[0][k] for k in
         ("id", "subject", "from_address", "time", "num_attachments")},
        {k: DRAFT_ROWS[1][k] for k in
         ("id", "subject", "from_address", "time", "num_attachments")},
    ]
    dry_payload = {"action": "trashed", "count": 2, "dry_run": True,
                   "kind": "message", "ids": ["d1", "d2"]}
    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(dry_payload)],
    )
    preview = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1", "d1", "d2"]}
    )
    assert preview["preview"]["data"] == dry_payload
    assert preview["preview"]["drafts"] == expected_rows
    assert "missing" not in preview["preview"]

    confirm_payload = {"action": "trashed", "count": 2, "dry_run": False,
                       "kind": "message", "ids": ["d1", "d2"]}
    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(confirm_payload)],
    )
    real = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1", "d1", "d2"]}, confirm=True
    )
    assert real["data"]["action"] == "trashed"
    assert real["data"]["count"] == 2
    assert real["data"]["ids"] == ["d1", "d2"]
    assert real["data"]["drafts"] == expected_rows
    assert real["data"]["missing"] == []
    assert real["applied"] is True
    assert "preview" not in real


def test_drafts_delete_refs_validation(rec, monkeypatch):
    """Test 17: missing, empty, non-list, empty entry, non-string, over 150,
    and non-boolean permanent refuse; and data.missing names a ref the CLI
    did not report."""
    bad_params = [
        {},
        {"refs": []},
        {"refs": "d1"},
        {"refs": ["d1", ""]},
        {"refs": ["d1", 5]},
        {"refs": ["d1", None]},
        {"refs": [f"d{i}" for i in range(151)]},
        {"refs": ["d1"], "permanent": "yes"},
        {"refs": ["d1"], "permanent": 1},
        {"refs": ["d1"], "permanent": None},
    ]
    for params in bad_params:
        for confirm in (None, True):
            rec["argv"] = []
            r = tools.MAIL_TOOL.dispatch("drafts_delete", params, confirm=confirm)
            refusal = r if r.get("validation") else r.get("preview", r)
            assert r["success"] is False, (params, confirm)
            assert refusal["validation"] is True, (params, confirm, r)
            assert rec["argv"] == [], (params, confirm)

    # Partial/failed report: the CLI returned only d1, so d2 is missing.
    payload = {"action": "trashed", "count": 1, "dry_run": False,
               "kind": "message", "ids": ["d1"]}
    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(payload)],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1", "d2"]}, confirm=True
    )
    assert r["success"] is True
    assert r["applied"] is False
    assert r["data"]["count"] == 1
    assert r["data"]["missing"] == ["d2"]


def test_drafts_delete_dedupe_and_bool_count(rec, monkeypatch):
    """Design §7: repeated refs are deduped before applied/missing; a boolean
    count is not a numeric count."""
    payload = {"action": "trashed", "count": 0, "dry_run": False,
               "kind": "message", "ids": []}
    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(payload)],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1", "d1"]}, confirm=True
    )
    assert r["success"] is True, r
    assert r["applied"] is False
    assert r["data"]["missing"] == ["d1"]

    # A CLI count matching the raw list length but not the deduped length must
    # not read as applied.
    dup_count = {"action": "trashed", "count": 2, "dry_run": False,
                 "kind": "message", "ids": ["d1"]}
    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(dup_count)],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1", "d1"]}, confirm=True
    )
    assert r["success"] is True, r
    assert r["applied"] is False

    bool_payload = {"action": "trashed", "count": True, "dry_run": False,
                    "kind": "message", "ids": ["d1"]}
    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(bool_payload)],
    )
    r = tools.MAIL_TOOL.dispatch("drafts_delete", {"refs": ["d1"]}, confirm=True)
    assert r["success"] is True, r
    assert r["applied"] is False


def test_drafts_delete_deny_path(rec, monkeypatch):
    """Test 18: exit 6 returns the policy refusal with no preview rows, on the
    dry run as well as the confirming call."""
    denied = make_proc(stdout="refused by the confirmation policy", returncode=6)
    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), denied],
    )
    r = tools.MAIL_TOOL.dispatch("drafts_delete", {"refs": ["d1"]})
    assert r["success"] is False
    assert r["preview"]["exit_code"] == 6
    assert r["preview"]["meaning"] == "policy-denied"
    assert r["preview"]["policy_denied"] is True
    assert r["preview"]["data"] is None
    assert "drafts" not in r["preview"]
    assert "confirmation policy" in r["preview"]["raw"]

    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), denied],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1"]}, confirm=True
    )
    assert r["success"] is False
    assert r["exit_code"] == 6
    assert r["policy_denied"] is True
    assert r["data"] is None
    assert r["applied"] is False


def test_drafts_delete_refusal_keeps_shipped_wording(rec, monkeypatch):
    """Test 21: a refs-shape refusal and a failed dry run carry the shipped
    next_step, never the operational wording."""
    for params in ({"refs": []}, {"refs": ["d1"], "permanent": "yes"}):
        r = tools.MAIL_TOOL.dispatch("drafts_delete", params)
        assert r["success"] is False
        assert r["next_step"] == (
            "Nothing changed and the CLI was never run: local validation failed. "
            "Fix the parameters (see preview), then call again."
        )
        assert "Trash" not in r["next_step"]
        assert "cannot be undone" not in r["next_step"]

    failing = make_proc(stdout="boom", returncode=5)
    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), failing],
    )
    r = tools.MAIL_TOOL.dispatch("drafts_delete", {"refs": ["d1"]})
    assert r["success"] is False
    assert "dry-run failed" in r["next_step"].lower()
    assert "Trash" not in r["next_step"]
    assert "cannot be undone" not in r["next_step"]


def test_cross_action_params_refused(rec, spool):
    """Test 22: permanent on trash and detach on send refuse; shipped paths
    still pass."""
    for action, params in (
        ("trash", {"refs": ["m1"], "permanent": True}),
        ("send", {"to": "x@y.z", "subject": "Hi", "body": "b", "detach": ["a.pdf"]}),
        ("drafts_delete", {"refs": ["d1"], "permanent": True, "attach": []}),
    ):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch(action, params, confirm=True)
        assert r["success"] is False and r["validation"] is True, (action, params)
        assert rec["argv"] == [], action

    body_file = _staged(spool, "body.txt")
    shipped = [
        ("drafts_create", {"to": "x@y.z", "subject": "Hi",
                           "body_path": str(body_file)}),
        ("reply_draft", {"id": "m1",
                         "body_path": str(body_file)}),
        ("trash", {"refs": ["m1"]}),
        ("move", {"refs": ["m1"], "into": "Archive"}),
        ("label", {"refs": ["m1"], "label": "Work"}),
        ("unlabel", {"refs": ["m1"], "label": "Work"}),
        ("mark", {"refs": ["m1"], "read": True}),
        ("send", {"to": "x@y.z", "subject": "Hi", "body": "b", "format": "html"}),
        ("drafts_create", {"to": "x@y.z", "subject": "Hi", "body": "b", "format": "html"}),
        ("reply_draft", {"id": "m1", "body": "t", "format": "html"}),
    ]
    for action, params in shipped:
        r = tools.MAIL_TOOL.dispatch(action, params, confirm=True)
        assert r.get("validation") is not True, (action, params, r.get("error"))


def test_drafts_delete_filter_refused(rec):
    """Test 23: a call carrying filter or all alongside refs refuses before
    argv."""
    for params in (
        {"refs": ["d1"], "filter": {"folder": "Drafts"}},
        {"refs": ["d1"], "all": True},
    ):
        for confirm in (None, True):
            rec["argv"] = []
            r = tools.MAIL_TOOL.dispatch("drafts_delete", params, confirm=confirm)
            refusal = r if r.get("validation") else r.get("preview", r)
            assert r["success"] is False, (params, confirm)
            assert refusal["validation"] is True, (params, confirm, r)
            assert "filter" in refusal["error"], (params, refusal["error"])
            assert rec["argv"] == [], (params, confirm)


def test_drafts_delete_applied_all_refused(rec, monkeypatch):
    """Test 24: a confirm where every ref is refused returns applied: false,
    success: true, count: 0, and missing naming every ref."""
    payload = {"action": "trashed", "count": 0, "dry_run": False,
               "kind": "message", "ids": []}
    _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(payload)],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_delete", {"refs": ["d1", "d2"]}, confirm=True
    )
    assert r["applied"] is False
    assert r["success"] is True
    assert r["data"]["count"] == 0
    assert r["data"]["missing"] == ["d1", "d2"]


def test_drafts_update_id_and_subject(rec, monkeypatch):
    """Test 25: missing, empty, non-string, list and boolean id refuse; a
    non-string subject refuses; an empty subject passes through and the
    envelope omits name."""
    for bad_id in (None, "", 5, ["d1"], True):
        params = {"subject": "New"} if bad_id is None else {"id": bad_id, "subject": "New"}
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch("drafts_update", params)
        assert r["success"] is False and r["validation"] is True, bad_id
        assert "id" in r["error"], (bad_id, r["error"])
        assert rec["argv"] == [], bad_id

    for bad_subject in (5, ["x"], True, None):
        rec["argv"] = []
        r = tools.MAIL_TOOL.dispatch(
            "drafts_update", {"id": "d1", "subject": bad_subject}
        )
        assert r["success"] is False and r["validation"] is True, bad_subject
        assert "subject" in r["error"], (bad_subject, r["error"])
        assert rec["argv"] == [], bad_subject

    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload(name=""))],
    )
    r = tools.MAIL_TOOL.dispatch("drafts_update", {"id": "d1", "subject": ""})
    assert r["success"] is True, r
    args = tail_without_globals(seen[-1]["argv"])
    assert args[args.index("--subject") + 1] == ""
    assert "name" not in r["data"]


def test_drafts_update_rename_pair(rec, spool, monkeypatch):
    """Test 32: one update carries attach (new basename) and detach (old
    name); both are pinned in argv. The CLI runs every --detach against the
    loaded draft before DraftUpdate uploads the --attach file, so replacing
    an attachment with the same name in one call works."""
    new = _staged(spool, "new-name.pdf")
    seen = _queued(
        monkeypatch, rec,
        [proc_json(_drafts_rows_payload()), proc_json(_updated_payload())],
    )
    r = tools.MAIL_TOOL.dispatch(
        "drafts_update",
        {"id": "d1", "detach": ["old-name.pdf"], "attach": [str(new)]},
    )
    assert r["success"] is True, r
    args = tail_without_globals(seen[-1]["argv"])
    assert args == [
        "mail", "drafts", "update", "--yes",
        f"--attach={new.resolve()}",
        "--detach", "old-name.pdf",
        "--", "d1",
    ]
    # attach precedes detach in the wrapper argv; the CLI resolves the detach
    # against the loaded draft and removes it before DraftUpdate uploads.
    assert args.index(f"--attach={new.resolve()}") < args.index("--detach")


# --- folder management: mail folders/labels and drive folders -----------------
#
# Reference resolution costs one list read before the mutation, so these cases
# use a queued recorder: `procs` is consumed one subprocess call at a time and
# `argvs` keeps every argv a case produced.

FOLDERS = [
    {"id": "f1", "name": "Archive", "color": "#8080FF", "type": 3,
     "path": "Archive", "parent": "", "notify": True},
    {"id": "f2", "name": "Receipts", "color": "#8080FF", "type": 3,
     "path": "Archive/Receipts", "parent": "f1"},
    {"id": "f3", "name": "Tax", "color": "#AAAAAA", "type": 3,
     "path": "Tax", "parent": "", "notify": False},
]

LABELS = [
    {"id": "l1", "name": "donation", "color": "#8080FF", "type": 1},
    {"id": "l2", "name": "gift-aid", "color": "#8080FF", "type": 1},
]


@pytest.fixture
def recq(monkeypatch, tmp_path):
    """Recorder over subprocess.run that pops one queued proc per call."""
    fake_bin = tmp_path / "proton"
    fake_bin.write_text("#!/bin/sh\ntrue\n")
    monkeypatch.setattr(runner, "PROTON_BIN", fake_bin)
    calls = {"argv": [], "argvs": [], "procs": [], "inputs": []}

    def fake_run(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        calls["argv"] = list(args)
        calls["argvs"].append(list(args))
        calls["inputs"].append(input)
        calls["timeout"] = timeout
        queue = calls["procs"]
        return queue.pop(0) if queue else make_proc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def _list_payload(tree: str, rows: list):
    return proc_json({tree: rows, "count": len(rows)})


def _not_found_proc():
    return make_proc(stdout="no such item", returncode=3)


# --- mailboxes_list ----------------------------------------------------------


@pytest.mark.parametrize("kind, tree", [("folder", "folders"), ("label", "labels")])
def test_mailboxes_list_argv_per_kind(recq, kind, tree):
    recq["procs"] = [_list_payload(tree, FOLDERS if tree == "folders" else LABELS)]
    r = tools.MAIL_TOOL.dispatch("mailboxes_list", {"kind": kind})
    assert r["success"] is True
    assert tail_without_globals(recq["argv"]) == ["mail", "settings", tree, "list"]
    assert "--dry-run" not in recq["argv"]


@pytest.mark.parametrize("kind", [None, "", "folders", 3, True])
def test_mailboxes_list_requires_a_known_kind(recq, kind):
    r = tools.MAIL_TOOL.dispatch("mailboxes_list", {"kind": kind} if kind is not None else {})
    assert r["validation"] is True
    assert recq["argvs"] == []
    assert "kind" in r["error"]


# --- mailbox_create ----------------------------------------------------------


def test_mailbox_create_folder_argv_and_requested(recq):
    recq["procs"] = [proc_json({"action": "created", "count": 1, "kind": "folder",
                                "name": "Receipts", "ids": ["f9"]})]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_create",
        {"kind": "folder", "name": "Receipts", "color": "#8080FF",
         "parent": "f1", "notify": True},
    )
    assert tail_without_globals(recq["argv"]) == [
        "mail", "settings", "folders", "create",
        "--name", "Receipts", "--color", "#8080FF",
        "--parent", "f1", "--notify=true",
    ]
    assert "--" not in recq["argv"]
    assert r["applied"] is False and r["dry_run"] is True
    assert r["preview"]["requested"] == {
        "name": "Receipts", "color": "#8080FF", "parent": "f1", "notify": True,
    }


def test_mailbox_create_label_minimal_argv(recq):
    recq["procs"] = [proc_json({"action": "created", "count": 1, "kind": "label",
                                "name": "donation", "ids": ["l9"]})]
    r = tools.MAIL_TOOL.dispatch("mailbox_create", {"kind": "label", "name": "donation"})
    assert tail_without_globals(recq["argv"]) == [
        "mail", "settings", "labels", "create", "--name", "donation",
    ]
    assert r["preview"]["requested"] == {"name": "donation"}


def test_mailbox_create_label_echoes_color(recq):
    """A label's colour reaches argv and the preview echo (design §3.4).

    `parent`/`notify` are folder-only, but `color` applies to both trees, so a
    label create that passes one must show it before approval.
    """
    recq["procs"] = [proc_json({"action": "created", "count": 1, "kind": "label",
                                "name": "donation", "ids": ["l9"]})]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_create", {"kind": "label", "name": "donation", "color": "olive"}
    )
    assert tail_without_globals(recq["argv"]) == [
        "mail", "settings", "labels", "create", "--name", "donation", "--color", "olive",
    ]
    assert r["preview"]["requested"] == {"name": "donation", "color": "olive"}


def test_mailbox_create_notify_false_is_emitted(recq):
    recq["procs"] = [proc_json({"action": "created", "count": 1})]
    tools.MAIL_TOOL.dispatch(
        "mailbox_create", {"kind": "folder", "name": "Quiet", "notify": False}
    )
    assert "--notify=false" in recq["argv"]
    assert "--notify" not in recq["argv"]


@pytest.mark.parametrize(
    "params, needle",
    [
        ({"kind": "folder"}, "'name'"),
        ({"kind": "folder", "name": ""}, "non-empty"),
        ({"kind": "folder", "name": "   "}, "non-empty"),
        ({"kind": "folder", "name": 5}, "non-empty"),
        ({"kind": "folder", "name": "x", "color": ""}, "color"),
        ({"kind": "folder", "name": "x", "parent": ""}, "parent"),
        ({"kind": "folder", "name": "x", "notify": "yes"}, "notify"),
        ({"kind": "label", "name": "x", "parent": "f1"}, "parent"),
        ({"kind": "label", "name": "x", "notify": False}, "notify"),
    ],
)
def test_mailbox_create_validation(recq, params, needle):
    for confirm in (False, True):
        r = tools.MAIL_TOOL.dispatch("mailbox_create", params, confirm=confirm)
        assert r["success"] is False, (params, confirm)
        assert needle in str(r), (params, confirm, r)
    assert recq["argvs"] == []


# --- mailbox_update ----------------------------------------------------------


def test_mailbox_update_argv_uses_resolved_id(recq):
    recq["procs"] = [
        _list_payload("folders", FOLDERS),
        proc_json({"action": "updated", "count": 1, "kind": "folder",
                   "name": "Archive2", "ids": ["f1"]}),
    ]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_update",
        {"kind": "folder", "ref": "Archive", "name": "Archive2",
         "color": "#123456", "parent": "none", "notify": False},
        confirm=True,
    )
    assert recq["argvs"][0][4:] == ["mail", "settings", "folders", "list"]
    assert recq["argvs"][1][4:] == [
        "mail", "settings", "folders", "update",
        "--name", "Archive2", "--color", "#123456",
        "--parent", "none", "--notify=false", "--", "f1",
    ]
    assert r["applied"] is True
    assert r["data"]["action"] == "updated"


def test_mailbox_update_label_omits_folder_only_flags(recq):
    recq["procs"] = [
        _list_payload("labels", LABELS),
        proc_json({"action": "updated", "count": 1, "kind": "label", "ids": ["l1"]}),
    ]
    tools.MAIL_TOOL.dispatch(
        "mailbox_update", {"kind": "label", "ref": "donation", "name": "donations"},
        confirm=True,
    )
    argv = recq["argvs"][1]
    assert "--parent" not in argv and "--notify" not in argv
    assert argv[-2:] == ["--", "l1"]


def test_mailbox_update_notify_true_is_spelled_out(recq):
    """Rev 3's MAJOR: update acts only on a flag it saw changed, so both
    values travel as `--notify=<value>`."""
    recq["procs"] = [_list_payload("folders", FOLDERS), proc_json({"action": "updated"})]
    tools.MAIL_TOOL.dispatch(
        "mailbox_update", {"kind": "folder", "ref": "f1", "notify": True}, confirm=True
    )
    assert "--notify=true" in recq["argvs"][1]


@pytest.mark.parametrize(
    "params, needle",
    [
        ({"kind": "folder"}, "'ref'"),
        ({"kind": "folder", "ref": "f1"}, "at least one"),
        ({"kind": "folder", "ref": "f1", "name": ""}, "non-empty"),
        ({"kind": "folder", "ref": "f1", "name": "  "}, "non-empty"),
        ({"kind": "label", "ref": "l1", "color": "#fff", "parent": "f1"}, "parent"),
        ({"kind": "folder", "ref": 5, "name": "x"}, "'ref'"),
    ],
)
def test_mailbox_update_validation(recq, params, needle):
    for confirm in (False, True):
        r = tools.MAIL_TOOL.dispatch("mailbox_update", params, confirm=confirm)
        assert r["success"] is False, (params, confirm)
        assert needle in str(r), (params, confirm, r)
    assert recq["argvs"] == []


def test_mailbox_update_resolution_refusals(recq):
    recq["procs"] = [_list_payload("folders", FOLDERS)]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_update", {"kind": "folder", "ref": "Nope", "name": "x"}
    )
    assert r["preview"]["validation"] is True
    assert r["preview"]["reason"] == "not_found"
    assert len(recq["argvs"]) == 1  # only the list read ran

    dups = [{"id": "d1", "name": "Dup"}, {"id": "d2", "name": "dup"}]
    recq["argvs"] = []
    recq["procs"] = [_list_payload("folders", dups)]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_update", {"kind": "folder", "ref": "DUP", "name": "x"}
    )
    assert r["preview"]["reason"] == "ambiguous"
    assert r["preview"]["candidates"] == ["d1", "d2"]
    assert len(recq["argvs"]) == 1


def test_mailbox_update_list_failure_is_untagged(recq):
    recq["procs"] = [make_proc(stdout="auth", returncode=2)]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_update", {"kind": "folder", "ref": "Archive", "name": "x"},
        confirm=True,
    )
    assert r["success"] is False
    assert r["auth_required"] is True
    assert "validation" not in r
    assert len(recq["argvs"]) == 1


# --- mailbox_delete ----------------------------------------------------------


def test_mailbox_delete_preview_and_real_argv(recq):
    recq["procs"] = [
        _list_payload("folders", FOLDERS),
        proc_json({"action": "deleted", "count": 2, "kind": "folder",
                   "ids": ["f1", "f3"]}),
    ]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_delete", {"kind": "folder", "refs": ["Archive", "f3"]}
    )
    assert tail_without_globals(recq["argvs"][1]) == [
        "mail", "settings", "folders", "delete", "--", "f1", "f3",
    ]
    assert "--yes" not in recq["argvs"][1]
    assert recq["argvs"][1][:5] == [
        str(runner.PROTON_BIN), "--output", "json", "--no-input", "--dry-run",
    ]
    assert r["preview"]["resolved_rows"] == [
        {"id": "f1", "name": "Archive", "path": "Archive", "color": "#8080FF"},
        {"id": "f3", "name": "Tax", "path": "Tax", "color": "#AAAAAA"},
    ]

    recq["argvs"] = []
    recq["procs"] = [
        _list_payload("folders", FOLDERS),
        proc_json({"action": "deleted", "count": 2, "kind": "folder",
                   "ids": ["f1", "f3"]}),
    ]
    r2 = tools.MAIL_TOOL.dispatch(
        "mailbox_delete", {"kind": "folder", "refs": ["f1", "f3"]}, confirm=True
    )
    assert recq["argvs"][1][:5] == [
        str(runner.PROTON_BIN), "--output", "json", "--no-input", "--yes",
    ]
    assert "--dry-run" not in recq["argvs"][1]
    assert r2["applied"] is True


def test_mailbox_delete_ref_alias_and_cap_boundary(recq):
    rows = [{"id": f"id{i}", "name": f"n{i}"} for i in range(100)]
    recq["procs"] = [_list_payload("folders", rows), proc_json({"action": "deleted"})]
    ok = tools.MAIL_TOOL.dispatch(
        "mailbox_delete", {"kind": "folder", "ref": "id0"}, confirm=True
    )
    assert ok["success"] is True
    assert recq["argvs"][1][-2:] == ["--", "id0"]

    recq["argvs"] = []
    recq["procs"] = [_list_payload("folders", rows), proc_json({"action": "deleted"})]
    ok = tools.MAIL_TOOL.dispatch(
        "mailbox_delete",
        {"kind": "folder", "refs": [f"id{i}" for i in range(100)]},
        confirm=True,
    )
    assert ok["success"] is True
    assert recq["argvs"][1][-101] == "--"
    assert recq["argvs"][1][-100:] == [f"id{i}" for i in range(100)]

    recq["argvs"] = []
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_delete",
        {"kind": "folder", "refs": [f"id{i}" for i in range(101)]},
        confirm=True,
    )
    assert r["validation"] is True and "100" in r["error"]
    assert recq["argvs"] == []


@pytest.mark.parametrize(
    "params, needle",
    [
        ({"kind": "folder"}, "refs"),
        ({"kind": "folder", "refs": "f1"}, "list"),
        ({"kind": "folder", "refs": []}, "at least one"),
        ({"kind": "folder", "refs": ["f1", ""]}, "non-empty"),
        ({"kind": "folder", "refs": ["f1", 2]}, "non-empty"),
    ],
)
def test_mailbox_delete_shape_refusals(recq, params, needle):
    for confirm in (False, True):
        r = tools.MAIL_TOOL.dispatch("mailbox_delete", params, confirm=confirm)
        assert r["success"] is False, params
        assert needle in str(r), (params, r)
    assert recq["argvs"] == []


# --- mailbox_reorder ---------------------------------------------------------


def test_mailbox_reorder_refs_argv_and_row_order(recq):
    recq["procs"] = [
        _list_payload("folders", FOLDERS),
        proc_json({"action": "reordered", "count": 3, "kind": "folder",
                   "ids": ["f3", "f1", "f2"]}),
    ]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_reorder", {"kind": "folder", "refs": ["Tax", "Archive"]}
    )
    assert tail_without_globals(recq["argvs"][1]) == [
        "mail", "settings", "folders", "reorder", "--", "f3", "f1",
    ]
    assert [row["id"] for row in r["preview"]["resolved_rows"]] == ["f3", "f1"]


def test_mailbox_reorder_alphabetical_argv(recq):
    recq["procs"] = [proc_json({"action": "reordered", "count": 3, "kind": "label"})]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_reorder", {"kind": "label", "alphabetical": True}, confirm=True
    )
    assert recq["argvs"][0][4:] == [
        "mail", "settings", "labels", "reorder", "--alphabetical", "--",
    ]
    assert r["success"] is True


@pytest.mark.parametrize(
    "params, needle",
    [
        ({"kind": "folder"}, "requires"),
        ({"kind": "folder", "alphabetical": True, "refs": ["f1"]}, "not both"),
        ({"kind": "folder", "alphabetical": "yes"}, "boolean"),
        ({"kind": "folder", "refs": [f"id{i}" for i in range(101)]}, "100"),
    ],
)
def test_mailbox_reorder_rails(recq, params, needle):
    for confirm in (False, True):
        r = tools.MAIL_TOOL.dispatch("mailbox_reorder", params, confirm=confirm)
        assert r["success"] is False, params
        assert needle in str(r), (params, r)
    assert recq["argvs"] == []


def test_mailbox_reorder_accepts_100_refs(recq):
    rows = [{"id": f"id{i}", "name": f"n{i}"} for i in range(100)]
    recq["procs"] = [_list_payload("labels", rows), proc_json({"action": "reordered"})]
    r = tools.MAIL_TOOL.dispatch(
        "mailbox_reorder",
        {"kind": "label", "refs": [f"id{i}" for i in range(100)]},
        confirm=True,
    )
    assert r["success"] is True


def test_mailbox_reorder_uses_caller_order(recq):
    """The wrapper never reorders the refs it was given (the CLI owns order)."""
    recq["procs"] = [_list_payload("folders", FOLDERS), proc_json({"action": "reordered"})]
    tools.MAIL_TOOL.dispatch(
        "mailbox_reorder", {"kind": "folder", "refs": ["Tax", "Archive"]}, confirm=True
    )
    assert recq["argvs"][1][-2:] == ["f3", "f1"]


# --- gating sets -------------------------------------------------------------


def test_folder_actions_are_gated():
    assert tools.MAILBOX_ACTIONS <= tools.MAIL_TOOL.GATED_ACTIONS
    assert tools.DRIVE_FOLDER_ACTIONS <= tools.DRIVE_TOOL.GATED_ACTIONS
    assert "mailboxes_list" not in tools.MAIL_TOOL.GATED_ACTIONS


# --- drive folder actions ----------------------------------------------------


def test_drive_create_pre_check_then_create(recq):
    recq["procs"] = [
        _not_found_proc(),
        proc_json({"action": "created", "count": 2, "kind": "folder",
                   "name": "/A/B", "paths": ["/A", "/A/B"]}),
    ]
    out = tools.DRIVE_TOOL.dispatch("create", {"path": "/A/B"})
    assert recq["argvs"][0][4:] == ["drive", "items", "get", "/A/B"]
    assert tail_without_globals(recq["argvs"][1]) == [
        "drive", "items", "create", "--", "/A/B",
    ]
    assert recq["argvs"][1][:5] == [
        str(runner.PROTON_BIN), "--output", "json", "--no-input", "--dry-run",
    ]
    assert out["applied"] is False and out["dry_run"] is True
    assert out["preview"]["data"]["count"] == 2


def test_drive_create_already_exists_short_circuits(recq):
    recq["procs"] = [proc_json({"type": "folder", "link_id": "L1", "name": "B"})]
    out = tools.DRIVE_TOOL.dispatch("create", {"path": "/A/B"}, confirm=True)
    assert len(recq["argvs"]) == 1  # one get, no create
    assert out["success"] is True
    assert out["applied"] is False
    assert out["already_exists"] is True
    assert out["ids"] == ["L1"]
    assert out["data"] == {
        "action": "created", "count": 0, "dry_run": False,
        "kind": "folder", "name": "/A/B",
    }


def test_drive_create_already_exists_preview_envelope(recq):
    recq["procs"] = [proc_json({"type": "folder", "link_id": "L1"})]
    out = tools.DRIVE_TOOL.dispatch("create", {"path": "/A/B"})
    assert len(recq["argvs"]) == 1
    assert out["success"] is True and out["applied"] is False
    assert out["dry_run"] is True
    assert out["already_exists"] is True
    assert out["next_step"] == "Nothing changed: the folder already exists."
    assert out["preview"]["data"]["dry_run"] is True
    assert out["preview"]["data"]["count"] == 0


def test_drive_create_file_conflict(recq):
    recq["procs"] = [proc_json({"type": "file", "link_id": "L2"})]
    out = tools.DRIVE_TOOL.dispatch("create", {"path": "/A/B"}, confirm=True)
    assert len(recq["argvs"]) == 1
    assert out["success"] is False
    assert out["conflict"] is True
    assert "/A/B" in out["error"]


def test_drive_create_get_failure_passes_through(recq):
    recq["procs"] = [make_proc(stdout="auth", returncode=2)]
    out = tools.DRIVE_TOOL.dispatch("create", {"path": "/A/B"}, confirm=True)
    assert out["success"] is False
    assert out["auth_required"] is True
    assert "validation" not in out
    assert len(recq["argvs"]) == 1


@pytest.mark.parametrize("path", [None, "", "A/B", 5])
def test_drive_create_requires_absolute_path(recq, path):
    r = tools.DRIVE_TOOL.dispatch("create", {"path": path} if path is not None else {})
    assert r["success"] is False
    assert r["preview"]["validation"] is True
    assert "path" in r["preview"]["error"]
    assert recq["argvs"] == []


def test_drive_rename_argv(recq):
    recq["procs"] = [proc_json({"action": "updated", "count": 1, "name": "B"})]
    out = tools.DRIVE_TOOL.dispatch("rename", {"path": "/A/B", "name": "C"})
    assert tail_without_globals(recq["argv"]) == [
        "drive", "items", "update", "--name", "C", "--", "/A/B",
    ]
    assert out["preview"]["requested_name"] == "C"
    assert out["applied"] is False


@pytest.mark.parametrize(
    "params, needle",
    [
        ({"path": "A/B", "name": "C"}, "path"),
        ({"path": "/A/B"}, "name"),
        ({"path": "/A/B", "name": "  "}, "name"),
        ({"path": "/A/B", "name": "C/D"}, "'/'"),
    ],
)
def test_drive_rename_validation(recq, params, needle):
    for confirm in (False, True):
        r = tools.DRIVE_TOOL.dispatch("rename", params, confirm=confirm)
        assert r["success"] is False, params
        assert needle in str(r), (params, r)
    assert recq["argvs"] == []


def test_drive_move_paths_argv(recq):
    recq["procs"] = [proc_json({"action": "moved", "count": 2, "kind": "item",
                                "ids": ["i1", "i2"]})]
    out = tools.DRIVE_TOOL.dispatch(
        "move", {"paths": ["/a", "/b"], "into": "/dst"}
    )
    assert tail_without_globals(recq["argv"]) == [
        "drive", "items", "move", "--into", "/dst", "--", "/a", "/b",
    ]
    assert "--limit" not in recq["argv"]
    assert out["preview"]["into"] == "/dst"
    assert "filter" not in out["preview"]


@pytest.mark.parametrize("action", ["move", "copy"])
def test_drive_relocate_filter_argv_and_echo(recq, action):
    recq["procs"] = [proc_json({"action": "moved", "count": 1, "ids": ["i1"]})]
    out = tools.DRIVE_TOOL.dispatch(
        action,
        {"into": "/dst",
         "filter": {"keyword": "tmp", "recursive": True, "limit": 10}},
    )
    assert tail_without_globals(recq["argv"]) == [
        "drive", "items", action, "--into", "/dst",
        "--keyword", "tmp", "--recursive", "--limit", "10", "--",
    ]
    assert out["preview"]["filter"] == {
        "keyword": "tmp", "recursive": True, "limit": 10,
    }
    assert "note" not in out["preview"]


def test_drive_move_filter_defaults_limit_150(recq):
    recq["procs"] = [proc_json({"action": "moved"})]
    out = tools.DRIVE_TOOL.dispatch(
        "move", {"into": "/dst", "filter": {"scope": "/x"}}
    )
    argv = recq["argv"]
    assert argv[-3:] == ["--limit", "150", "--"]
    assert out["preview"]["filter"]["limit"] == 150


def test_drive_move_all_rail_preview_then_real(recq):
    recq["procs"] = [proc_json({"action": "moved", "count": 9, "ids": ["i1"]})]
    out = tools.DRIVE_TOOL.dispatch("copy", {"into": "/dst", "filter": {"all": True}})
    argv = recq["argv"]
    assert "--all" in argv
    assert "--limit" not in argv
    assert argv[:5] == [
        str(runner.PROTON_BIN), "--output", "json", "--no-input", "--dry-run",
    ]
    assert out["preview"]["filter"]["all"] is True
    assert "whole drive" in out["preview"]["note"]

    recq["procs"] = [proc_json({"action": "copied", "count": 9, "ids": ["i1"]})]
    out2 = tools.DRIVE_TOOL.dispatch(
        "copy", {"into": "/dst", "filter": {"all": True}}, confirm=True
    )
    assert "--all" in recq["argv"]
    assert "--dry-run" not in recq["argv"]
    assert out2["applied"] is True


def test_drive_move_all_needs_confirm_on_the_real_path(recq):
    """The rail is enforced in the tool layer too, not just by dispatch."""
    r = tools.DRIVE_TOOL._mutate(
        "move", {"into": "/dst", "filter": {"all": True}}, dry_run=False
    )
    assert r["validation"] is True
    assert "confirm" in r["error"]
    assert recq["argvs"] == []


def test_drive_move_all_with_narrowing_has_no_note(recq):
    recq["procs"] = [proc_json({"action": "moved"})]
    out = tools.DRIVE_TOOL.dispatch(
        "move", {"into": "/dst", "filter": {"all": True, "keyword": "x"}}
    )
    assert "note" not in out["preview"]


@pytest.mark.parametrize(
    "params, needle",
    [
        ({"into": "/dst"}, "paths"),
        ({"into": "dst", "paths": ["/a"]}, "into"),
        ({"into": "/dst", "paths": ["a"]}, "absolute"),
        ({"into": "/dst", "paths": "/a"}, "list"),
        ({"into": "/dst", "filter": {"recursive": True}}, "selection"),
        ({"into": "/dst", "filter": {"limit": 5}}, "selection"),
        ({"into": "/dst", "filter": {"all": False}}, "selection"),
        ({"into": "/dst", "filter": {}}, "selection"),
        ({"into": "/dst", "filter": {"limit": 0}}, "positive"),
        ({"into": "/dst", "filter": {"scope": "/x", "limit": "5"}}, "integer"),
        ({"into": "/dst", "filter": {"scope": "/x", "limit": True}}, "integer"),
        ({"into": "/dst", "filter": {"scope": 5}}, "string"),
        ({"into": "/dst", "filter": {"scope": "/x", "all": "yes"}}, "boolean"),
        ({"into": "/dst", "filter": {"scope": "/x", "recursive": "yes"}}, "boolean"),
        ({"into": "/dst", "filter": {"scope": "/x", "bogus": 1}}, "unknown"),
        ({"into": "/dst", "filter": "/x"}, "object"),
    ],
)
def test_drive_relocate_validation(recq, params, needle):
    for action in ("move", "copy"):
        for confirm in (False, True):
            r = tools.DRIVE_TOOL.dispatch(action, params, confirm=confirm)
            assert r["success"] is False, (action, params, confirm)
            assert needle in str(r), (action, params, confirm, r)
    assert recq["argvs"] == []


def test_drive_relocate_path_cap_boundary(recq):
    recq["procs"] = [proc_json({"action": "moved"})]
    ok = tools.DRIVE_TOOL.dispatch(
        "move", {"into": "/dst", "paths": [f"/p{i}" for i in range(50)]}, confirm=True
    )
    assert ok["success"] is True

    recq["argvs"] = []
    r = tools.DRIVE_TOOL.dispatch(
        "move", {"into": "/dst", "paths": [f"/p{i}" for i in range(51)]}, confirm=True
    )
    assert r["validation"] is True and "50" in r["error"]
    assert recq["argvs"] == []


def test_drive_relocate_paths_plus_recursive_filter_accepted(recq):
    """Rev 11: the selection rule binds only a call with no paths."""
    recq["procs"] = [proc_json({"action": "moved"})]
    out = tools.DRIVE_TOOL.dispatch(
        "move", {"into": "/dst", "paths": ["/a"], "filter": {"recursive": True}}
    )
    assert out["success"] is True
    assert "--recursive" in recq["argv"]


def test_drive_move_preview_envelope(recq):
    recq["procs"] = [proc_json({"action": "moved", "count": 1, "ids": ["i1"]})]
    out = tools.DRIVE_TOOL.dispatch("move", {"paths": ["/a"], "into": "/dst"})
    assert out["success"] is True
    assert out["applied"] is False and out["dry_run"] is True
    assert out["action"] == "move"
    assert out["next_step"] == NEXT_STEP
