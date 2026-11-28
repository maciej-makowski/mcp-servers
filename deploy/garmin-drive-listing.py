#!/usr/bin/env python3
"""garmin-drive-listing.py — read a proton_drive list result for the garmin
archive scripts.

The proton MCP's proton_drive tool answers with the wrapper envelope
``{"success": ..., "data": {"items": [...], "total": n}, "raw": ..., "error": ...}``
(host-verified 2026-11-28: `params.dir` honoured, items live under ``data``).
The archive scripts originally read ``items`` at the TOP level, so every
listing parsed as empty — the 09:43 checker reported "newest Drive item not
under 48 h ()" against a folder that held the day's upload, and the nightly
prune never found a single ref. One implementation here, used by both
scripts, so the two readers cannot drift apart again.

Modes:

  newest <json-file>
      Prints ``KEY=value`` lines (NEWEST_ITEM, NEWEST_DATE, OLDEST_DATE,
      LIST_COUNT) for the ``garmin-archive-<date>.age`` stamps in the
      listing. Exit 0 for any well-formed listing, including zero items;
      exit 3 with a one-line diagnostic on stderr when the envelope reports
      a failure — an empty folder and a broken listing must never look the
      same to the caller.

  prune-refs <json-file> [--keep-days N]
      Prints a JSON array of link_ids for stamps older than the retention
      window (default 14 days). Exit 0 always on a well-formed listing.

A listing counts as failed when the envelope carries ``success: false``,
``auth_required: true``, a non-null ``error``, or a non-zero ``exit_code``.
A gated preview envelope (``dry_run``/``applied`` markers) is not a
listing and is also refused.
"""
import datetime as dt
import json
import re
import sys

PREFIX = "garmin-archive-"
SUFFIX = ".age"
STAMP_RE = re.compile(r"garmin-archive-(\d{4}-\d{2}-\d{2})\.age")
KEEP_DAYS_DEFAULT = 14


def _walk(node, depth=0):
    """Yield every dict/list reachable from node (bounded)."""
    if depth > 6:
        return
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from _walk(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value, depth + 1)


def _is_preview(node):
    return isinstance(node, dict) and (
        node.get("dry_run") is True or node.get("applied") is False)


def unwrap(payload):
    """Return the item list from a proton_drive envelope.

    Accepts the wrapper envelope (items under ``data``), a bare list, or a
    ``{items|results: [...]}`` mapping. Raises ValueError when the payload
    is not a listing or reports a failure.
    """
    node = payload
    for _ in range(6):
        if isinstance(node, list):
            return node
        if not isinstance(node, dict):
            break
        if _is_preview(node):
            raise ValueError("gated preview envelope, not a listing")
        for key in ("items", "results", "data"):
            if key in node:
                node = node[key]
                break
        else:
            break
    if isinstance(node, list):
        return node
    raise ValueError("no item list in the tool payload")


def check_envelope(payload):
    """Raise ValueError when the envelope itself reports a failed call."""
    if isinstance(payload, list):
        return
    if not isinstance(payload, dict):
        raise ValueError("payload is %s, not an object" % type(payload).__name__)
    if payload.get("auth_required"):
        raise ValueError("auth_required: the proton session needs a login")
    if payload.get("error"):
        raise ValueError("tool error: %s" % str(payload["error"])[:300])
    if payload.get("success") is False:
        detail = payload.get("meaning") or payload.get("message") or "success=false"
        raise ValueError("tool reported failure: %s" % str(detail)[:300])
    exit_code = payload.get("exit_code")
    if isinstance(exit_code, int) and exit_code != 0:
        detail = payload.get("meaning") or payload.get("error") or ""
        raise ValueError("CLI exit %d %s" % (exit_code, str(detail)[:200]))


def load(path):
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError("unparseable tool output (%s): %s"
                         % (exc, " ".join(text.split())[:300]))


def stamps(items):
    """Mapping name -> date for the garmin-archive-YYYY-MM-DD.age stamps."""
    found = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        match = STAMP_RE.fullmatch(name)
        if match:
            found[name] = match.group(1)
    return found


def newest(payload):
    items = unwrap(payload)
    found = stamps(items)
    newest_name = ""
    newest_date = ""
    oldest_date = ""
    for name, day in found.items():
        if day > newest_date:
            newest_name, newest_date = name, day
        if not oldest_date or day < oldest_date:
            oldest_date = day
    return {
        "NEWEST_ITEM": newest_name,
        "NEWEST_DATE": newest_date,
        "OLDEST_DATE": oldest_date,
        "LIST_COUNT": str(len(items)),
    }


def prune_refs(payload, keep_days=KEEP_DAYS_DEFAULT):
    items = unwrap(payload)
    cutoff = (dt.date.today() - dt.timedelta(days=keep_days)).isoformat()
    refs = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not name.startswith(PREFIX) or not name.endswith(SUFFIX):
            continue
        day = name[len(PREFIX):-len(SUFFIX)]
        if day < cutoff and item.get("link_id"):
            refs.append(item["link_id"])
    return refs


def main(argv):
    if len(argv) < 3 or argv[1] not in ("newest", "prune-refs"):
        print("usage: %s {newest|prune-refs} <json-file> [--keep-days N]"
              % (argv[0] if argv else "garmin-drive-listing.py"), file=sys.stderr)
        return 2
    mode = argv[1]
    keep_days = KEEP_DAYS_DEFAULT
    if "--keep-days" in argv:
        index = argv.index("--keep-days")
        try:
            keep_days = int(argv[index + 1])
        except (IndexError, ValueError):
            print("--keep-days needs an integer", file=sys.stderr)
            return 2
    try:
        payload = load(argv[2])
        check_envelope(payload)
        if mode == "newest":
            fields = newest(payload)
        else:
            print(json.dumps(prune_refs(payload, keep_days)))
            return 0
    except (OSError, ValueError) as exc:
        print(str(exc).replace("\n", " ")[:300], file=sys.stderr)
        return 3
    for key, value in fields.items():
        print("%s=%s" % (key, value.replace("\n", " ")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
