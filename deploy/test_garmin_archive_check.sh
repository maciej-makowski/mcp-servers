#!/usr/bin/env bash
# test_garmin_archive_check.sh — end-to-end test for garmin-archive-check.sh
# against a stub relay and a throwaway store, with no Proton, MCP server or
# network in the loop (run: bash this file).
#
# The regression this pins lived in the shell CONSUMER (the checker read the
# tool payload at the wrong level), so a test that stops at the python helper
# boundary would not have caught it. Each case asserts the written
# state/backup-status.json: healthy vs unhealthy, and a reason that names the
# real fault instead of an empty folder.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CHECK_SRC="$HERE/garmin-archive-check.sh"
HELPER_SRC="$HERE/garmin-drive-listing.py"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

pass=0
fail=0
ok() { printf '  ok   %s\n' "$*"; pass=$((pass + 1)); }
no() { printf '  FAIL %s\n' "$*"; fail=$((fail + 1)); }

mkdir -p "$WORK/store/state"
printf 'MCP_BEARER=dummy\n' >"$WORK/proton.env"

# The checker hard-codes its production paths; rewrite every one of them and
# prove the rewrite landed before trusting any assertion below.
CHECK="$WORK/check.sh"
sed -e "s#^STORE_DIR=/home/mcp/garmin-store#STORE_DIR=$WORK/store#" \
    -e "s#^LOG=/var/log/garmin-archive.log#LOG=$WORK/pipeline.log#" \
    -e "s#^RELAY_PY=/usr/local/sbin/garmin-mcp-relay.py#RELAY_PY=$WORK/relay.py#" \
    -e "s#^DRIVE_HELPER=/usr/local/sbin/garmin-drive-listing.py#DRIVE_HELPER=$WORK/listing.py#" \
    -e "s#/home/mcp/env/proton.env#$WORK/proton.env#" \
    -e "s#^NOTIFY_HOOK=/etc/garmin-archive/notify.sh#NOTIFY_HOOK=$WORK/notify.sh#" \
    -e "s#^  chown mcp:mcp#  true chown mcp:mcp#" \
    "$CHECK_SRC" >"$CHECK"
for needle in "STORE_DIR=$WORK/store" "RELAY_PY=$WORK/relay.py" \
              "DRIVE_HELPER=$WORK/listing.py" "LOG=$WORK/pipeline.log"; do
  grep -q "$needle" "$CHECK" || { printf 'harness error: rewrite missed %s\n' "$needle" >&2; exit 1; }
done

cp "$HELPER_SRC" "$WORK/listing.py"

# Stub relay: one envelope per FAKE_MODE, printed like garmin-mcp-relay.py.
cat >"$WORK/relay.py" <<'PY'
import datetime as dt
import json
import os
import sys

mode = os.environ.get("FAKE_MODE", "ok")
today = dt.date.today().isoformat()
if mode == "relay_fail":
    print("relay: transport failure: connection refused", file=sys.stderr)
    raise SystemExit(2)


def stamp(day, link_id="x"):
    return {"link_id": link_id, "name": "garmin-archive-%s.age" % day,
            "type": "file", "size": 362476900}


if mode == "empty":
    body = {"success": True, "exit_code": 0, "data": {"count": 0, "total": 0, "items": []},
            "raw": None, "error": None}
elif mode == "success_false":
    body = {"success": False, "exit_code": 1, "meaning": "not found", "data": None,
            "raw": None, "error": None}
elif mode == "autherr":
    body = {"success": True, "auth_required": True, "data": {"items": []},
            "raw": None, "error": None}
elif mode == "truncated":
    body = {"success": True, "exit_code": 0,
            "data": {"count": 1, "total": 900, "items": [stamp(today)]},
            "raw": None, "error": None}
elif mode == "oldstamp":
    body = {"success": True, "exit_code": 0,
            "data": {"count": 2, "total": 2,
                     "items": [stamp("2000-01-01", "old"), stamp(today)]},
            "raw": None, "error": None}
else:
    body = {"success": True, "exit_code": 0,
            "data": {"count": 1, "total": 1, "items": [stamp(today)]},
            "raw": None, "error": None}
print(json.dumps(body))
PY

field() {  # field <json-file> <key>
  python3 - "$1" "$2" <<'PY'
import json, sys
print(json.load(open(sys.argv[1])).get(sys.argv[2]))
PY
}

TODAY="$(date +%F)"
STATUS="$WORK/store/state/backup-status.json"

run_check() {  # run_check <sentinel: yes|no> [FAKE_MODE]
  local sentinel="$1" mode="${2:-ok}"
  rm -f "$STATUS" "$WORK/pipeline.log.1"
  : >"$WORK/pipeline.log"
  if [ "$sentinel" = yes ]; then
    printf '2026-11-28T09:28:28Z UPLOADED garmin-archive-%s\n' "$TODAY" >"$WORK/pipeline.log"
  fi
  GARMIN_NOTICE_DIR="$WORK/notices" FAKE_MODE="$mode" bash "$CHECK" >"$WORK/check.out" 2>&1
  RC=$?
}

assert_rc() {  # assert_rc <expected> <label>
  if [ "$RC" = "$1" ]; then ok "$2"; else no "$2 (rc=$RC)"; fi
}

assert_field() {  # assert_field <key> <expected> <label>
  local got
  got="$(field "$STATUS" "$1")"
  if [ "$got" = "$2" ]; then ok "$3"; else no "$3 (got '$got')"; fi
}

assert_reason() {  # assert_reason <glob> <label>
  local reason
  reason="$(field "$STATUS" reason)"
  # the caller passes a glob, deliberately
  # shellcheck disable=SC2254
  case "$reason" in
    $1) ok "$2" ;;
    *) no "$2 (reason: $reason)" ;;
  esac
}

printf 'garmin-archive-check.sh end-to-end\n'

# 1. healthy: sentinel present, today's stamp on Drive
run_check yes ok
assert_rc 0 "healthy run exits 0"
assert_field off_host_healthy True "healthy status true"
assert_field newest_drive_item "garmin-archive-$TODAY.age" "newest item recorded"
assert_field last_upload "$TODAY" "last_upload recorded"

# 2. an empty folder says so, with the count
run_check yes empty
assert_rc 1 "empty folder exits 1"
assert_reason "*listing had 0 items*" "empty folder reason names the count"

# 3. a failed tool call is not an empty folder
run_check yes success_false
assert_rc 1 "failed call exits 1"
assert_reason "*drive listing failed*not found*" "failed call reason quotes the fault"
assert_field newest_drive_item None "failed call records no item"

# 4. auth failure is named
run_check yes autherr
assert_reason "*auth_required*" "auth failure is named"

# 5. transport failure is named and retention is reported unverified
run_check yes relay_fail
assert_rc 1 "relay failure exits 1"
assert_reason "*relay list failed*connection refused*" "transport failure is named"
assert_reason "*retention unverified*" "retention reported unverified"

# 6. a truncated page is refused
run_check yes truncated
assert_reason "*truncated*" "truncated page refused"

# 7. the retention assertion fires on an old stamp
run_check yes oldstamp
assert_rc 1 "old stamp exits 1"
assert_reason "*older than 14 d (2000-01-01*" "retention assertion names the stamp"

# 8. helper not installed yet: loud, not silent
mv "$WORK/listing.py" "$WORK/listing.py.off"
run_check yes ok
mv "$WORK/listing.py.off" "$WORK/listing.py"
assert_reason "*drive listing failed*" "missing helper is loud"

# 9. a rotation that moved today's sentinel aside must not blind the check
run_check no ok
printf '2026-11-28T04:47:09Z UPLOADED garmin-archive-%s\n' "$TODAY" >"$WORK/pipeline.log.1"
GARMIN_NOTICE_DIR="$WORK/notices" FAKE_MODE=ok bash "$CHECK" >"$WORK/check.out" 2>&1
RC=$?
assert_rc 0 "rotated sentinel still counts"

# 10. no sentinel in either log is reported
run_check no ok
assert_reason "*sentinel missing*" "missing sentinel reported"

# 11. an unhealthy run reaches the notify hook, and a healthy one does not
NOTIFY_SRC="$HERE/garmin-archive-notify.sh"
if [ -f "$NOTIFY_SRC" ]; then
  printf '#!/usr/bin/env bash\nexec bash %q "$@"\n' "$NOTIFY_SRC" >"$WORK/notify.sh"
  chmod +x "$WORK/notify.sh"
  rm -rf "$WORK/notices"
  run_check yes empty
  if [ -s "$WORK/notices/notices.log" ] && grep -q "UNHEALTHY" "$WORK/notices/notices.log"; then
    ok "unhealthy run queues a notice"
  else
    no "unhealthy run queues a notice"
  fi
  rm -rf "$WORK/notices"
  run_check yes ok
  if [ -s "$WORK/notices/notices.log" ]; then
    no "healthy run queues no notice"
  else
    ok "healthy run queues no notice"
  fi
  assert_rc 0 "hook does not alter a healthy verdict"
else
  no "notify hook present for the integration case"
fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" = 0 ]
