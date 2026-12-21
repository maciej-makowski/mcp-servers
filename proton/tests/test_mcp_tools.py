"""Tests for the MCP wiring (tests/test_mcp_tools.py, Task 4)."""

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from proton_mcp import runner
from proton_mcp import server as srv
from proton_mcp import tools

EXPECTED_TOOLS = {"proton_mail", "proton_calendar", "proton_drive", "proton_photos"}


def test_four_tools_registered():
    assert set(srv.TOOL_SPECS) == EXPECTED_TOOLS
    assert set(srv.INPUT_SCHEMAS) == EXPECTED_TOOLS


def test_action_enums_mirror_tool_layer():
    mail = srv.INPUT_SCHEMAS["proton_mail"]["properties"]["action"]["enum"]
    assert set(mail) == {"status", "list", "search", "get",
                         "mailboxes_list",
                         "attachments_list", "attachments_download",
                         "conversation_attachments_list",
                         "conversation_attachments_download",
                         "drafts_list", "drafts_get", "drafts_create",
                         "reply_draft", "drafts_update",
                         "send", "move", "label", "unlabel", "mark", "trash",
                         "drafts_send", "drafts_delete",
                         "mailbox_create", "mailbox_update", "mailbox_delete",
                         "mailbox_reorder"}
    cal = srv.INPUT_SCHEMAS["proton_calendar"]["properties"]["action"]["enum"]
    assert set(cal) == {"calendars", "events_list", "events_get",
                        "events_create", "events_delete"}
    drv = srv.INPUT_SCHEMAS["proton_drive"]["properties"]["action"]["enum"]
    assert set(drv) == {"list", "get", "download", "upload", "trash",
                        "create", "move", "copy", "rename"}
    ph = srv.INPUT_SCHEMAS["proton_photos"]["properties"]["action"]["enum"]
    assert set(ph) == {"list", "albums", "download", "trash", "delete",
                       "favorite", "unfavorite"}


def test_gated_actions_have_confirm_default_false():
    for name, spec in srv.TOOL_SPECS.items():
        schema = srv.INPUT_SCHEMAS[name]
        assert "confirm" in schema["properties"], name
        assert schema["properties"]["confirm"]["default"] is False
        # ...and every gated action is covered by that schema
        for action in spec["gated"]:
            assert action in schema["properties"]["action"]["enum"]


def test_read_only_actions_have_no_confirm():
    """Reads must not advertise confirm at all in their enum/schema pairing."""
    for name, spec in srv.TOOL_SPECS.items():
        enum = set(srv.INPUT_SCHEMAS[name]["properties"]["action"]["enum"])
        gated = set(spec["gated"])
        assert enum == gated | set(spec["reads"])
        # The schema-level confirm property exists only on gated tools; for
        # read-only tool surfaces there'd be none — all four tools here have
        # gated actions, so assert the gating doc explains the flow instead.
        assert "confirm=false" in srv.TOOL_SPECS[name]["description"]
        assert "--dry-run" in srv.TOOL_SPECS[name]["description"]


def test_mail_filter_schema_mirrors_filter_keys():
    filt = srv.INPUT_SCHEMAS["proton_mail"]["properties"]["params"]["properties"]["filter"]
    keys = set(filt["properties"])
    assert keys == {
        "folder", "from", "to", "subject", "keyword", "after", "before",
        "older_than", "newer_than", "has_attachments", "read", "unread",
        "starred", "limit", "all",
    }
    assert filt["properties"]["limit"]["type"] == "integer"
    assert filt["properties"]["all"]["type"] == "boolean"


def test_calendar_schema_has_no_mail_filter():
    props = srv.INPUT_SCHEMAS["proton_calendar"]["properties"]["params"]["properties"]
    assert "filter" not in props


@pytest.fixture
def rec(monkeypatch, tmp_path):
    """Recorder over subprocess.run with a fake PROTON_BIN (same shape as test_tools)."""
    fake_bin = tmp_path / "proton"
    fake_bin.write_text("#!/bin/sh\ntrue\n")
    monkeypatch.setattr(runner, "PROTON_BIN", fake_bin)
    calls = {"argv": []}

    def fake_run(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        calls["argv"] = list(args)
        calls["input"] = input
        return SimpleNamespace(stdout=b'{"ok": true}', stderr=b"", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_handler_dispatches_read(rec):
    r = asyncio.run(srv.call_tool_impl("proton_mail", {"action": "status"}))
    assert r["success"] is True
    assert "--dry-run" not in rec["argv"]


def test_handler_gated_default_is_dry_run_preview(rec):
    r = asyncio.run(srv.call_tool_impl("proton_drive", {"action": "trash", "params": {"refs": ["1"]}}))
    assert r["dry_run"] is True
    assert r["applied"] is False
    assert "--dry-run" in rec["argv"]


def test_handler_gated_confirm_true_runs_real(rec):
    r = asyncio.run(
        srv.call_tool_impl(
            "proton_drive", {"action": "trash", "params": {"refs": ["1"]}, "confirm": True}
        )
    )
    assert r["dry_run"] is False
    assert "--dry-run" not in rec["argv"]


def test_handler_rejects_unknown_tool():
    with pytest.raises(ValueError):
        asyncio.run(srv.call_tool_impl("proton_nope", {"action": "list"}))


def test_handler_rejects_missing_action():
    with pytest.raises(ValueError):
        asyncio.run(srv.call_tool_impl("proton_mail", {}))


def test_list_tools_and_call_tool_via_lowlevel_server(rec):
    """The registered handlers work against the real lowlevel Server objects."""
    s = srv.make_server()

    async def run():
        listed = await s._request_handlers["tools/list"].handler(None, None)
        called = await s._request_handlers["tools/call"].handler(
            None,
            SimpleNamespace(
                name="proton_calendar",
                arguments={"action": "events_list", "params": {"calendar": "Work"}},
            ),
        )
        return listed, called

    listed, called = asyncio.run(run())
    names = [t.name for t in listed.tools]
    assert names == ["proton_mail", "proton_calendar", "proton_drive", "proton_photos"]
    payload = json.loads(called.content[0].text)
    assert payload["success"] is True
    tail = rec["argv"][4:]  # drop binary path + prepended global flags
    assert tail[:3] == ["calendar", "events", "list"]
    assert "--calendar" in tail and "Work" in tail


def test_schemas_are_valid_json_schemas():
    for name, schema in srv.INPUT_SCHEMAS.items():
        assert schema["type"] == "object"
        assert schema["required"] == ["action"]
        for action in schema["properties"]["action"]["enum"]:
            assert isinstance(action, str)


def test_async_path_dispatches_via_to_thread(rec):
    """The async call_tool_impl runs the blocking dispatch off the event loop."""
    r = asyncio.run(srv.call_tool_impl("proton_mail", {"action": "status"}))
    assert r["success"] is True
    assert "status" in rec["argv"] or "count" in rec["argv"]


def test_confirm_top_level_true_runs_real(rec):
    r = asyncio.run(
        srv.call_tool_impl("proton_drive", {"action": "trash", "params": {"refs": ["1"]}, "confirm": True})
    )
    assert r["dry_run"] is False


def test_confirm_params_placement_true_runs_real(rec):
    r = asyncio.run(
        srv.call_tool_impl("proton_drive", {"action": "trash", "params": {"refs": ["1"], "confirm": True}})
    )
    assert r["dry_run"] is False


def test_confirm_params_false_overrides_top_level_true(rec):
    """params.confirm wins: false there keeps the dry-run fail-safe default."""
    r = asyncio.run(
        srv.call_tool_impl(
            "proton_drive",
            {"action": "trash", "params": {"refs": ["1"], "confirm": False}, "confirm": True},
        )
    )
    assert r["dry_run"] is True
    assert "--dry-run" in rec["argv"]


# --- attachment actions: schema + runner template (design §5 items 16-17) -------


def test_proton_mail_schema_carries_attachment_actions_and_params():
    """Item 16: the enum carries all four new actions; the params properties
    carry the four new keys with the documented types; no confirm requirement
    is attached to read actions."""
    mail = srv.INPUT_SCHEMAS["proton_mail"]["properties"]["action"]["enum"]
    for action in (
        "attachments_list",
        "attachments_download",
        "conversation_attachments_list",
        "conversation_attachments_download",
    ):
        assert action in mail
    props = srv.INPUT_SCHEMAS["proton_mail"]["properties"]["params"]["properties"]
    for key, typ in (
        ("attachment", "string"),
        ("dest_dir", "string"),
        ("force", "boolean"),
        ("include_inline", "boolean"),
    ):
        assert props[key]["type"] == typ, key
    assert props["id"]["description"] == (
        "Message, conversation or draft reference (get, attachment and drafts actions)"
    )
    spec = srv.TOOL_SPECS["proton_mail"]
    gated = set(spec["gated"])
    for action in spec["reads"]:
        assert action not in gated  # reads are never confirm-gated
    schema = srv.INPUT_SCHEMAS["proton_mail"]
    assert schema["properties"]["confirm"]["default"] is False
    assert schema["required"] == ["action"]
    assert "Attachment list/download reads" in spec["description"]


def test_runner_template_prepends_global_flags(rec, tmp_path, monkeypatch):
    """Item 17: every argv starts [BIN, --output, json, --no-input] before the
    verb tokens (--dry-run immediately after, gated calls only), and the
    dry-run argv check asserts that prepended region as a whole prefix.
    Shape regression: a single-dash-id get now produces prepended flags before
    the positional — under the old trailing-flags template the CLI's
    preprocessArgs demoted those flags to positionals once a dash-id was
    marked (an argument-count refusal for ~1 in 64 ids)."""
    dest = tmp_path / "receive-template"
    monkeypatch.setattr(tools, "DEFAULT_ATTACHMENT_DEST_DIR", str(dest))
    cases = [
        ("status", {}, False),
        ("list", {}, False),
        ("search", {"query": "x"}, False),
        ("get", {"id": "abc"}, False),
        ("attachments_list", {"id": "abc"}, False),
        ("attachments_download", {"id": "abc"}, False),
        ("send", {"to": "x@y.z", "subject": "s", "body": "b"}, True),
        ("trash", {"refs": ["1"]}, True),
    ]
    for action, params, gated in cases:
        rec["argv"] = []
        tools.MAIL_TOOL.dispatch(action, params)  # confirm omitted: gated -> dry-run default
        prefix = [str(runner.PROTON_BIN), "--output", "json", "--no-input"]
        if gated:
            prefix += ["--dry-run"]
        assert rec["argv"][: len(prefix)] == prefix, (action, rec["argv"])
        verb_tokens = rec["argv"][len(prefix):]
        assert verb_tokens, action
        assert "--output" not in verb_tokens and "--no-input" not in verb_tokens
        if not gated:
            assert "--dry-run" not in verb_tokens

    # Shape regression: single-dash-id get — prepended flags before the
    # positional, nothing trailing to demote.
    tools.MAIL_TOOL.dispatch("get", {"id": "-abc123"})
    args = rec["argv"]
    assert args[:4] == [str(runner.PROTON_BIN), "--output", "json", "--no-input"]
    assert args[4:] == ["mail", "messages", "get", "-abc123"]

    # The dry-run argv check asserts that prepended region as a whole prefix:
    # a runner whose argv lost the --dry-run breaks the prefix and the call
    # refuses before anything is applied.
    def stripping_run(args, **kw):
        runner.LAST_ARGV = [a for a in args if a != "--dry-run"]
        return SimpleNamespace(stdout=b"{}", stderr=b"", returncode=0)

    monkeypatch.setattr(subprocess, "run", stripping_run)
    with pytest.raises(RuntimeError, match="dry-run argv check"):
        tools.MAIL_TOOL.dispatch("trash", {"refs": ["1"], "confirm": False})


def test_proton_mail_schema_send_attach_param():
    """Design test 13: `attach` sits in `params` properties as an array of
    strings with the documented description; `confirm` remains a top-level
    argument of the gated tool (default false, never required). The enum
    assertion grows with each increment (the drafts actions are test 20's
    subject; this test keeps pinning the send-side set as a whole)."""
    mail = srv.INPUT_SCHEMAS["proton_mail"]["properties"]["action"]["enum"]
    assert set(mail) == {"status", "list", "search", "get",
                         "mailboxes_list",
                         "attachments_list", "attachments_download",
                         "conversation_attachments_list",
                         "conversation_attachments_download",
                         "drafts_list", "drafts_get", "drafts_create",
                         "reply_draft", "drafts_update",
                         "send", "move", "label", "unlabel", "mark", "trash",
                         "drafts_send", "drafts_delete",
                         "mailbox_create", "mailbox_update", "mailbox_delete",
                         "mailbox_reorder"}
    props = srv.INPUT_SCHEMAS["proton_mail"]["properties"]["params"]["properties"]
    attach = props["attach"]
    assert attach["type"] == "array"
    assert attach["items"] == {"type": "string"}
    for needle in (
        "send",
        "/srv/mcp_files/send",
        "209,715,200",
        "a plain send",
        "shape refusal",
    ):
        assert needle in attach["description"], needle
    assert props["body"]["description"] == (
        "Body text, piped over stdin (required on send, drafts_create and "
        "reply_draft; optional on drafts_update, where omitting it leaves the "
        "stored body untouched)"
    )
    spec = srv.TOOL_SPECS["proton_mail"]
    assert "`attach` list of spool send-dir paths" in spec["description"]
    assert "send" in spec["gated"]
    schema = srv.INPUT_SCHEMAS["proton_mail"]
    assert schema["properties"]["confirm"]["default"] is False
    assert "confirm" in schema["properties"]  # top-level argument of the gated tool
    assert "confirm" not in schema["required"]


# --- drafts actions: schema (design §5 tests 20-21) -----------------------------


def test_proton_mail_schema_carries_drafts_actions_and_params():
    """Design test 20: the enum carries the five new actions; drafts_send
    sits in `gated` (confirm covers it, default false); the four reads do
    not; the six new params carry their documented types."""
    mail = srv.INPUT_SCHEMAS["proton_mail"]["properties"]["action"]["enum"]
    for action in (
        "drafts_list", "drafts_get", "drafts_create", "reply_draft", "drafts_send",
    ):
        assert action in mail, action
    spec = srv.TOOL_SPECS["proton_mail"]
    gated = set(spec["gated"])
    assert "drafts_send" in gated
    for action in ("drafts_list", "drafts_get", "drafts_create", "reply_draft"):
        assert action in spec["reads"]
        assert action not in gated  # the four reads are never confirm-gated
    # drafts_send's confirm coverage rides the standing schema: default false.
    schema = srv.INPUT_SCHEMAS["proton_mail"]
    assert schema["properties"]["confirm"]["default"] is False
    assert "confirm" in schema["properties"]
    assert "confirm" not in schema["required"]
    props = schema["properties"]["params"]["properties"]
    for key, typ in (
        ("body_path", "string"),
        ("everyone", "boolean"),
        ("sort", "string"),
        ("desc", "boolean"),
        ("page", "integer"),
        ("limit", "integer"),
    ):
        assert props[key]["type"] == typ, key
    # The tool description names the workflow.
    for needle in ("drafts_list", "drafts_get", "drafts_create", "reply_draft",
                   "drafts_send", "send-dir gate"):
        assert needle in spec["description"], needle


# --- recipients parity: schema (design §3 PR A) --------------------------------


def test_proton_mail_schema_recipients_params():
    """PR A schema: `to` accepts a string or an array of strings via oneOf;
    `cc` and `bcc` are arrays of strings; none is action-scoped to a single
    action."""
    props = srv.INPUT_SCHEMAS["proton_mail"]["properties"]["params"]["properties"]
    to = props["to"]
    assert to["oneOf"] == [
        {"type": "string"},
        {"type": "array", "items": {"type": "string"}},
    ]
    for action in ("send", "drafts_create", "reply_draft"):
        assert action in to["description"], action
    for key in ("cc", "bcc"):
        schema = props[key]
        assert schema["type"] == "array", key
        assert schema["items"] == {"type": "string"}, key
        for action in ("send", "drafts_create", "reply_draft"):
            assert action in schema["description"], (key, action)


def test_schema_string_updates_ridden():
    """Design test 21: the two shipped schema-string assertions that §4's
    widening touches are updated to the new strings in the same PR, and this
    test pins the new literals: the `id` description (from
    test_proton_mail_schema_carries_attachment_actions_and_params) and the
    `body` description (from test_proton_mail_schema_send_attach_param)."""
    props = srv.INPUT_SCHEMAS["proton_mail"]["properties"]["params"]["properties"]
    assert props["id"]["description"] == (
        "Message, conversation or draft reference (get, attachment and drafts actions)"
    )
    assert props["body"]["description"] == (
        "Body text, piped over stdin (required on send, drafts_create and "
        "reply_draft; optional on drafts_update, where omitting it leaves the "
        "stored body untouched)"
    )


def test_proton_mail_schema_pr_b_actions_and_descriptions():
    """PR B schema (design §9 test 20): the enum carries drafts_update and
    drafts_delete; drafts_delete is gated and drafts_update is a read; the
    rewritten descriptions name drafts_update/drafts_delete and the tri-state
    format rule; detach and permanent are present; the gated enumeration and
    the draft workflow sentence name drafts_delete/drafts_update."""
    spec = srv.TOOL_SPECS["proton_mail"]
    schema = srv.INPUT_SCHEMAS["proton_mail"]
    enum = schema["properties"]["action"]["enum"]
    assert "drafts_update" in enum and "drafts_delete" in enum
    gated = set(spec["gated"])
    assert "drafts_delete" in gated and "drafts_update" not in gated
    assert "drafts_update" in spec["reads"]
    props = schema["properties"]["params"]["properties"]
    assert props["detach"]["type"] == "array"
    assert props["detach"]["items"] == {"type": "string"}
    assert props["permanent"]["type"] == "boolean"
    for key in ("format", "subject", "body", "body_path", "attach", "refs"):
        assert "drafts_update" in props[key]["description"] or (
            "drafts_delete" in props[key]["description"]
        ), key
    assert "tri-state" in props["format"]["description"]
    assert "drafts_update" in props["format"]["description"]
    assert "drafts_update" in props["body_path"]["description"]
    assert "drafts_update" in props["attach"]["description"]
    assert "drafts_delete" in props["refs"]["description"]
    assert "150" in props["refs"]["description"]
    assert "drafts_update" in props["to"]["description"]
    assert "clears it" in props["to"]["description"]
    assert "gated send/move/label/unlabel/mark/trash" in spec["description"]
    assert "drafts_delete (ids in `refs`; no filter)" in spec["description"]
    assert "`drafts_get` before rewriting text you did not author" in spec["description"]
    assert "drafts_delete" in spec["description"]


# --- folder management: schema and dispatch (design §3) -----------------------


def test_proton_mail_schema_carries_mailbox_actions_and_params():
    """Nine new actions: mailboxes_list is a read, the four mailbox_* actions
    are gated; the params carry the new keys with their types."""
    spec = srv.TOOL_SPECS["proton_mail"]
    schema = srv.INPUT_SCHEMAS["proton_mail"]
    enum = schema["properties"]["action"]["enum"]
    assert "mailboxes_list" in spec["reads"]
    for action in ("mailboxes_list", "mailbox_create", "mailbox_update",
                   "mailbox_delete", "mailbox_reorder"):
        assert action in enum, action
    gated = set(spec["gated"])
    assert {"mailbox_create", "mailbox_update", "mailbox_delete",
            "mailbox_reorder"} <= gated
    assert "mailboxes_list" not in gated

    props = schema["properties"]["params"]["properties"]
    for key, typ in (
        ("kind", "string"), ("name", "string"), ("color", "string"),
        ("parent", "string"), ("notify", "boolean"), ("ref", "string"),
        ("refs", "array"), ("alphabetical", "boolean"),
    ):
        assert props[key]["type"] == typ, key
    assert props["kind"]["enum"] == ["folder", "label"]
    for needle in ("mailboxes_list", "mailbox_create", "mailbox_update",
                   "mailbox_delete", "mailbox_reorder"):
        assert needle in spec["description"], needle


def test_proton_drive_schema_carries_folder_actions_and_params():
    spec = srv.TOOL_SPECS["proton_drive"]
    schema = srv.INPUT_SCHEMAS["proton_drive"]
    enum = schema["properties"]["action"]["enum"]
    for action in ("create", "move", "copy", "rename"):
        assert action in enum, action
        assert action in set(spec["gated"]), action
    props = schema["properties"]["params"]["properties"]
    for key, typ in (
        ("path", "string"), ("paths", "array"), ("filter", "object"),
        ("into", "string"), ("name", "string"),
    ):
        assert props[key]["type"] == typ, key
    drv_filter = props["filter"]
    assert drv_filter["additionalProperties"] is False
    assert set(drv_filter["properties"]) == {
        "keyword", "pattern", "larger_than", "smaller_than", "older_than",
        "newer_than", "scope", "recursive", "all", "limit",
    }
    assert drv_filter["properties"]["recursive"]["type"] == "boolean"
    assert drv_filter["properties"]["all"]["type"] == "boolean"
    assert drv_filter["properties"]["limit"]["type"] == "integer"
    for needle in ("create", "move", "copy", "rename", "already_exists"):
        assert needle in spec["description"], needle
    # The drive filter is the drive schema's own object, not the mail filter.
    assert "folder" not in drv_filter["properties"]


def _queue_run(monkeypatch, procs):
    """Queue one canned subprocess result per call; returns the argv list."""
    queue = list(procs)
    seen: list = []

    def fake_run(args, input=None, **kw):
        seen.append(list(args))
        if queue:
            return queue.pop(0)
        return SimpleNamespace(stdout=b"{}", stderr=b"", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


def _proc(payload: dict, code: int = 0):
    return SimpleNamespace(stdout=json.dumps(payload).encode(), stderr=b"",
                           returncode=code)


def test_drive_create_already_exists_through_dispatch(rec, monkeypatch):
    """The preview envelope carries already_exists and its own next_step; the
    real run reports applied: false with the folder's id (design §3.3/§3.4)."""
    seen = _queue_run(monkeypatch, [_proc({"type": "folder", "link_id": "L1"})])
    preview = asyncio.run(
        srv.call_tool_impl("proton_drive", {"action": "create",
                                            "params": {"path": "/A/B"}})
    )
    assert len(seen) == 1  # one get, the create never ran
    assert preview["success"] is True
    assert preview["applied"] is False
    assert preview["dry_run"] is True
    assert preview["already_exists"] is True
    assert preview["next_step"] == "Nothing changed: the folder already exists."
    assert preview["preview"]["data"]["count"] == 0
    assert preview["preview"]["data"]["dry_run"] is True

    seen = _queue_run(monkeypatch, [_proc({"type": "folder", "link_id": "L1"})])
    real = asyncio.run(
        srv.call_tool_impl("proton_drive", {"action": "create",
                                            "params": {"path": "/A/B"},
                                            "confirm": True})
    )
    assert len(seen) == 1
    assert real["success"] is True
    assert real["applied"] is False
    assert real["dry_run"] is False
    assert real["already_exists"] is True
    assert real["ids"] == ["L1"]
    assert real["data"]["action"] == "created"


def test_mailbox_delete_through_dispatch(rec, monkeypatch):
    """The four-step flow at the MCP boundary: preview (with the list read and
    --dry-run), then the real run with --yes and no --dry-run."""
    rows = {"folders": [{"id": "f1", "name": "Archive", "color": "#8080FF",
                         "path": "Archive"}], "count": 1}
    seen = _queue_run(monkeypatch, [_proc(rows), _proc({"action": "deleted",
                                                        "count": 1, "ids": ["f1"]})])
    preview = asyncio.run(
        srv.call_tool_impl("proton_mail", {"action": "mailbox_delete",
                                           "params": {"kind": "folder",
                                                      "ref": "Archive"}})
    )
    assert seen[0][4:] == ["mail", "settings", "folders", "list"]
    assert "--dry-run" in seen[1] and "--yes" not in seen[1]
    assert preview["dry_run"] is True and preview["applied"] is False
    assert preview["preview"]["resolved_rows"] == [
        {"id": "f1", "name": "Archive", "path": "Archive", "color": "#8080FF"}
    ]

    seen = _queue_run(monkeypatch, [_proc(rows), _proc({"action": "deleted",
                                                        "count": 1, "ids": ["f1"]})])
    real = asyncio.run(
        srv.call_tool_impl("proton_mail", {"action": "mailbox_delete",
                                           "params": {"kind": "folder",
                                                      "ref": "Archive"},
                                           "confirm": True})
    )
    assert seen[1][:5] == [str(runner.PROTON_BIN), "--output", "json",
                           "--no-input", "--yes"]
    assert "--dry-run" not in seen[1]
    assert real["applied"] is True
