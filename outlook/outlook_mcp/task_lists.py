"""Microsoft To-Do task list operations (Graph /me/todo/lists)."""
from __future__ import annotations

from typing import Any

from .graph import request


def create_task_list(display_name: str) -> Any:
    return request("POST", "/me/todo/lists",
                   json_body={"displayName": display_name})
