"""MCP stdio server exposing Proton Mail, Calendar, Drive and Photos as 4 tools.

Built on the `mcp` SDK's low-level `Server` (v2 API — FastMCP was renamed to
MCPServer and the v1 decorator API is gone; the low-level Server with
on_list_tools / on_call_tool handlers is the version-stable surface).

Schemas are built from the tool layer's own action tables, so reads and gated
(mutating) actions can never drift apart. Gated tools carry an explicit
`confirm` boolean (default false, mirroring the tool layer's gating):
confirm=false -> the CLI runs with --dry-run and returns a preview envelope;
confirm=true -> the action runs for real.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from typing import Any

import mcp_types as types
from mcp.server import lowlevel
from mcp.server.stdio import stdio_server

from . import tools

SERVER_NAME = "proton-mcp"

GATING_DOC = (
    "Read actions run directly. Gated (mutating) actions are double-keyed: "
    "call with confirm=false (default) first — the CLI runs with --dry-run and "
    "returns a preview envelope {applied:false, dry_run:true, preview, "
    "next_step}; show the preview to the user, and only re-call with "
    "confirm=true after explicit approval to run it for real."
)

# Action tables: gated lists are DERIVED from the tool layer's GATED_ACTIONS
# so they can never drift apart from the real gating; reads stay declarative.
TOOL_SPECS: dict[str, dict[str, Any]] = {
    "proton_mail": {
        "tool": tools.MAIL_TOOL,
        "description": (
            "Proton Mail via proton-cli: reads status/list/search/get, "
            "gated send/move/label/unlabel/mark/trash (bulk-capable via "
            "filter) and drafts_delete (ids in `refs`; no filter). "
            "Folder and label management: read mailboxes_list, gated "
            "mailbox_create/mailbox_update/mailbox_delete/mailbox_reorder "
            "(kind= folder|label; references resolve by id or name before the "
            "call). "
            "Note: status is a count per folder and the CLI's count verb maps "
            "only the filter's folder key — other filter keys apply to "
            "list/search, not status. "
            "Attachment list/download reads for single messages and whole "
            "threads: downloads land in the spool receive dir by default and "
            "are chmod 644 for agent read-back. "
            "send, drafts_create, reply_draft and drafts_update accept an "
            "optional `attach` list of spool send-dir paths (staged 0644), "
            "total attachment bytes capped at 200 MiB, paths outside "
            "/srv/mcp_files/send refused. "
            "Draft workflow: reads drafts_list/drafts_get, compose via "
            "drafts_create and reply_draft (saved as a draft), revise with "
            "drafts_update (read the draft with `drafts_get` before rewriting "
            "text you did not author; attach adds files and detach removes "
            "them by name or id), remove with the gated drafts_delete "
            "(defaults to Trash; permanent: true cannot be undone), and the "
            "gated drafts_send of a stored draft, with bodies inline or "
            "spool-staged under the send-dir gate. "
            + GATING_DOC
        ),
        "reads": (
            "status",
            "list",
            "search",
            "get",
            "mailboxes_list",
            "attachments_list",
            "attachments_download",
            "conversation_attachments_list",
            "conversation_attachments_download",
            "drafts_list",
            "drafts_get",
            "drafts_create",
            "reply_draft",
            "drafts_update",
        ),
        "gated": tuple(sorted(tools.MAIL_TOOL.GATED_ACTIONS)),
        "filter": True,
        "extra_params": {
            "query": {"type": "string", "description": "Search query (search action)"},
            "page": {
                "type": "integer",
                "description": (
                    "Which page of results, counting from zero (list and search). "
                    "Maps to --page; absent means the CLI's own default of 0"
                ),
            },
            "limit": {
                "type": "integer",
                "description": (
                    "Rows per page, 1 to 200 (list and search; this is the page size, "
                    "not the bulk rail). 0 is refused: the CLI reads it as the whole "
                    "collection. Absent means the CLI's own 25"
                ),
            },
            "id": {
                "type": "string",
                "description": "Message, conversation or draft reference (get, attachment and drafts actions)",
            },
            "attachment": {
                "type": "string",
                "description": (
                    "One attachment by id (preferred) or by its own name (both "
                    "downloads); absent means all of them. A name matching two "
                    "attachments case-insensitively is refused by the CLI (exit 4) "
                    "with the candidate ids to choose from"
                ),
            },
            "dest_dir": {
                "type": "string",
                "description": (
                    "Local directory to download into (both downloads); absent: the "
                    "shared spool receive dir /srv/mcp_files/receive"
                ),
            },
            "force": {
                "type": "boolean",
                "description": (
                    "Overwrite existing files (both downloads, CLI --force); absent: "
                    "the CLI renames collisions to 'name (2).ext'"
                ),
            },
            "include_inline": {
                "type": "boolean",
                "description": (
                    "Include inline attachments (disposition inline, e.g. signature "
                    "graphics); default off, matching the CLI. Never combined with "
                    "the 'attachment' parameter (one attachment is downloaded "
                    "exactly, inline filter not applicable)"
                ),
            },
            "to": {
                "oneOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
                "description": (
                    "Recipient: one address as a string, or a list of addresses "
                    "(send, drafts_create, reply_draft and drafts_update). On a "
                    "reply a supplied list replaces the derived To only when "
                    "non-empty; on drafts_update the supplied list replaces the "
                    "whole To list and an empty array clears it. At least one "
                    "recipient across to, cc and bcc is required on send and "
                    "drafts_create; at most 100 combined."
                ),
            },
            "cc": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Carbon-copy addresses as a list of strings (send, "
                    "drafts_create, reply_draft and drafts_update). On a reply "
                    "they are appended to the derived Cc, so a reply can gain a "
                    "Cc but not drop one; on drafts_update they replace the "
                    "whole Cc list and an empty array clears it. Absent or an "
                    "empty list adds nothing on send and drafts_create (they "
                    "emit no --cc flag)."
                ),
            },
            "bcc": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Blind-carbon-copy addresses as a list of strings (send, "
                    "drafts_create, reply_draft and drafts_update), same rules "
                    "as cc: appended to a reply's derived Bcc, replaced-and-"
                    "cleared on drafts_update, and absent or empty adds nothing "
                    "on send and drafts_create (they emit no --bcc flag)."
                ),
            },
            "subject": {
                "type": "string",
                "description": (
                    "Subject line (send, drafts_create and drafts_update). "
                    "Required and non-empty on send (the CLI refuses an empty "
                    "subject); on drafts_create present as a string (it may be "
                    "empty); on drafts_update optional, an empty string is "
                    "legal (the envelope then omits name)."
                ),
            },
            "body": {
                "type": "string",
                "description": (
                    "Body text, piped over stdin (required on send, "
                    "drafts_create and reply_draft; optional on drafts_update, "
                    "where omitting it leaves the stored body untouched)"
                ),
            },
            "format": {
                "type": "string",
                "enum": ["text", "html"],
                "description": (
                    "Body format: text sends the body as plain text; html sends "
                    "it as an HTML body (the caller renders it). Applies to "
                    "send, drafts_create, reply_draft and drafts_update. Absent "
                    "keeps the action's current shape: plain text for send and "
                    "drafts_create, the original message's shape for "
                    "reply_draft, and the stored body type on drafts_update. "
                    "On drafts_update the flag is tri-state: text emits "
                    "--html=false and html emits --html; format requires a "
                    "body in the same call."
                ),
            },
            "body_path": {
                "type": "string",
                "description": (
                    "Spool path under /srv/mcp_files/send whose contents become "
                    "the body (drafts_create, reply_draft and drafts_update): "
                    "the wrapper reads the file and pipes it over stdin, under "
                    "the same containment gate and 200 MiB cap as the attach "
                    "list. Exactly one of `body` and `body_path` must be "
                    "present on drafts_create and reply_draft; on drafts_update "
                    "both are optional (omitting both leaves the stored body "
                    "untouched)"
                ),
            },
            "everyone": {
                "type": "boolean",
                "description": (
                    "reply_draft: reply-all, CCing everyone who was on the parent "
                    "minus your own address; default off"
                ),
            },
            "sort": {
                "type": "string",
                "description": "drafts_list: order by time (default) or size",
            },
            "desc": {
                "type": "boolean",
                "description": "drafts_list: reverse the order",
            },
            "page": {
                "type": "integer",
                "description": "drafts_list: page number, from zero",
            },
            "limit": {
                "type": "integer",
                "description": "drafts_list: drafts per page; 0 lists all (default 25 when absent)",
            },
            "attach": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Spool paths to attach (send, drafts_create, reply_draft "
                    "and drafts_update). Every path must resolve under "
                    "/srv/mcp_files/send and exist as a regular file; the total "
                    "size across one call is capped at 209,715,200 bytes. The "
                    "attachment is named after the staged file's basename; the "
                    "MIME type follows the extension. Absent or an explicit "
                    "empty list adds no attachments, for a plain send, draft "
                    "create, reply or update; on drafts_update a non-empty "
                    "attach adds to the existing attachments and an empty list "
                    "counts as no field. Any present non-list value (a "
                    "stringified path, a boolean, a number) is a shape "
                    "refusal, never treated as no attachments."
                ),
            },
            "detach": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Attachment names or ids to remove on drafts_update, "
                    "passed verbatim to --detach and resolved against the "
                    "loaded draft before any mutation. Not paths and not "
                    "gate-checked; a name shared by two attachments is refused "
                    "by the CLI (exit 4) with the candidate ids, so detach by "
                    "id. Non-empty list; attach and detach in one call is the "
                    "rename recipe (name is the staged basename)."
                ),
            },
            "permanent": {
                "type": "boolean",
                "description": (
                    "drafts_delete: false (default) moves the drafts to Trash "
                    "through `mail messages trash`, restorable from the Proton "
                    "client; true permanently deletes them through `mail "
                    "drafts delete`, which cannot be undone. Any non-boolean "
                    "refuses."
                ),
            },
            "refs": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Explicit message ids for a bulk gated action (exclusive "
                    "with filter); for mailbox_delete/mailbox_reorder the "
                    "folder or label references, ids preferred (a name is "
                    "resolved by the wrapper before the call, at most 100); "
                    "for drafts_delete the draft ids only (strings, at least "
                    "one, at most 150)"
                ),
            },
            "into": {"type": "string", "description": "Destination folder (move)"},
            "label": {"type": "string", "description": "Label name (label/unlabel)"},
            "read": {"type": "boolean", "description": "mark: set read (mark only, true required)"},
            "unread": {"type": "boolean", "description": "mark: set unread (mark only, true required)"},
            "kind": {
                "type": "string",
                "enum": ["folder", "label"],
                "description": (
                    "Which tree the mailbox_* actions target: folder (a message "
                    "lives in one) or label (a message carries any number). "
                    "Required by all five mailbox actions."
                ),
            },
            "name": {
                "type": "string",
                "description": (
                    "New name for a folder or label (mailbox_create required, "
                    "mailbox_update optional): a bare name, non-empty"
                ),
            },
            "color": {
                "type": "string",
                "description": (
                    "Accent colour, by name or #RRGGBB (mailbox_create/"
                    "mailbox_update). Absent: the CLI's default #8080FF on "
                    "create, current colour kept on update"
                ),
            },
            "parent": {
                "type": "string",
                "description": (
                    "Folder to put a folder inside, by full id or name "
                    "(kind=folder only; a short id does not resolve). 'none' "
                    "on mailbox_update returns it to the top level"
                ),
            },
            "notify": {
                "type": "boolean",
                "description": (
                    "Mail-arrival notification switch (kind=folder only), "
                    "emitted as --notify=<value> whenever passed. Absent: the "
                    "CLI's default (true on create, unchanged on update)"
                ),
            },
            "ref": {
                "type": "string",
                "description": (
                    "One folder or label reference, id first (mailbox_update "
                    "required; a one-item alias for refs on mailbox_delete/"
                    "mailbox_reorder)"
                ),
            },
            "alphabetical": {
                "type": "boolean",
                "description": (
                    "mailbox_reorder: sort every list by name instead of "
                    "naming items (exclusive with refs/ref)"
                ),
            },
        },
    },
    "proton_calendar": {
        "tool": tools.CALENDAR_TOOL,
        "description": (
            "Proton Calendar via proton-cli: reads calendars/events_list/"
            "events_get, gated events_create/events_delete. " + GATING_DOC
        ),
        "reads": ("calendars", "events_list", "events_get"),
        "gated": tuple(sorted(tools.CALENDAR_TOOL.GATED_ACTIONS)),
        "filter": False,
        "extra_params": {
            "id": {"type": "string", "description": "Event reference (events_get/events_delete)"},
            "title": {"type": "string", "description": "Event title (events_create)"},
            "start": {"type": "string", "description": "Start, e.g. 2026-04-16T14:00 (events_create)"},
            "end": {"type": "string", "description": "End, e.g. 2026-04-16T15:00 (events_create)"},
            "description": {"type": "string", "description": "Event description (events_create)"},
            "calendar": {"type": "string", "description": "Calendar by name or ID (events_list)"},
            "after": {"type": "string", "description": "First day to include, YYYY-MM-DD (events_list)"},
            "before": {"type": "string", "description": "Last day to include, YYYY-MM-DD (events_list)"},
            "keyword": {"type": "string", "description": "Text match in title/location/description (events_list)"},
            "limit": {"type": "integer", "description": "Per-page count; 0 for all (events_list/calendars)"},
            "page": {"type": "integer", "description": "Page number, from zero (events_list/calendars)"},
        },
    },
    "proton_drive": {
        "tool": tools.DRIVE_TOOL,
        "description": (
            "Proton Drive via proton-cli: reads list/get/download, gated "
            "upload/trash, plus folder management: gated create/move/copy/"
            "rename (create is idempotent: an existing folder short-circuits "
            "with already_exists; move/copy take paths or a filter selection). "
            + GATING_DOC
        ),
        "reads": ("list", "get", "download"),
        "gated": tuple(sorted(tools.DRIVE_TOOL.GATED_ACTIONS)),
        "filter": False,
        "extra_params": {
            "id": {"type": "string", "description": "Item id or drive item path (get; the CLI resolves the argument as a path)"},
            "dir": {"type": "string", "description": "Drive directory (list) or destination dir (upload)"},
            "path": {
                "type": "string",
                "description": (
                    "Drive item path: the item (download, get), the folder to "
                    "make (create) or the item to rename (rename); a local "
                    "file for upload. Absolute, leading '/'"
                ),
            },
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Drive paths to move or copy (absolute, at most 50). "
                    "Optional when filter is given; at least one of the two "
                    "is required"
                ),
            },
            "filter": {
                "type": "object",
                "additionalProperties": False,
                "description": (
                    "Selection by narrowing flags for move/copy instead of "
                    "naming paths: keyword, pattern, larger_than, smaller_than, "
                    "older_than, newer_than, scope (a folder path), recursive "
                    "(boolean modifier), all (boolean) and limit. A call with "
                    "no paths must name a selection (recursive and limit only "
                    "modify one); limit must be positive and defaults to 150; "
                    "all: true runs only on the confirm call"
                ),
                "properties": {
                    "keyword": {"type": "string"},
                    "pattern": {"type": "string"},
                    "larger_than": {"type": "string"},
                    "smaller_than": {"type": "string"},
                    "older_than": {"type": "string"},
                    "newer_than": {"type": "string"},
                    "scope": {"type": "string"},
                    "recursive": {"type": "boolean"},
                    "all": {"type": "boolean"},
                    "limit": {"type": "integer"},
                },
            },
            "into": {
                "type": "string",
                "description": (
                    "Destination folder for move/copy, absolute; it must "
                    "already exist"
                ),
            },
            "name": {
                "type": "string",
                "description": (
                    "New bare name for rename (no '/'); renaming is "
                    "`drive items update --name`"
                ),
            },
            "limit": {
                "type": "integer",
                "description": (
                    "list: items per page; 0 lists the whole folder "
                    "(default 50 per page when absent)"
                ),
            },
            "page": {
                "type": "integer",
                "description": "list: page number, from zero",
            },
            "if_exists": {
                "type": "string",
                "enum": ["replace", "rename", "skip"],
                "description": "Collision policy on upload (CLI --if-exists); default: the CLI errors when the destination file already exists",
            },
            "dest_dir": {"type": "string", "description": "Local directory to download into"},
            "recursive": {"type": "boolean", "description": "Download directories recursively"},
            "force": {"type": "boolean", "description": "Overwrite existing local files"},
            "refs": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Item ids to trash",
            },
        },
    },
    "proton_photos": {
        "tool": tools.PHOTOS_TOOL,
        "description": (
            "Proton Photos via proton-cli: reads list/albums/download, gated "
            "trash/delete/favorite/unfavorite. NOTE: photos have NO filename — "
            "address them by link_id (from list results) or by capture_time via a "
            "list query; there is no per-photo metadata verb. download is a read "
            "but writes locally — only into a caller-named dest_dir. delete is "
            "PERMANENT (photos are not recoverable from trash). " + GATING_DOC
        ),
        "reads": ("list", "albums", "download"),
        "gated": tuple(sorted(tools.PHOTOS_TOOL.GATED_ACTIONS)),
        "filter": False,
        "extra_params": {
            "album": {"type": "string", "description": "Album name or ID (list)"},
            "tag": {
                "type": "string",
                "description": (
                    "Tag filter (list): favorites, screenshots, videos, "
                    "live-photos, motion-photos, selfies, portraits, bursts, "
                    "panoramas, raw"
                ),
            },
            "limit": {"type": "integer", "description": "Per-page count; 0 for all (list/albums)"},
            "page": {"type": "integer", "description": "Page number, from zero (list/albums)"},
            "sort": {
                "type": "string",
                "description": "Order by: captured (list, default) or name/photos (albums)",
            },
            "desc": {"type": "boolean", "description": "Reverse the order (list/albums)"},
            "ref": {
                "type": "string",
                "description": (
                    "Photo link_id (download; canonical). 'id' is accepted as an "
                    "alias for 'ref' on download and single-photo gated actions"
                ),
            },
            "dest_dir": {
                "type": "string",
                "description": "Local directory to download into (required for download)",
            },
            "force": {"type": "boolean", "description": "Overwrite existing local files (download)"},
            "refs": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Photo link_ids for a bulk gated action (exclusive with ref)",
            },
        },
    },
}

# Filter object schema: mirrors the mail filter keys exactly (13 value flags
# + booleans + the bulk rails' limit/all).
_FILTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "description": (
        "Filter scope for list/search/bulk gated actions. Booleans are bare "
        "switches (truthy only). Bulk gated actions are always limited: "
        "default --limit 150 unless an integer limit or all=true (all also "
        "needs confirm=true)."
    ),
    "properties": {
        "folder": {"type": "string"},
        "from": {"type": "string"},
        "to": {"type": "string"},
        "subject": {"type": "string"},
        "keyword": {"type": "string"},
        "after": {"type": "string"},
        "before": {"type": "string"},
        "older_than": {"type": "string"},
        "newer_than": {"type": "string"},
        "has_attachments": {"type": "boolean"},
        "read": {"type": "boolean"},
        "unread": {"type": "boolean"},
        "starred": {"type": "boolean"},
        "limit": {"type": "integer", "description": "Bulk rail cap; default 150 unless given"},
        "all": {
            "type": "boolean",
            "description": "Explicit unbounded bulk run; also requires confirm=true",
        },
    },
}


def build_input_schema(spec_name: str) -> dict[str, Any]:
    """Build the JSON schema for one registered tool from its action tables."""
    spec = TOOL_SPECS[spec_name]
    props: dict[str, Any] = {
        "action": {
            "type": "string",
            "enum": [*spec["reads"], *spec["gated"]],
            "description": "One of the actions listed in the enum; reads and gated actions are separate.",
        },
        "params": {
            "type": "object",
            "additionalProperties": True,
            "description": "Action-specific parameters (see each action's needs).",
            "properties": (
                {"filter": _FILTER_SCHEMA, **spec["extra_params"]}
                if spec["filter"]
                else spec["extra_params"]
            ),
        },
    }
    if spec["gated"]:
        # confirm lives ONLY on gated tools' schemas and defaults to false.
        props["confirm"] = {
            "type": "boolean",
            "default": False,
            "description": (
                "false (default): gated actions run as a --dry-run preview, nothing changes. "
                "true: run for real — only after the user explicitly approved the preview."
            ),
        }
    return {"type": "object", "properties": props, "required": ["action"]}


INPUT_SCHEMAS = {name: build_input_schema(name) for name in TOOL_SPECS}


async def call_tool_impl(name: str, arguments: dict[str, Any]) -> dict:
    """Async MCP entry point: dispatch off the event loop via to_thread."""
    return await asyncio.to_thread(call_tool_sync, name, arguments)


def call_tool_sync(name: str, arguments: dict[str, Any]) -> dict:
    """Dispatch an MCP tool call to the tool layer (testable without stdio).

    Runs synchronously so the blocking subprocess call never blocks the
    event loop; call_tool_impl awaits it via asyncio.to_thread.
    """
    if name not in TOOL_SPECS:
        raise ValueError(f"unknown tool {name!r}")
    arguments = dict(arguments or {})
    action = arguments.get("action")
    if not isinstance(action, str):
        raise ValueError("params 'action' (string) is required")
    params = dict(arguments.get("params") or {})
    if not isinstance(params, dict):
        raise ValueError("'params' must be an object")
    if "confirm" in INPUT_SCHEMAS[name]["properties"]:
        # confirm is a top-level tool argument; the tool layer expects it
        # merged into params. Precedence: an explicit params.confirm from the
        # client wins over the top-level argument (fail-safe: absence -> false,
        # which is the dry-run default either way).
        params.setdefault("confirm", bool(arguments.get("confirm", False)))
    return TOOL_SPECS[name]["tool"].dispatch(action, params)


def make_server() -> lowlevel.Server:
    """Build the low-level MCP Server with list/call tool handlers."""

    async def on_list_tools(ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=name,
                    description=TOOL_SPECS[name]["description"],
                    input_schema=INPUT_SCHEMAS[name],
                )
                for name in TOOL_SPECS
            ]
        )

    async def on_call_tool(ctx, params) -> types.CallToolResult:
        name = params.name
        try:
            result = await call_tool_impl(name, dict(params.arguments or {}))
        except ValueError as exc:
            raise ValueError(f"invalid arguments for {name}: {exc}") from exc
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result))]
        )

    return lowlevel.Server(
        SERVER_NAME,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


async def _run_stdio() -> None:
    server = make_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


# ---------------------------------------------------------------------------
# HTTP transport (streamable-http) with bearer-token auth
# ---------------------------------------------------------------------------
# Selected when MCP_BEARER or MCP_PORT is set; stdio stays the default. The
# token comes ONLY from the environment (MCP_BEARER) — never a literal.
DEFAULT_HTTP_HOST = "0.0.0.0"
DEFAULT_HTTP_PORT = 8010


def resolve_http_config(
    env: "dict[str, str] | os._Environ[str] | None" = None,
) -> dict[str, Any] | None:
    """Resolve the HTTP transport config from env vars, or None for stdio.

    HTTP mode is opted in via MCP_BEARER (bearer token required) or MCP_PORT
    (defaults the bearer token to empty -> HTTP without auth is NOT possible:
    MCP_PORT alone still requires MCP_BEARER, so an unauthenticated HTTP
    listener cannot be started by accident). Returns None when neither is set.
    """
    if env is None:
        env = os.environ
    bearer = env.get("MCP_BEARER")
    if bearer is None and env.get("MCP_PORT") is None:
        return None
    if not bearer:
        raise ValueError("MCP_BEARER must be a non-empty token when HTTP transport is selected")
    host = env.get("MCP_HOST") or DEFAULT_HTTP_HOST
    try:
        port = int(env.get("MCP_PORT", DEFAULT_HTTP_PORT))
    except ValueError as exc:
        raise ValueError(f"MCP_PORT must be an integer, got {env.get('MCP_PORT')!r}") from exc
    return {"host": host, "port": port, "bearer": bearer}


class BearerAuthMiddleware:
    """Pure-ASGI middleware: require 'Authorization: Bearer ***'.

    Constant-time compare via secrets.compare_digest on the full header
    value; anything else (missing header, wrong scheme, wrong token) gets a
    401 JSONResponse before the MCP session manager ever sees the request.
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}"

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        provided = headers.get("authorization", "")
        if secrets.compare_digest(provided, self._expected):
            await self.app(scope, receive, send)
            return
        from starlette.responses import JSONResponse

        response = JSONResponse(
            {"error": "unauthorized", "detail": "missing or invalid bearer token"},
            status_code=401,
        )
        await response(scope, receive, send)


def make_http_asgi(server: Any, bearer: str) -> Any:
    """Build the Starlette app serving the server over streamable-http at /mcp."""
    from contextlib import asynccontextmanager

    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.routing import Route

    # stateless=True: each HTTP request is a self-contained MCP exchange, so
    # the ASGI process holds no per-client session state.
    manager = StreamableHTTPSessionManager(app=server, json_response=True, stateless=True)

    async def handle_streamable_http(scope: Any, receive: Any, send: Any) -> None:
        await manager.handle_request(scope, receive, send)

    @asynccontextmanager
    async def lifespan(app: Any):
        async with manager.run():
            yield

    # Explicit Route on /mcp (not Mount, which 307-redirects /mcp -> /mcp/
    # before the auth middleware can see the request).
    app = Starlette(
        routes=[
            Route(
                "/mcp",
                BearerAuthMiddleware(handle_streamable_http, bearer),
                methods=["POST", "GET", "DELETE"],
            )
        ],
        lifespan=lifespan,
    )
    return app


async def _run_http(host: str, port: int, bearer: str) -> None:
    """Serve the MCP server over streamable-http with bearer auth."""
    import uvicorn

    config = uvicorn.Config(
        make_http_asgi(make_server(), bearer),
        host=host,
        port=port,
        log_level="info",
    )
    await uvicorn.Server(config).serve()


def main() -> None:
    """Entry point: MCP stdio by default; HTTP when MCP_BEARER/MCP_PORT set."""
    # Update-check off by default for this server's CLI subprocesses (the CLI's
    # self-update path cannot be verified offline; updates are manual). An env
    # var set in the MCP config would also work, but Hermes config env values
    # round-trip as YAML ints, which the stdio schema rejects.
    os.environ.setdefault("PROTON_NO_UPDATE_CHECK", "1")
    http_cfg = resolve_http_config()
    if http_cfg is not None:
        asyncio.run(_run_http(http_cfg["host"], http_cfg["port"], http_cfg["bearer"]))
    else:
        asyncio.run(_run_stdio())


if __name__ == "__main__":
    main()
