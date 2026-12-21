"""Microsoft To-Do checklist item (subtask) operations (Graph /me/todo)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .graph import GraphError, request


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _items_path(list_id: str, task_id: str) -> str:
    return f"/me/todo/lists/{list_id}/tasks/{task_id}/checklistItems"


def list_items(list_id: str, task_id: str) -> Any:
    return request("GET", _items_path(list_id, task_id))


def add_item(list_id: str, task_id: str, display_name: str,
             is_checked: bool = False) -> Any:
    body = {"displayName": display_name, "isChecked": is_checked}
    return request("POST", _items_path(list_id, task_id), json_body=body)


def add_items(list_id: str, task_id: str, items: list[str],
              skip_existing: bool = False) -> dict:
    """POST each name in order; continue after a failure and report it."""
    existing = set()
    if skip_existing:
        existing = {i.get("displayName") for i in
                    list_items(list_id, task_id).get("value", [])}
    created, skipped, failed = [], [], []
    for name in items:
        if name in existing:
            skipped.append(name)
            continue
        try:
            created.append(add_item(list_id, task_id, name))
        except GraphError as exc:
            failed.append({"item": name, "error": str(exc)})
    return {"created": created, "skipped": skipped, "failed": failed}


def update_item(list_id: str, task_id: str, item_id: str, *,
                display_name: str | None = None,
                is_checked: bool | None = None) -> Any:
    patch: dict = {}
    if display_name is not None:
        patch["displayName"] = display_name
    if is_checked is not None:
        patch["isChecked"] = is_checked
        patch["checkedDateTime"] = _now_utc() if is_checked else None
    return request("PATCH", f"{_items_path(list_id, task_id)}/{item_id}",
                   json_body=patch)


def delete_item(list_id: str, task_id: str, item_id: str) -> Any:
    return request("DELETE", f"{_items_path(list_id, task_id)}/{item_id}",
                   ok=(204,))
