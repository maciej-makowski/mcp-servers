# outlook-mcp

A local, self-written **FastMCP server** that exposes **Microsoft Outlook / M365**
(Mail, Calendar, To-Do tasks, OneDrive) to an MCP client (Hermes). Mail, calendar
and To-Do run over the Microsoft Graph v1.0 API with a stored delegated OAuth
token; OneDrive upload is a simple PUT to the Graph content endpoint.

Part of the `maciej-makowski/mcp-servers` monorepo. Design doc:
`outlook-todo-checklist-design-final.md` in the hermes-designs repo; the checklist
tool set follows the same module layout as the existing task tools.

## What it does

- Speaks MCP over stdio by default, or streamable HTTP at `/mcp` on port **8012**
  (host loopback; bearered and fail closed when `MCP_BEARER` is unset). Default
  port constant `DEFAULT_HTTP_PORT = 8012` in `server.py`.
- Talks to Graph through `outlook_mcp/graph.py`: token at
  `~/.config/office365/tokens.json` (0600), transparent refresh via the stored
  refresh token with an flock + atomic write, and one `request()` helper used by
  every module.
- Writes a JSONL audit record per tool call under `$MCP_LOGS_DIR/outlook/`
  (`outlook_mcp/audit.py`), with secret-shaped arguments redacted.
- Owns a background idle-refresh loop (`outlook_mcp/idle_refresh.py`) started
  from the server lifespan.

## MCP tool surface

| Area | Tools |
|---|---|
| Mail | `mail_list`, `mail_search`, `mail_read`, `mail_send` |
| Calendar | `calendar_list`, `calendar_list_events`, `calendar_create_event`, `calendar_delete_event` |
| To-Do tasks | `tasks_list_lists`, `tasks_list_create`, `tasks_list`, `tasks_create`, `tasks_update`, `tasks_delete` |
| To-Do checklist (subtasks) | `tasks_checklist_list`, `tasks_checklist_add`, `tasks_checklist_update`, `tasks_checklist_delete` |
| OneDrive | `onedrive_upload` |

Every tool docstring marks Read-only / WRITE / DESTRUCTIVE, and every tool call
goes through `@audit.log_call`.

### To-Do checklist tools

Microsoft To-Do subtasks are Graph `checklistItem` objects under
`/me/todo/lists/{listId}/tasks/{taskId}/checklistItems` (delegated permission
`Tasks.ReadWrite`, already held by the stored token).

- `tasks_checklist_list(list_id, task_id)` - list a task's checklist items.
- `tasks_checklist_add(list_id, task_id, items, skip_existing=False)` - POST each
  item name in order; returns `{created, skipped, failed}` and continues past a
  single item failure.
- `tasks_checklist_update(list_id, task_id, item_id, display_name="", is_checked=None)`
  - PATCH only the provided fields; `is_checked` also sets `checkedDateTime`;
  reads the response back and raises on a field mismatch.
- `tasks_checklist_delete(list_id, task_id, item_id)` - DELETE (expects 204).
- `tasks_create(..., checklist=[...])` - optional: creates the task then adds the
  checklist items; returns `{"task": ..., "checklist": ...}`. Without `checklist`
  the return shape is unchanged (bare task JSON).

## Underlying API

Microsoft Graph v1.0 (`https://graph.microsoft.com/v1.0`) - `/me/messages`,
`/me/calendars`, `/me/todo/lists`, `/me/todo/lists/{id}/tasks(/checklistItems)`,
`/me/drive/root:/...:/content`. Delegated permissions used: `Tasks.ReadWrite`
(To-Do), mail/calendar/OneDrive scopes as minted by the device-code auth.

## Deploy

Container `mcp-outlook` from `ghcr.io/maciej-makowski/mcp-outlook:latest`, port
8012, token mounted from the host (`/home/mcp/outlook-token` →
`/root/.config/office365/`). Day-to-day updates go through the staged
`deploy/update.sh` (recreates the container only when the image digest moved).
See `deploy/README.md` for the runbook.

## Development

From `outlook/`:

```sh
uv run pytest
```
