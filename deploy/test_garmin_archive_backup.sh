#!/usr/bin/env bash
# test_garmin_archive_backup.sh — end-to-end test for the nightly backup's
# UPLOAD + VERIFY path against a stub relay, with no Proton, MCP server or
# network in the loop (run: bash this file).
#
# The regression this pins lived in the SHELL CONSUMER: the upload was judged
# by an inline walker that skipped a gated-preview envelope together with its
# children, so the nightly logged "MISMATCH name=None size=None" and the
# payload that explained the failure never reached the log (2026-12-02, 04,
# 05 all failed that way). A helper-only test would not have caught the
# retry, the log line, or the stage cleanup, so each case asserts the
# pipeline log, the exit code and the spool.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# BACKUP_SRC_OVERRIDE lets the regression check run this same suite against
# origin/main's script: the suite must FAIL there (it pins the 2026-12-02/04/05
# "MISMATCH name=None size=None" log line), or it proves nothing.
BACKUP_SRC="${BACKUP_SRC_OVERRIDE:-$HERE/garmin-archive-backup.sh}"
HELPER_SRC="$HERE/garmin-drive-listing.py"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

pass=0
fail=0
ok() { printf '  ok   %s\n' "$*"; pass=$((pass + 1)); }
no() { printf '  FAIL %s\n' "$*"; fail=$((fail + 1)); }

TODAY="$(date +%F)"
mkdir -p "$WORK/store/state" "$WORK/stamps" "$WORK/spool" "$WORK/tmp" \
         "$WORK/bin" "$WORK/stamps/garmin-archive-$TODAY"
printf 'payload\n' >"$WORK/store/index.db"
printf 'payload\n' >"$WORK/stamps/garmin-archive-$TODAY/manifest.txt"
printf 'age1dummyrecipient\n' >"$WORK/age-recipient"
printf 'MCP_BEARER=dummy\n' >"$WORK/proton.env"

# Stub age: age -r RECIPIENT -o OUT IN  ->  copy IN to OUT.
cat >"$WORK/bin/age" <<'SH'
#!/usr/bin/env bash
out=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -r) shift 2 ;;
    *) in="$1"; shift ;;
  esac
done
cp -- "$in" "$out"
SH
chmod +x "$WORK/bin/age"

# Stub relay: one envelope per FAKE_MODE, printed like garmin-mcp-relay.py.
cat >"$WORK/relay.py" <<'PY'
import json
import os
import sys

mode = os.environ.get("FAKE_MODE", "ok")
counter = os.environ.get("FAKE_COUNTER", "")
try:
    arguments = json.loads(sys.argv[1])
except (IndexError, ValueError):
    print("relay: bad arguments", file=sys.stderr)
    raise SystemExit(2)
action = arguments.get("action")

if mode == "relayfail":
    print("relay: transport failure: connection refused", file=sys.stderr)
    raise SystemExit(2)

if action == "list":
    recorded = os.environ.get("FAKE_ITEM_FILE", "")
    found = []
    if recorded and os.path.exists(recorded):
        found = [json.load(open(recorded))]
    print(json.dumps({"success": True, "exit_code": 0,
                      "data": {"count": len(found), "total": len(found),
                               "items": found},
                      "raw": None, "error": None}))
    raise SystemExit(0)

if action == "trash":
    recorded = os.environ.get("FAKE_TRASH_FILE", "")
    if recorded:
        with open(recorded, "w") as handle:
            json.dump(arguments, handle)
    print(json.dumps({"success": True, "exit_code": 0,
                      "data": {"action": "trashed", "count": 1},
                      "raw": None, "error": None,
                      "applied": True, "dry_run": False}))
    raise SystemExit(0)

if action == "upload":
    # Count upload calls only: the prune's listing goes through the same stub.
    attempt = 1
    if counter:
        try:
            attempt = int(open(counter).read().strip() or "1")
        except (OSError, ValueError):
            attempt = 1
        open(counter, "w").write(str(attempt + 1))
    path = arguments["params"]["path"]
    size = os.path.getsize(path)
    name = os.path.basename(path)
    recorded = os.environ.get("FAKE_ITEM_FILE", "")
    if mode == "draft_conflict":
        print(json.dumps({"success": False, "exit_code": 4,
                          "meaning": "ambiguous", "auth_required": False,
                          "data": None,
                          "raw": "Error: [HTTP 409] 2500: Draft revision "
                                 "already exists for this link.\n",
                          "error": None, "applied": False, "dry_run": False,
                          "action": "upload"}))
        raise SystemExit(0)
    if mode == "fail_present":
        # The bytes landed, the answer did not: record what the folder holds,
        # carrying the 5324-byte framing overhead the live API adds.
        if recorded:
            with open(recorded, "w") as handle:
                json.dump({"name": name, "size": size + 5324}, handle)
        print(json.dumps({"success": False, "exit_code": 5,
                          "meaning": "network-or-server-error",
                          "auth_required": False, "data": None,
                          "raw": "Error: Upload block 8: request failed\n",
                          "error": None, "applied": False, "dry_run": False,
                          "action": "upload"}))
        raise SystemExit(0)
    preview = mode == "dryrun" or (mode == "dryrun_once" and attempt == 1)
    if preview:
        print(json.dumps({"success": True, "dry_run": True, "applied": False,
                          "action": "upload",
                          "data": {"action": "upload", "dry_run": True,
                                   "count": 0, "items": []}}))
    else:
        print(json.dumps({"success": True, "exit_code": 0, "meaning": "ok",
                          "auth_required": False,
                          "data": {"action": "uploaded", "count": 1,
                                   "dry_run": False, "name": name,
                                   "size": size},
                          "raw": None, "error": None,
                          "applied": True, "dry_run": False,
                          "action": "upload"}))
    raise SystemExit(0)

print(json.dumps({"success": True, "exit_code": 0, "data": {"items": []}}))
PY
chmod +x "$WORK/relay.py"

cp "$HELPER_SRC" "$WORK/listing.py"

# The script hard-codes its production paths; rewrite every one of them and
# prove the rewrite landed before trusting any assertion below.
BACKUP="$WORK/backup.sh"
sed -e "s#^STORE_DIR=/home/mcp/garmin-store#STORE_DIR=$WORK/store#" \
    -e "s#^STAMP_ROOT=/srv/backups/garmin#STAMP_ROOT=$WORK/stamps#" \
    -e "s#^LOG=/var/log/garmin-archive.log#LOG=$WORK/pipeline.log#" \
    -e "s#^AGE_RECIPIENT_FILE=/etc/matrix-backup/age-recipient#AGE_RECIPIENT_FILE=$WORK/age-recipient#" \
    -e "s#^RELAY_PY=/usr/local/sbin/garmin-mcp-relay.py#RELAY_PY=$WORK/relay.py#" \
    -e "s#^DRIVE_HELPER=/usr/local/sbin/garmin-drive-listing.py#DRIVE_HELPER=$WORK/listing.py#" \
    -e "s#/home/mcp/env/proton.env#$WORK/proton.env#" \
    -e "s#/srv/mcp_files/send#$WORK/spool#" \
    -e "s#/var/tmp/#$WORK/tmp/#g" \
    -e "s#^export PATH=.*#export PATH=$WORK/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin#" \
    "$BACKUP_SRC" >"$BACKUP"
for needle in "STORE_DIR=$WORK/store" "STAMP_ROOT=$WORK/stamps" \
              "RELAY_PY=$WORK/relay.py" "DRIVE_HELPER=$WORK/listing.py" \
              "LOG=$WORK/pipeline.log" "$WORK/spool" "$WORK/proton.env" \
              "PATH=$WORK/bin:"; do
  grep -q -- "$needle" "$BACKUP" \
    || { printf 'harness error: rewrite missed %s\n' "$needle" >&2; exit 1; }
done
# The production script stages root-owned 0644; keep that, it is the containment
# gate the proton container reads. Nothing else in the script needs root.

run_backup() {  # run_backup <FAKE_MODE> [listing-item JSON]
  local mode="$1"
  : >"$WORK/pipeline.log"
  rm -f "$WORK/count" "$WORK/listing-item.json" "$WORK/trash.json"
  if [ "$#" -gt 1 ]; then printf '%s\n' "$2" >"$WORK/listing-item.json"; fi
  PATH="$WORK/bin:$PATH" FAKE_MODE="$mode" FAKE_COUNTER="$WORK/count" \
    FAKE_ITEM_FILE="$WORK/listing-item.json" \
    FAKE_TRASH_FILE="$WORK/trash.json" \
    GARMIN_UPLOAD_RETRY_SLEEP=0 bash "$BACKUP" >/dev/null 2>&1
  RC=$?
}

assert_rc() {  # assert_rc <expected> <label>
  if [ "$RC" = "$1" ]; then ok "$2"; else no "$2 (rc=$RC)"; fi
}

assert_log() {  # assert_log <glob> <label>
  # shellcheck disable=SC2254
  case "$(cat "$WORK/pipeline.log")" in
    $1) ok "$2" ;;
    *) no "$2 (log: $(tr '\n' '|' <"$WORK/pipeline.log" | tail -c 400))" ;;
  esac
}

assert_log_lacks() {  # assert_log_lacks <string> <label>
  if grep -qF -- "$1" "$WORK/pipeline.log"; then
    no "$2 (found '$1')"
  else
    ok "$2"
  fi
}

printf 'garmin-archive-backup.sh upload path (stub relay)\n'

# 1. a clean upload logs the sentinel and clears the spool
run_backup ok
assert_rc 0 "clean upload exits 0"
assert_log "*UPLOADED garmin-archive-$TODAY*" "sentinel written"
if [ -z "$(ls -A "$WORK/spool")" ]; then ok "stage cleaned up"; else no "stage cleaned up"; fi
if [ "$(cat "$WORK/count")" = 2 ]; then ok "one upload attempt"; else no "one upload attempt (count $(cat "$WORK/count"))"; fi

# 2. a gated preview is named as a dry run, never as a name mismatch
run_backup dryrun
assert_rc 1 "preview-only fails the nightly"
assert_log "*gated preview*" "dry run is named"
assert_log_lacks "MISMATCH" "no empty mismatch line"
assert_log "*giving up on the upload*" "gives up loudly"
if [ -z "$(ls -A "$WORK/spool")" ]; then ok "stage cleaned up after failure"; else no "stage cleaned up after failure"; fi
if [ "$(cat "$WORK/count")" = 3 ]; then ok "two attempts before giving up"; else no "two attempts before giving up (count $(cat "$WORK/count"))"; fi

# 3. one transient preview is retried and the second attempt lands
run_backup dryrun_once
assert_rc 0 "retry after a preview succeeds"
assert_log "*retrying the upload in 0s*" "retry is logged"
assert_log "*UPLOADED garmin-archive-$TODAY*" "sentinel written after retry"

# 4. a transport failure is logged with the relay's own text
run_backup relayfail
assert_rc 1 "transport failure fails the nightly"
assert_log "*upload failed via relay*connection refused*" "transport error quotes the relay"
assert_log_lacks "UPLOADED" "no sentinel on transport failure"


# 5. a failed answer whose bytes landed is accepted from the folder
run_backup fail_present
assert_rc 0 "post-commit failure is accepted"
assert_log "*already off-host*PRESENT_SIZE=*" "the folder check is logged with the stored size"
assert_log "*UPLOADED garmin-archive-$TODAY*" "sentinel written from the folder check"
assert_log_lacks "retrying the upload" "no retry burned on a landed stamp"
# the stub's counter holds the NEXT attempt number, so 2 means one upload
if [ "$(cat "$WORK/count")" = 2 ]; then ok "one upload attempt only"; else no "one upload attempt only (count $(cat "$WORK/count"))"; fi

# 6. a stuck draft revision is named and not retried a third time
run_backup draft_conflict
assert_rc 1 "draft conflict fails the nightly"
assert_log "*Draft revision already exists*" "the raw conflict is logged"
assert_log "*draft revision is stuck on the target*" "the operator note is logged"
assert_log_lacks "UPLOADED" "no sentinel on a draft conflict"
if [ "$(cat "$WORK/count")" = 3 ]; then ok "no third upload attempt"; else no "no third upload attempt (count $(cat "$WORK/count"))"; fi

# 7. the prune passes full Drive paths, not link_ids, to proton trash
run_backup ok '{"name":"garmin-archive-2000-01-01.age","link_id":"old-link-id"}'
assert_rc 0 "backup with an old stamp exits 0"
if python3 - "$WORK/trash.json" <<'PY'
import json
import sys
with open(sys.argv[1]) as handle:
    request = json.load(handle)
expected = "/garmin-backups/garmin-archive-2000-01-01.age"
assert request["action"] == "trash", request
assert request["params"]["refs"] == [expected], request
assert request["confirm"] is True, request
PY
then ok "prune passes the full Drive path to trash"; else no "prune passes the full Drive path to trash"; fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" = 0 ]
