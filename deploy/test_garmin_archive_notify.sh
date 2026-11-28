#!/usr/bin/env bash
# test_garmin_archive_notify.sh — tests for the alarm hook and its drain
# (run: bash this file).
#
# Properties under test: the hook exits 0 on every path (it must never change
# the checker's verdict) and leaves a spool the unprivileged drain can read;
# the drain reports each notice once, prints nothing when there is nothing,
# and keeps working at the spool's line cap, where a line-count marker would
# silently stop delivering.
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
fresh() { rm -rf "$SPOOL" "$MARKER"; }

printf 'garmin alert hook and drain\n'

# 1. the hook queues one line and exits 0
fresh
hook "first alarm" >/dev/null
assert_eq "$?" 0 "hook exits 0"
assert_eq "$(wc -l <"$NOTICE")" 1 "one notice line"
assert_match "$(cat "$NOTICE")" "*Z	first alarm" "stamp, tab, message"
assert_match "$(hook "second alarm")" "*queued notice: second alarm*" "queue confirmed on stdout"

# 2. a multi-line message stays one line
hook "line one
line two" >/dev/null
assert_eq "$(wc -l <"$NOTICE")" 3 "multi-line message flattened to one line"
assert_match "$(tail -1 "$NOTICE")" "*line one line two" "flattened content kept"

# 3. the hook still exits 0 when the spool cannot be created, and says nothing
#    misleading on stdout
blocked="$WORK/blocked"
printf 'not a directory\n' >"$blocked"
out="$(GARMIN_NOTICE_DIR="$blocked" bash "$HOOK" "boom" 2>/dev/null)"
assert_eq "$?" 0 "hook exits 0 when the spool is unusable"
assert_empty "$out" "no false 'queued' claim on a failed queue"

# 4. permissions survive the caller's umask (the checker runs umask 077)
fresh
( umask 077; hook "under umask" >/dev/null )
assert_eq "$(stat -c %a "$SPOOL")" 755 "spool directory readable by the drain"
assert_eq "$(stat -c %a "$NOTICE")" 644 "notice file readable by the drain"

# 5. the spool stays bounded, and the trim does not make it unreadable
i=0
while [ "$i" -lt 240 ]; do
  printf 'x\n' >>"$NOTICE"
  i=$((i + 1))
done
( umask 077; hook "after trim" >/dev/null )
assert_eq "$(wc -l <"$NOTICE")" 200 "spool trimmed to 200 lines"
assert_match "$(tail -1 "$NOTICE")" "*after trim" "newest notice survives the trim"
assert_eq "$(stat -c %a "$NOTICE")" 644 "trimmed spool still readable"

# 6. drain on a missing spool prints nothing
rm -f "$NOTICE"
assert_empty "$(drain)" "no spool, no output"

# 7. first drain reports only the newest notice, labelled honestly
fresh
hook "old alarm" >/dev/null
hook "newest alarm" >/dev/null
out="$(drain)"
assert_match "$out" "*latest retained notice*" "first run is labelled as retained, not new"
assert_match "$out" "*newest alarm*" "first run reports the newest notice"
assert_no_match "$out" "*old alarm*" "first run does not replay history"

# 8. nothing new means no output at all
assert_empty "$(drain)" "second run is silent"

# 9. a new notice is reported exactly once
hook "third alarm" >/dev/null
out="$(drain)"
assert_match "$out" "*1 new*" "new notice counted"
assert_match "$out" "*third alarm*" "new notice carried"
assert_no_match "$out" "*newest alarm*" "already delivered notice not repeated"
assert_empty "$(drain)" "delivered notice is not repeated"

# 10. delivery keeps working at the spool cap (a line-count marker would go
#     permanently silent here)
fresh
mkdir -p "$SPOOL"
i=0
while [ "$i" -lt 199 ]; do
  printf 'filler %d\n' "$i" >>"$NOTICE"
  i=$((i + 1))
done
drain >/dev/null   # marker = last filler
hook "at the cap" >/dev/null
assert_match "$(drain)" "*at the cap*" "notice at the cap is delivered"
hook "over the cap" >/dev/null
assert_eq "$(wc -l <"$NOTICE")" 200 "spool held at the cap"
assert_match "$(drain)" "*over the cap*" "notice past the cap survives the trim"
assert_empty "$(drain)" "nothing repeats after the trim"

# 11. a marker whose line was trimmed away reports the newest line, once
printf '%s\n' "a line that no longer exists" >"$MARKER"
out="$(drain)"
assert_match "$out" "*latest retained notice*" "missing marker line falls back"
assert_match "$out" "*over the cap*" "fallback reports the newest retained notice"
assert_empty "$(drain)" "fallback does not repeat"

# 12. a garbage or empty marker behaves like a missing one
printf 'garbage\n' >"$MARKER"
assert_match "$(drain)" "*latest retained notice*" "garbage marker reports one notice"
printf '\n' >"$MARKER"
assert_match "$(drain)" "*latest retained notice*" "empty marker reports one notice"
assert_no_match "$(drain)" "*filler*" "no history dump"

# 13. an unreadable spool is a diagnostic, not silence (root reads everything,
#     so the CI runner, not this box, is where the case bites)
if [ "$(id -u)" = 0 ]; then
  ok "unreadable-spool case skipped as root"
else
  unreadable="$WORK/locked"
  mkdir -p "$unreadable"
  printf 'x\ty\n' >"$unreadable/notices.log"
  chmod 000 "$unreadable/notices.log"
  err="$(GARMIN_NOTICE_FILE="$unreadable/notices.log" GARMIN_NOTICE_MARKER="$MARKER" \
         bash "$DRAIN" 2>&1 >/dev/null)"
  chmod 644 "$unreadable/notices.log"
  assert_match "$err" "*not readable*" "unreadable spool is reported on stderr"
fi

# 14. the drain survives a missing HOME and an unwritable marker
fresh
hook "home-less alarm" >/dev/null
out="$(env -u HOME GARMIN_NOTICE_FILE="$NOTICE" GARMIN_NOTICE_MARKER="$WORK/x/seen" bash "$DRAIN")"
assert_eq "$?" 0 "drain exits 0 without HOME"
assert_match "$out" "*home-less alarm*" "notice still delivered without HOME"

# 15. the hook and the drain agree on one path
fresh
hook "shared path alarm" >/dev/null
out="$(GARMIN_NOTICE_FILE="$NOTICE" GARMIN_NOTICE_SKIP=1 GARMIN_NOTICE_MARKER="$WORK/y/seen" bash "$DRAIN")"
assert_match "$out" "*shared path alarm*" "GARMIN_NOTICE_FILE is honoured by the drain"

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" = 0 ]
