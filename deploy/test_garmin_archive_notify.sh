#!/usr/bin/env bash
# test_garmin_archive_notify.sh — tests for the alarm hook and its drain
# (run: bash this file).
#
# The property under test is boring and load-bearing: the hook always exits 0
# (it must never change the checker's verdict) and the drain reports each
# notice exactly once, prints nothing when there is nothing, and never
# replays history on a fresh install.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOK="$HERE/garmin-archive-notify.sh"
DRAIN="$HERE/garmin-notify-drain.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

pass=0
fail=0
ok() { printf '  ok   %s\n' "$*"; pass=$((pass + 1)); }
no() { printf '  FAIL %s\n' "$*"; fail=$((fail + 1)); }
assert_eq() { if [ "$1" = "$2" ]; then ok "$3"; else no "$3 (got '$1', want '$2')"; fi; }
assert_empty() { if [ -z "$1" ]; then ok "$2"; else no "$2 (got '$1')"; fi; }
assert_match() {  # assert_match <value> <glob> <label>
  # shellcheck disable=SC2254  # the pattern is a glob by design
  case "$1" in
    $2) ok "$3" ;;
    *) no "$3 (got '$1')" ;;
  esac
}
assert_no_match() {
  # shellcheck disable=SC2254
  case "$1" in
    $2) no "$3 (got '$1')" ;;
    *) ok "$3" ;;
  esac
}

SPOOL="$WORK/spool"
NOTICE="$SPOOL/notices.log"
MARKER="$WORK/state/seen"
hook() { GARMIN_NOTICE_DIR="$SPOOL" bash "$HOOK" "$@"; }
drain() { GARMIN_NOTICE_FILE="$NOTICE" GARMIN_NOTICE_MARKER="$MARKER" bash "$DRAIN"; }

printf 'garmin alert hook and drain\n'

# 1. the hook queues one line and exits 0
hook "first alarm" >/dev/null
assert_eq "$?" 0 "hook exits 0"
assert_eq "$(wc -l <"$NOTICE")" 1 "one notice line"
assert_match "$(cat "$NOTICE")" "*Z	first alarm" "stamp, tab, message"

# 2. a multi-line message stays one line
hook "line one
line two" >/dev/null
assert_eq "$(wc -l <"$NOTICE")" 2 "multi-line message flattened to one line"
assert_match "$(tail -1 "$NOTICE")" "*line one line two" "flattened content kept"

# 3. the hook still exits 0 when the spool cannot be created
blocked="$WORK/blocked"
printf 'not a directory\n' >"$blocked"
GARMIN_NOTICE_DIR="$blocked" bash "$HOOK" "boom" >/dev/null 2>&1
assert_eq "$?" 0 "hook exits 0 when the spool is unusable"

# 4. the spool stays bounded
i=0
while [ "$i" -lt 240 ]; do
  printf 'x\n' >>"$NOTICE"
  i=$((i + 1))
done
hook "after trim" >/dev/null
assert_eq "$(wc -l <"$NOTICE")" 200 "spool trimmed to 200 lines"
assert_match "$(tail -1 "$NOTICE")" "*after trim" "newest notice survives the trim"

# 5. drain on a missing spool prints nothing
rm -f "$NOTICE"
assert_empty "$(drain)" "no spool, no output"

# 6. first drain reports only the newest notice
: >"$NOTICE"
hook "old alarm" >/dev/null
hook "newest alarm" >/dev/null
out="$(drain)"
assert_match "$out" "*newest alarm*" "first run reports the newest notice"
assert_no_match "$out" "*old alarm*" "first run does not replay history"

# 7. nothing new means no output at all
assert_empty "$(drain)" "second run is silent"

# 8. a new notice is reported exactly once
hook "third alarm" >/dev/null
out="$(drain)"
assert_match "$out" "*1 new*" "new notice counted"
assert_match "$out" "*third alarm*" "new notice carried"
assert_no_match "$out" "*newest alarm*" "already delivered notice not repeated"
assert_empty "$(drain)" "delivered notice is not repeated"

# 9. a trimmed spool resets the marker instead of going quiet
hook "before trim" >/dev/null
printf '%s\n' 9999 >"$MARKER"
out="$(drain)"
assert_match "$out" "*before trim*" "trimmed spool reports the newest line"

# 10. an unreadable marker does not crash or dump history
printf 'garbage\n' >"$MARKER"
hook "after garbage marker" >/dev/null
out="$(drain)"
assert_match "$out" "*after garbage marker*" "garbage marker recovers to the newest line"

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" = 0 ]
