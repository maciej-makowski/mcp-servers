#!/usr/bin/env python3
"""garmin-drive-listing.py — read a proton_drive result for the garmin archive
scripts, and judge a gated action's result envelope.

The proton MCP's proton_drive tool answers with the wrapper envelope
``{"success": ..., "data": {"count": n, "items": [...], "total": n}, "raw": ...,
"error": ...}`` (host-verified 2026-11-28: ``params.dir`` is honoured, the
items live under ``data``). The archive scripts originally read ``items`` at
the TOP level, so every listing parsed as empty: the 09:43 checker reported
"newest Drive item not under 48 h ()" against a folder holding the day's
upload, and the nightly prune never found a single ref. One implementation
here, used by every consumer, so the readers cannot drift apart again.

Modes:

  newest <json-file>
      Prints ``KEY=value`` lines (NEWEST_ITEM, NEWEST_DATE, OLDEST_DATE,
      LIST_COUNT) for the ``garmin-archive-<date>.age`` stamps in the
      listing. Exit 0 for any well-formed complete listing, including zero
      items.

  prune-refs <json-file> [--keep-days N]
      Prints a JSON array of link_ids for stamps older than the retention
      window (default 14 days, minimum 1).

  check <json-file>
      Prints nothing and exits 0 when the envelope reports a successful
      call; exit 3 with the reason otherwise. Used to judge a gated
      action's result (the trash), whose rc is 0 even for a failed call.

An unusable answer exits 3 with a one-line diagnostic on stderr: the
envelope reports a failure (``success: false``, ``auth_required``, a
non-null ``error``, a non-zero ``exit_code`` at ANY level of the payload),
a gated preview envelope, a truncated page (``total`` larger than the items
returned), unparseable output, or a missing file. An empty folder and a
broken listing must never look the same to the caller.
"""
import datetime as dt
import json
import re
import sys

PREFIX = "garmin-archive-"
SUFFIX = ".age"
STAMP_RE = re.compile(r"garmin-archive-(\d{4}-\d{2}-\d{2})\.age")
KEEP_DAYS_DEFAULT = 14


def _failure(node):
    """Return a message when this dict reports a failed call, else None."""
    if not isinstance(node, dict):
        return None
    if node.get("auth_required"):
        return "auth_required: the proton session needs a login"
    if node.get("error"):
        return "tool error: %s" % str(node["error"])[:300]
    if node.get("success") is False:
        detail = node.get("meaning") or node.get("message") or "success=false"
        return "tool reported failure: %s" % str(detail)[:300]
    exit_code = node.get("exit_code")
    if isinstance(exit_code, int) and exit_code != 0:
        detail = node.get("meaning") or node.get("message") or ""
        return "CLI exit %d %s" % (exit_code, str(detail)[:200])
    return None


def check_envelope(payload):
    """Raise ValueError when the payload is not a successful tool result."""
    if isinstance(payload, list):
        return
    if not isinstance(payload, dict):
        raise ValueError("payload is %s, not an object" % type(payload).__name__)
    detail = _failure(payload)
    if detail:
        raise ValueError(detail)
    if payload.get("applied") is False or payload.get("dry_run") is True:
        raise ValueError("gated preview envelope, not a completed call")


def unwrap(payload):
    """Return the item list from a proton_drive listing envelope.

    Descends ``items`` / ``results`` / ``data`` (in that order) one level at
    a time and checks EVERY dict on the way, so a failure reported inside
    ``data`` cannot pass as a listing. An ``items``/``results`` value of
    null is an empty list (a CLI serialising an empty vec); a null ``data``
    is a missing listing and stays a failure.
    """
    check_envelope(payload)
    node = payload
    for _ in range(6):
        if isinstance(node, list):
            return node
        if not isinstance(node, dict):
            break
        detail = _failure(node)
        if detail:
            raise ValueError(detail)
        for key in ("items", "results", "data"):
            if key in node:
                node = node[key]
                if node is None:
                    if key == "data":
                        raise ValueError("listing data is null")
                    return []
                break
        else:
            break
    if isinstance(node, list):
        return node
    raise ValueError("no item list in the tool payload")


def _total(payload):
    """The envelope's own item count, when it states one."""
    for node in (payload, payload.get("data") if isinstance(payload, dict) else None):
        if isinstance(node, dict):
            total = node.get("total")
            if isinstance(total, int):
                return total
    return None


def items(payload):
    """The listing's items, refusing a page that does not hold them all."""
    listed = unwrap(payload)
    total = _total(payload)
    if total is not None and total > len(listed):
        raise ValueError("listing truncated: total %d, received %d"
                         % (total, len(listed)))
    return listed


def _stamp(item):
    """(name, day) for a garmin-archive stamp item, else (None, None)."""
    if not isinstance(item, dict):
        return None, None
    name = str(item.get("name") or item.get("path") or "")
    match = STAMP_RE.fullmatch(name)
    if not match:
        return None, None
    return name, match.group(1)


def newest(payload):
    listed = items(payload)
    newest_name = ""
    newest_date = ""
    oldest_date = ""
    for item in listed:
        name, day = _stamp(item)
        if not day:
            continue
        if day > newest_date:
            newest_name, newest_date = name, day
        if not oldest_date or day < oldest_date:
            oldest_date = day
    total = _total(payload)
    return {
        "NEWEST_ITEM": newest_name,
        "NEWEST_DATE": newest_date,
        "OLDEST_DATE": oldest_date,
        "LIST_COUNT": str(total if total is not None else len(listed)),
    }


def prune_refs(payload, keep_days=KEEP_DAYS_DEFAULT):
    listed = items(payload)
    cutoff = (dt.date.today() - dt.timedelta(days=keep_days)).isoformat()
    refs = []
    for item in listed:
        name, day = _stamp(item)
        if not day:
            continue
        if day < cutoff and item.get("link_id"):
            refs.append(item["link_id"])
    return refs


def load(path):
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError("unparseable tool output (%s): %s"
                         % (exc, " ".join(text.split())[:300]))


USAGE = "usage: garmin-drive-listing.py {newest|prune-refs|check} <json-file> [--keep-days N]"


def main(argv):
    args = argv[1:]
    if not args or args[0] not in ("newest", "prune-refs", "check"):
        print(USAGE, file=sys.stderr)
        return 2
    mode = args[0]
    positional = []
    keep_days = KEEP_DAYS_DEFAULT
    index = 1
    while index < len(args):
        if args[index] == "--keep-days":
            if index + 1 >= len(args):
                print("--keep-days needs an integer", file=sys.stderr)
                return 2
            try:
                keep_days = int(args[index + 1])
            except ValueError:
                print("--keep-days needs an integer", file=sys.stderr)
                return 2
            index += 2
            continue
        positional.append(args[index])
        index += 1
    if len(positional) != 1:
        print(USAGE, file=sys.stderr)
        return 2
    if "--keep-days" in args and mode != "prune-refs":
        print("--keep-days applies to prune-refs only", file=sys.stderr)
        return 2
    if keep_days < 1:
        print("--keep-days must be at least 1 (refusing to prune live stamps)",
              file=sys.stderr)
        return 2
    try:
        payload = load(positional[0])
        if mode == "check":
            check_envelope(payload)
            return 0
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
