"""Task list tests for the outlook MCP server. Graph mocked."""
import asyncio

from outlook_mcp import task_lists


def test_create_task_list_posts_display_name(monkeypatch):
    calls = {}

    def fake(method, path, **kw):
        calls["m"], calls["p"], calls["j"] = method, path, kw.get("json_body")
        return {"id": "L9", "displayName": "Christmas, Poland 2026"}

    monkeypatch.setattr("outlook_mcp.task_lists.request", fake)
    out = task_lists.create_task_list("Christmas, Poland 2026")
    assert (calls["m"], calls["p"]) == ("POST", "/me/todo/lists")
    assert calls["j"] == {"displayName": "Christmas, Poland 2026"}
    assert out["id"] == "L9"


def test_tasks_list_create_registered():
    import server
    tools = asyncio.run(server.mcp.list_tools())
    assert "tasks_list_create" in {t.name for t in tools}
