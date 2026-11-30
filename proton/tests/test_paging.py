"""Paging on the read actions: ``page`` and ``limit`` on ``list`` and ``search``.

Pins the argv the wrapper builds, the refusal messages, and the allowlist that
keeps every other action from accepting the pair and dropping it.
"""

from __future__ import annotations

import subprocess

import pytest

from proton_mcp import runner, tools


@pytest.fixture
def rec(monkeypatch, tmp_path):
    """Recorder over subprocess.run; no real binary, no network."""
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


def verb_argv(argv: list[str]) -> list[str]:
    """Strip the runner's prepended globals (and --dry-run for gated calls)."""
    assert argv[:4] == [str(runner.PROTON_BIN), "--output", "json", "--no-input"]
    out = list(argv)[4:]
    if out and out[0] == "--dry-run":
        out = out[1:]
    return out


FILTER = {"filter": {"folder": "all", "after": "2026-01-01"}}


def test_absent_parameters_are_byte_identical(rec):
    """No page, no limit: the argv is exactly today's."""
    tools.MAIL_TOOL.dispatch("list", dict(FILTER))
    assert verb_argv(rec["argv"]) == [
        "mail", "messages", "list", "--folder", "all", "--after", "2026-01-01",
    ]


def test_limit_then_page_order(rec):
    """--limit comes before --page, the convention the new code follows."""
    tools.MAIL_TOOL.dispatch("list", {**FILTER, "limit": 200, "page": 3})
    assert verb_argv(rec["argv"]) == [
        "mail", "messages", "list", "--folder", "all", "--after", "2026-01-01",
        "--limit", "200", "--page", "3",
    ]


def test_page_without_limit(rec):
    """A page above zero with no page size is a normal request."""
    tools.MAIL_TOOL.dispatch("list", {**FILTER, "page": 2})
    assert verb_argv(rec["argv"])[-2:] == ["--page", "2"]


def test_search_pages(rec):
    """search emits the same two flags after its keyword."""
    tools.MAIL_TOOL.dispatch("search", {"query": "invoice", "limit": 50, "page": 1})
    assert verb_argv(rec["argv"]) == [
        "mail", "messages", "list", "--keyword", "invoice", "--limit", "50", "--page", "1",
    ]


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": -1},
        {"limit": 201},
        {"limit": "200"},
        {"limit": True},
        {"page": -1},
        {"page": "1"},
        {"page": False},
    ],
)
def test_invalid_values_are_refused_before_the_cli(rec, params):
    res = tools.MAIL_TOOL.dispatch("list", {**FILTER, **params})
    assert res["success"] is False
    assert res.get("validation") is True
    assert rec["argv"] == [], "the CLI must not run"


def test_limit_zero_names_the_reason(rec):
    res = tools.MAIL_TOOL.dispatch("list", {"limit": 0})
    assert "whole" in res["error"] and "47,895" in res["error"]


def test_limit_cap_message(rec):
    res = tools.MAIL_TOOL.dispatch("list", {"limit": 201})
    assert "200" in res["error"]


@pytest.mark.parametrize("action", ["list", "search"])
def test_filter_rail_keys_are_refused(rec, action):
    params = {"filter": {"limit": 150}}
    if action == "search":
        params["query"] = "x"
    res = tools.MAIL_TOOL.dispatch(action, params)
    assert res.get("validation") is True
    assert "top-level 'limit'" in res["error"]

    params = {"filter": {"all": True}}
    if action == "search":
        params["query"] = "x"
    res = tools.MAIL_TOOL.dispatch(action, params)
    assert res.get("validation") is True
    assert "--all" in res["error"]
    assert rec["argv"] == []


@pytest.mark.parametrize(
    "action,params",
    [
        ("move", {"refs": ["m1"], "into": "Archive", "page": 1}),
        ("trash", {"refs": ["m1"], "limit": 10}),
        ("mailboxes_list", {"limit": 10}),
        ("drafts_get", {"id": "d1", "page": 1}),
        ("status", {"page": 1}),
    ],
)
def test_allowlist_refuses_every_other_action(rec, action, params):
    res = tools.MAIL_TOOL.dispatch(action, params)
    # A gated refusal rides the dry-run envelope; the refusal itself is tagged
    # validation in both shapes.
    detail = res.get("preview", res)
    assert res["success"] is False
    assert detail.get("validation") is True
    assert "list, search and drafts_list" in detail["error"]
    assert rec["argv"] == []


def test_drafts_list_keeps_its_contract(rec):
    """drafts_list is in the allowlist and still forwards limit 0."""
    tools.MAIL_TOOL.dispatch("drafts_list", {"limit": 0, "page": 2})
    assert verb_argv(rec["argv"]) == [
        "mail", "drafts", "list", "--limit", "0", "--page", "2",
    ]


def test_bulk_rail_unchanged(rec):
    """filter.limit is still the blast-radius cap on a gated action."""
    tools.MAIL_TOOL.dispatch("trash", {"filter": {"folder": "all"}})
    argv = verb_argv(rec["argv"])
    assert argv[:3] == ["mail", "messages", "trash"]
    assert argv[-2:] == ["--limit", "150"]


def test_filter_limit_untouched_on_gated_actions(rec):
    """Only the reads refuse filter.limit; a gated cap still passes through."""
    tools.MAIL_TOOL.dispatch("trash", {"filter": {"folder": "all", "limit": 20}})
    assert verb_argv(rec["argv"])[-2:] == ["--limit", "20"]
