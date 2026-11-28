#!/usr/bin/env bash
# garmin-notify-drain.sh — prints garmin archive notices that have not been
# delivered yet, and nothing at all when there are none.
#
# Runs as a Hermes no-agent cron job (~/.hermes/scripts/), so its stdout is
# what gets delivered to Maciek's chat: silence means no news, and an empty
# run must print nothing rather than a reassuring "0 notices".
#
# The spool is written by root (garmin-archive-notify.sh); this reader never
# writes there. It remembers how many lines it has already delivered in a
# marker file it owns under ~/.hermes/state/.
#
#   first run            -> the newest notice only (no history dump)
#   nothing new          -> no output, exit 0
#   spool truncated      -> marker resets, newest line is reported
#
# Deploy (as the hermes user):
#   install -m 0755 garmin-notify-drain.sh ~/.hermes/scripts/
set -u

NOTICE="${GARMIN_NOTICE_FILE:-/var/lib/garmin-archive/notices.log}"
STATE="${GARMIN_NOTICE_MARKER:-$HOME/.hermes/state/garmin-notices.seen}"

[ -r "$NOTICE" ] || exit 0

total="$(wc -l <"$NOTICE" 2>/dev/null | tr -d ' ')"
case "$total" in '' | *[!0-9]*) exit 0 ;; esac
[ "$total" -eq 0 ] && exit 0

print_notices() {  # print_notices <count>
  printf 'Garmin archive alert (%s new):\n' "$1"
  tail -n "$1" "$NOTICE" | sed -e 's/^/  /'
}

if [ ! -r "$STATE" ]; then
  # Nothing delivered before: report the newest notice only, and start from
  # here so a fresh install never replays months of history.
  print_notices 1
  mkdir -p "$(dirname "$STATE")" 2>/dev/null || exit 0
  printf '%s\n' "$total" >"$STATE" 2>/dev/null
  exit 0
fi

seen="$(tr -d ' \n' <"$STATE" 2>/dev/null)"
case "$seen" in '' | *[!0-9]*) seen=0 ;; esac
if [ "$seen" -gt "$total" ]; then
  # the spool was trimmed under us: the marker is meaningless, report the
  # newest line rather than the whole retained tail
  print_notices 1
  mkdir -p "$(dirname "$STATE")" 2>/dev/null || exit 0
  printf '%s\n' "$total" >"$STATE" 2>/dev/null
  exit 0
fi

new=$((total - seen))
[ "$new" -le 0 ] && exit 0

print_notices "$new"
mkdir -p "$(dirname "$STATE")" 2>/dev/null || exit 0
printf '%s\n' "$total" >"$STATE" 2>/dev/null
exit 0
