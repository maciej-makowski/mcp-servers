"""Checklist (subtask) tests for the outlook MCP server. Graph mocked."""
import asyncio
import json

import pytest

from outlook_mcp import checklist, graph


def _fake_graph(monkeypatch, handler):
    calls = []

    def fake(method, path, **kw):
        calls.append({"method": method, "path": path,
                      "json": kw.get("json_body"), "ok": kw.get("ok")})
        return handler(method, path, kw)

    monkeypatch.setattr("outlook_mcp.checklist.request", fake)
    return calls


def test_add_item_posts_shape(monkeypatch):
    calls = _fake_graph(monkeypatch, lambda m, p, kw: {"id": "i1"})
    checklist.add_item("L", "T", "one")
    assert calls[0]["method"] == "POST"
    assert calls[0]["path"] == "/me/todo/lists/L/tasks/T/checklistItems"
    assert calls[0]["json"] == {"displayName": "one", "isChecked": False}


def test_add_items_order_skip_and_failure(monkeypatch):
    def handler(m, p, kw):
        if m == "GET":
            return {"value": [{"displayName": "one"}]}
        name = kw["json_body"]["displayName"]
        if name == "bad":
            raise graph.GraphError(400, "nope")
        return {"id": name, "displayName": name}

    _fake_graph(monkeypatch, handler)
    res = checklist.add_items("L", "T", ["one", "two", "bad", "three"],
                              skip_existing=True)
    assert [c["displayName"] for c in res["created"]] == ["two", "three"]
    assert res["skipped"] == ["one"]
    assert res["failed"][0]["item"] == "bad"


def test_update_item_patches_only_provided(monkeypatch):
    calls = _fake_graph(monkeypatch, lambda m, p, kw: {"id": "i1"})
    checklist.update_item("L", "T", "i1", display_name="new")
    assert calls[0]["json"] == {"displayName": "new"}
    checklist.update_item("L", "T", "i1", is_checked=True)
    assert calls[1]["json"]["isChecked"] is True
    assert calls[1]["json"]["checkedDateTime"].endswith("Z")
    checklist.update_item("L", "T", "i1", is_checked=False)
    assert calls[2]["json"]["isChecked"] is False
    assert calls[2]["json"]["checkedDateTime"] is None


def test_update_wrapper_read_back_guard(monkeypatch):
    import server
    calls = _fake_graph(monkeypatch, lambda m, p, kw: {"id": "i1",
                                                       "displayName": "old",
                                                       "isChecked": False})
    with pytest.raises(graph.GraphError):
        server.tasks_checklist_update("L", "T", "i1", display_name="new")
    with pytest.raises(graph.GraphError):
        server.tasks_checklist_update("L", "T", "i1", is_checked=True)
    calls.clear()
    _fake_graph(monkeypatch, lambda m, p, kw: {"id": "i1",
                                               "displayName": "new",
                                               "isChecked": True})
    out = json.loads(server.tasks_checklist_update(
        "L", "T", "i1", display_name="new", is_checked=True))
    assert out["displayName"] == "new"


def test_delete_item_uses_204(monkeypatch):
    calls = _fake_graph(monkeypatch, lambda m, p, kw: {})
    checklist.delete_item("L", "T", "i1")
    assert calls[0]["method"] == "DELETE"
    assert calls[0]["ok"] == (204,)


def test_tool_registration(monkeypatch):
    import server
    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}
    for n in ("tasks_checklist_list", "tasks_checklist_add",
              "tasks_checklist_update", "tasks_checklist_delete"):
        assert n in names
    tc = next(t for t in tools if t.name == "tasks_create")
    assert "checklist" in tc.inputSchema["properties"]


def test_tasks_create_with_checklist(monkeypatch):
    import server
    calls = _fake_graph(monkeypatch, lambda m, p, kw: {"id": "i1", "displayName": kw["json_body"]["displayName"]})
    monkeypatch.setattr("outlook_mcp.tasks.request",
                        lambda m, p, **kw: {"id": "T1", "title": "Parent"})
    out = json.loads(server.tasks_create("L", "Parent", checklist=["a", "b"]))
    assert out["task"]["id"] == "T1"
    assert [c["displayName"] for c in out["checklist"]["created"]] == ["a", "b"]
    plain = json.loads(server.tasks_create("L", "Parent"))
    assert plain == {"id": "T1", "title": "Parent"}
