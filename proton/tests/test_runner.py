"""Tests for the proton-cli subprocess runner (mocked subprocess only)."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from proton_mcp import runner

BIN = str(runner.PROTON_BIN)


class FakeCompleted(SimpleNamespace):
    pass


def make_proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> FakeCompleted:
    return FakeCompleted(stdout=stdout.encode(), stderr=stderr.encode(), returncode=returncode)


@pytest.fixture
def recorder(monkeypatch, tmp_path):
    """Replace subprocess.run with a recorder returning a canned proc."""
    calls: dict = {}

    def fake_run(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        calls["args"] = args
        calls["input"] = input
        calls["timeout"] = timeout
        calls["kwargs"] = kw
        return calls.get("proc", make_proc())

    monkeypatch.setattr(subprocess, "run", fake_run)
    # runner.run() checks PROTON_BIN.exists() before touching subprocess;
    # point it at a fake binary so tests pass where ~/.hermes/bin/proton
    # doesn't exist (e.g. CI runners).
    fake_bin = tmp_path / "proton"
    fake_bin.touch()
    monkeypatch.setattr(runner, "PROTON_BIN", fake_bin)
    globals()["BIN"] = str(fake_bin)
    return calls


# --- exit code mapping -------------------------------------------------------

CODE_MEANINGS = {
    0: "ok",
    1: "bad-argument",
    2: "auth-failed",
    3: "not-found",
    4: "ambiguous",
    5: "network-or-server-error",
    6: "policy-denied",
    7: "bug",
    130: "cancelled",
}


@pytest.mark.parametrize("code,meaning", sorted(CODE_MEANINGS.items()))
def test_exit_code_map(recorder, code, meaning):
    recorder["proc"] = make_proc(returncode=code, stderr="boom")
    r = runner.run(["mail", "messages", "list"])
    assert r["exit_code"] == code
    assert r["meaning"] == meaning
    assert r["success"] is (code == 0)
    assert r["auth_required"] is (code == 2)
    assert r["policy_denied"] is (code == 6)


def test_success_with_json_data(recorder):
    recorder["proc"] = make_proc(stdout='{"messages": []}')
    r = runner.run(["mail", "messages", "list"])
    assert r["success"] is True
    assert r["data"] == {"messages": []}


def test_json_parse_failure_falls_back_to_raw_text(recorder):
    recorder["proc"] = make_proc(stdout="not json at all", returncode=0)
    r = runner.run(["version"])
    assert r["success"] is True
    assert r["data"] is None
    assert r["raw"] == "not json at all"


# --- argument construction ---------------------------------------------------

def test_prepends_output_json_and_no_input(recorder):
    """The persistent global flags lead every argv (root-persistent flags +
    TraverseChildren parse pre-subcommand placement; prepending keeps the
    CLI's leading-dash-id protection intact — see the module docstring)."""
    recorder["proc"] = make_proc()
    runner.run(["mail", "messages", "list"])
    args = recorder["args"]
    assert args[:4] == [BIN, "--output", "json", "--no-input"]
    assert args[4:] == ["mail", "messages", "list"]


def test_no_dry_run_by_default(recorder):
    recorder["proc"] = make_proc()
    runner.run(["mail", "messages", "trash"])
    assert "--dry-run" not in recorder["args"]


def test_dry_run_flag_immediately_after_global_flags(recorder):
    """Gated calls carry --dry-run in the prepended region, immediately after
    the global flags and before the verb tokens."""
    recorder["proc"] = make_proc()
    runner.run(["mail", "messages", "trash"], dry_run=True)
    args = recorder["args"]
    assert args[:4] == [BIN, "--output", "json", "--no-input"]
    assert args[4] == "--dry-run"
    assert args[5:] == ["mail", "messages", "trash"]


# --- stdin -------------------------------------------------------------------

def test_stdin_text_piped_not_argv(recorder):
    recorder["proc"] = make_proc()
    body = "line1\nline2 with 'quotes' & $ters"
    runner.run(["mail", "messages", "send"], stdin_text=body)
    assert recorder["input"] == body
    assert body not in " ".join(recorder["args"])


def test_no_stdin_passes_none(recorder):
    recorder["proc"] = make_proc()
    runner.run(["mail", "messages", "list"])
    assert recorder["input"] is None


# --- failures ----------------------------------------------------------------

def test_timeout_returns_friendly_error(recorder, monkeypatch):
    def fake_run(*a, **kw):
        raise subprocess.TimeoutExpired(cmd=a[0], timeout=kw.get("timeout", 60))

    monkeypatch.setattr(subprocess, "run", fake_run)
    r = runner.run(["mail", "messages", "list"], timeout=5)
    assert r["success"] is False
    assert r["exit_code"] is None
    assert "timed out" in r["error"].lower()


def test_missing_binary_error(monkeypatch, recorder):
    # simulate FileNotFoundError from subprocess
    def fake_run(*a, **kw):
        raise FileNotFoundError("No such file")

    monkeypatch.setattr(subprocess, "run", fake_run)
    r = runner.run(["version"])
    assert r["success"] is False
    assert BIN in r["error"]


# --- extra global flags (design §3.4) ----------------------------------------

def test_extra_flags_join_the_prepended_region(recorder):
    """A root-persistent flag an action needs (--yes) rides the leading region
    after --dry-run, before the verb argv; the dry-run prefix stays intact."""
    recorder["proc"] = make_proc()
    runner.run(["mail", "settings", "folders", "delete", "--", "f1"],
               dry_run=True, extra_flags=["--yes"])
    args = recorder["args"]
    assert args[:4] == [BIN, "--output", "json", "--no-input"]
    assert args[4:7] == ["--dry-run", "--yes", "mail"]
    assert args[7:] == ["settings", "folders", "delete", "--", "f1"]


def test_extra_flags_without_dry_run(recorder):
    recorder["proc"] = make_proc()
    runner.run(["mail", "settings", "folders", "delete", "--", "f1"],
               extra_flags=["--yes"])
    args = recorder["args"]
    assert args[:5] == [BIN, "--output", "json", "--no-input", "--yes"]
    assert args[5:] == ["mail", "settings", "folders", "delete", "--", "f1"]
    assert "--dry-run" not in args


def test_absent_extra_flags_leave_argv_unchanged(recorder):
    recorder["proc"] = make_proc()
    runner.run(["mail", "messages", "list"])
    assert recorder["args"] == [BIN, "--output", "json", "--no-input",
                               "mail", "messages", "list"]

    runner.run(["mail", "messages", "trash"], dry_run=True)
    assert recorder["args"] == [BIN, "--output", "json", "--no-input",
                               "--dry-run", "mail", "messages", "trash"]


def test_empty_extra_flags_leave_argv_unchanged(recorder):
    recorder["proc"] = make_proc()
    runner.run(["mail", "messages", "list"], extra_flags=[])
    assert recorder["args"] == [BIN, "--output", "json", "--no-input",
                               "mail", "messages", "list"]
