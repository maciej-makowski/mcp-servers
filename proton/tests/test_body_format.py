"""Body format parameter (design: ADOPTED/proton-email-formats-design-final.md).

The tool grows ``format`` with ``text`` and ``html``. Absent keeps each
action's present behaviour: plain text for send and drafts_create, and the
original message's shape for reply_draft, which the CLI only overrides when
the flag is passed explicitly (``if c.Changed("html")`` in compose.go).

These tests pin the per-action argv matrix, the validation order and messages,
the preview echo, and the schema entry.
"""

from __future__ import annotations

import pytest

from proton_mcp import base, runner, server, tools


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
        return calls.get("proc", None) or _proc()

    monkeypatch.setattr("subprocess.run", fake_run)
    return calls


def _proc(stdout: str = '{"success": true}', returncode: int = 0):
    from types import SimpleNamespace

    return SimpleNamespace(stdout=stdout.encode(), stderr=b"", returncode=returncode)


def verb_argv(calls) -> list[str]:
    """The verb argv with the runner's prepended globals stripped."""
    argv = list(calls["argv"])
    assert argv[:4] == [str(runner.PROTON_BIN), "--output", "json", "--no-input"]
    argv = argv[4:]
    if argv and argv[0] == "--dry-run":
        argv = argv[1:]
    return argv


SEND = {"to": "x@y.z", "subject": "Hi", "body": "secret-body"}
DRAFT = {"to": "x@y.z", "subject": "Hi", "body": "secret-body"}
REPLY = {"id": "msg_1", "body": "secret-body"}


def _call(action, params, confirm=True):
    return tools.MAIL_TOOL.dispatch(action, dict(params), confirm=confirm)


# -- the per-action matrix (design section 6) ---------------------------------


@pytest.mark.parametrize(
    "action,params,expected",
    [
        # send: absent and text are the plain argv, html adds --html
        ("send", SEND,
         ["mail", "messages", "send", "--to", "x@y.z", "--subject", "Hi", "--body", "-"]),
        ("send", {**SEND, "format": "text"},
         ["mail", "messages", "send", "--to", "x@y.z", "--subject", "Hi", "--body", "-"]),
        ("send", {**SEND, "format": "html"},
         ["mail", "messages", "send", "--to", "x@y.z", "--subject", "Hi", "--body", "-",
          "--html"]),
        # drafts_create: same shape
        ("drafts_create", DRAFT,
         ["mail", "drafts", "create", "--to", "x@y.z", "--subject", "Hi", "--body", "-"]),
        ("drafts_create", {**DRAFT, "format": "text"},
         ["mail", "drafts", "create", "--to", "x@y.z", "--subject", "Hi", "--body", "-"]),
        ("drafts_create", {**DRAFT, "format": "html"},
         ["mail", "drafts", "create", "--to", "x@y.z", "--subject", "Hi", "--body", "-",
          "--html"]),
        # reply_draft: absent carries no flag, text forces with --html=false
        ("reply_draft", REPLY,
         ["mail", "messages", "reply", "--draft", "--body", "-", "--", "msg_1"]),
        ("reply_draft", {**REPLY, "format": "text"},
         ["mail", "messages", "reply", "--draft", "--body", "-", "--html=false", "--",
          "msg_1"]),
        ("reply_draft", {**REPLY, "format": "html"},
         ["mail", "messages", "reply", "--draft", "--body", "-", "--html", "--", "msg_1"]),
    ],
)
def test_format_argv_matrix(rec, action, params, expected):
    """The exact verb argv for every action and format combination, not a
    suffix: a stray flag anywhere in the argv fails the test."""
    rec["proc"] = _proc()
    r = _call(action, params)
    assert verb_argv(rec) == expected
    assert r["success"] is True


def test_reply_absent_has_neither_html_nor_html_false(rec):
    """Absent on a reply must not force either shape: the CLI matches the
    original when the flag is unset."""
    _call("reply_draft", REPLY)
    argv = verb_argv(rec)
    assert "--html" not in argv and "--html=false" not in argv


def test_send_format_sits_before_attachments(rec, tmp_path, monkeypatch):
    """The format flag rides with the other flags, before --attach entries."""
    from proton_mcp import tools as t

    staged = tmp_path / "report.pdf"
    staged.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(t, "ATTACH_SPOOL_ROOT", tmp_path)
    rec["proc"] = _proc()
    _call("send", {**SEND, "format": "html", "attach": [str(staged)]})
    argv = verb_argv(rec)
    assert argv.index("--html") < argv.index(f"--attach={staged}")


# -- validation ---------------------------------------------------------------


@pytest.mark.parametrize("value", ["markdown", "HTML", "", None, 1, ["html"], True])
def test_bad_format_is_refused_before_the_cli(rec, value):
    """confirm=true: the refusal carries the validation marker and applied
    false, exactly as the neighbouring pre-run refusals on this action do."""
    r = _call("send", {**SEND, "format": value})
    assert r["success"] is False
    assert r.get("validation") is True
    assert r["applied"] is False
    assert r["dry_run"] is False and r["action"] == "send"
    assert rec["argv"] == []


def test_gated_refusal_without_confirm_rides_the_preview_envelope(rec):
    """confirm=false: the same refusal arrives as the dry-run envelope, with
    the validation marker inside the preview and applied false at the top."""
    r = _call("send", {**SEND, "format": "markdown"}, confirm=False)
    assert r["success"] is False and r["applied"] is False
    assert r["dry_run"] is True and r["action"] == "send"
    assert r["preview"]["validation"] is True and "next_step" in r


def test_bad_format_message_carries_the_action_and_the_value(rec):
    r = _call("send", {**SEND, "format": "markdown"})
    assert "'format' must be 'text' or 'html'" in r["error"]
    assert r["error"].startswith("send: ") and "markdown" in r["error"]


def test_non_string_format_names_the_type(rec):
    r = _call("send", {**SEND, "format": 1})
    assert "got int" in r["error"]


def test_format_is_refused_on_an_action_outside_the_format_actions(rec):
    r = _call("list", {"format": "html"}, confirm=None)
    assert r["success"] is False
    assert "'format' does not apply to this action" in r["error"]
    assert rec["argv"] == []


def test_format_check_runs_before_the_empty_body_check(rec):
    """Parameter shape first: a bad format with an empty body reports format."""
    r = _call("send", {"to": "x@y.z", "subject": "Hi", "body": "", "format": "bogus"})
    assert "format" in r["error"]
    assert "body" not in r["error"]


# -- preview echo -------------------------------------------------------------


def test_send_preview_echoes_format(rec):
    r = _call("send", {**SEND, "format": "html"}, confirm=False)
    assert r["applied"] is False and r["dry_run"] is True
    assert r["format"] == "html"
    assert r["action"] == "send"


def test_send_preview_without_format_carries_no_field(rec):
    r = _call("send", SEND, confirm=False)
    assert "format" not in r


def test_drafts_create_has_no_preview_to_echo(rec):
    """drafts_create is an ungated read: its answer has no envelope."""
    r = _call("drafts_create", {**DRAFT, "format": "html"}, confirm=None)
    assert "format" not in r and "preview" not in r
    assert "--html" in verb_argv(rec)


# -- schema -------------------------------------------------------------------


def test_schema_advertises_format_once_with_the_enum():
    schema = server.build_input_schema("proton_mail")
    fmt = schema["properties"]["params"]["properties"]["format"]
    assert fmt["type"] == "string"
    assert fmt["enum"] == ["text", "html"]
    assert "default" not in fmt
    # The parameter cannot be scoped per action, so the description carries
    # the scope; it must name all four actions.
    for action in ("send", "drafts_create", "reply_draft", "drafts_update"):
        assert action in fmt["description"]


def test_no_other_tool_gains_the_parameter():
    for name in server.TOOL_SPECS:
        if name == "proton_mail":
            continue
        props = server.build_input_schema(name)["properties"]["params"]["properties"]
        assert "format" not in props


def test_other_tools_do_not_opt_in():
    """Only the mail tool declares FORMAT_ACTIONS, so the other tools neither
    advertise the parameter nor refuse it: their params stay additionalProperties
    and an unknown key is their business, not this hook's."""
    assert tools.MAIL_TOOL.FORMAT_ACTIONS == {
        "send", "drafts_create", "reply_draft", "drafts_update",
    }
    for other in (
        getattr(tools, n)
        for n in ("CALENDAR_TOOL", "DRIVE_TOOL", "PHOTOS_TOOL")
        if hasattr(tools, n)
    ):
        assert other.FORMAT_ACTIONS == frozenset()
        assert other._format_error("anything", {"format": "html"}) is None


# -- compatibility ------------------------------------------------------------


def test_absent_format_argv_is_unchanged(rec):
    """The regression guard for existing callers: byte-for-byte the same verb
    argv as before this parameter existed."""
    _call("send", SEND)
    assert verb_argv(rec) == [
        "mail", "messages", "send", "--to", "x@y.z", "--subject", "Hi", "--body", "-",
    ]


def test_base_format_hooks_are_noops_for_other_tools():
    class _T(base._BaseTool):
        pass

    t = _T()
    assert t._format_error("anything", {"format": "html"}) is None
    assert t._format_flags("anything", {"format": "html"}) == []
    assert t._format_echo("anything", {"format": "html"}) is None
