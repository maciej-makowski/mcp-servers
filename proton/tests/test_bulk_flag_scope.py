"""Bulk actions must carry their own flag whichever scope selected the messages.

The regression these cover: a filter-scoped `label`, `unlabel` or `mark` dropped
its own flag, so the CLI refused the call ("Required flag(s) \"label\" not set")
while the refs-scoped form worked. Found live on 2026-11-30 by a dry-run
`label` with a filter.
"""

from __future__ import annotations

import subprocess

import pytest

from proton_mcp import runner, tools


@pytest.fixture
def rec(monkeypatch, tmp_path):
    fake_bin = tmp_path / "proton"
    fake_bin.write_text("#!/bin/sh\ntrue\n")
    monkeypatch.setattr(runner, "PROTON_BIN", fake_bin)
    calls = {"argv": []}

    def fake_run(args, input=None, capture_output=True, text=True, timeout=None, **kw):
        calls["argv"] = list(args)
        from types import SimpleNamespace

        return SimpleNamespace(stdout=b'{"ok": true}', stderr=b"", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def verb_argv(argv):
    assert argv[:4] == [str(runner.PROTON_BIN), "--output", "json", "--no-input"]
    out = list(argv)[4:]
    if out and out[0] == "--dry-run":
        out = out[1:]
    return out


FILTER = {"folder": "all", "keyword": "receipt"}


@pytest.mark.parametrize(
    "action,extra,expected_flag",
    [
        ("label", {"label": "gift-aid"}, ["--label", "gift-aid"]),
        ("unlabel", {"label": "gift-aid"}, ["--label", "gift-aid"]),
        ("move", {"into": "Archive"}, ["--into", "Archive"]),
    ],
)
def test_filter_scope_carries_the_action_flag(rec, action, extra, expected_flag):
    tools.MAIL_TOOL.dispatch(action, {"filter": FILTER, **extra})
    argv = verb_argv(rec["argv"])
    assert expected_flag == argv[-2:], argv


def test_mark_direction_is_positional_with_a_filter(rec):
    """mark's read/unread is a positional arg, so it sits right after the verb."""
    tools.MAIL_TOOL.dispatch("mark", {"filter": FILTER, "read": True})
    argv = verb_argv(rec["argv"])
    assert argv[:4] == ["mail", "messages", "mark", "read"]


def test_mark_direction_is_positional_with_refs(rec):
    tools.MAIL_TOOL.dispatch("mark", {"refs": ["m1"], "unread": True})
    argv = verb_argv(rec["argv"])
    assert argv[:4] == ["mail", "messages", "mark", "unread"]


def test_refs_scope_still_carries_the_flag(rec):
    tools.MAIL_TOOL.dispatch("label", {"refs": ["m1", "m2"], "label": "gift-aid"})
    argv = verb_argv(rec["argv"])
    assert argv[:3] == ["mail", "messages", "label"]
    assert argv[-2:] == ["--label", "gift-aid"]
    assert "m1" in argv and "m2" in argv


def test_flag_appears_once_on_the_filter_path(rec):
    tools.MAIL_TOOL.dispatch("label", {"filter": FILTER, "label": "gift-aid"})
    argv = verb_argv(rec["argv"])
    assert argv.count("--label") == 1
