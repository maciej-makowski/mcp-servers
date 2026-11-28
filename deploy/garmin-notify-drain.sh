#!/usr/bin/env bash
# garmin-notify-drain.sh — prints garmin archive notices that have not been
# delivered yet, and nothing at all when there are none.
#
# Runs as a Hermes no-agent cron job (~/.hermes/scripts/), so its stdout is
# what gets delivered to Maciek's chat: silence means no news, and an empty
# run must print nothing rather than a reassuring "0 notices".
#
# The spool is written by root (garmin-archive-notify.sh); this reader never
# writes there. It remembers the last line it DELIVERED, by text, in a marker
# file it owns under ~/.hermes/state/. A line count would break as soon as the
# writer trims the spool at its cap: the count stops moving, and every later
# alarm is never delivered.
#
#   first run               -> the newest retained notice, labelled as such
#   nothing new             -> no output, exit 0
#   marker line trimmed off -> the newest retained notice again, labelled
#   marker unwritable       -> the notice is printed and the failure is loud
#   spool unreadable        -> one diagnostic line on stderr, exit 0
#
# Environment:
#   GARMIN_NOTICE_FILE    full spool path (wins)
#   GARMIN_NOTICE_DIR     spool directory (default /var/lib/garmin-archive)
#   GARMIN_NOTICE_MARKER  marker file (default ~/.hermes/state/garmin-notices.seen)
#
# Deploy (as the hermes user):
#   install -m 0755 garmin-notify-drain.sh ~/.hermes/scripts/
set -u
set -o pipefail

NOTICE="${GARMIN_NOTICE_FILE:-${GARMIN_NOTICE_DIR:-/var/lib/garmin-archive}/notices.log}"
STATE="${GARMIN_NOTICE_MARKER:-${HOME:-/home/hermes}/.hermes/state/garmin-notices.seen}"

[ -e "$NOTICE" ] || exit 0
if [ ! -r "$NOTICE" ]; then
  printf 'garmin-notify-drain: %s exists but is not readable by %s\n' \
    "$NOTICE" "$(id -un 2>/dev/null || printf 'this user')" >&2
  exit 0
fi

# One snapshot read: the whole decision (which lines are new, what the marker
# becomes) comes from the same bytes, so a concurrent trim or append cannot
# make the printed lines and the marker disagree.
snapshot="$(cat -- "$NOTICE" 2>/dev/null)" || exit 0
[ -n "$snapshot" ] || exit 0

marker=""
if [ -r "$STATE" ]; then
  marker="$(head -n 1 -- "$STATE" 2>/dev/null)"
fi

# first<TS>total: first is the first undelivered line, 0 when the marker is
# absent or no longer present.
map="$(printf '%s\n' "$snapshot" | MARKER="$marker" awk '
  { line[NR] = $0 }
  END {
    start = 0
    if (ENVIRON["MARKER"] != "") {
      for (i = 1; i <= NR; i++) if (line[i] == ENVIRON["MARKER"]) start = i + 1
    }
    printf "%d\t%d\n", start, NR
  }')" || exit 0
first="$(printf '%s' "$map" | cut -f1)"
total="$(printf '%s' "$map" | cut -f2)"
case "$first$total" in '' | *[!0-9]*) exit 0 ;; esac

label=""
if [ "$first" -eq 0 ]; then
  first="$total"
  label="latest retained notice"
elif [ "$first" -le "$total" ]; then
  label="$((total - first + 1)) new"
fi
[ -n "$label" ] || exit 0

if ! printed="$(printf '%s\n' "$snapshot" | tail -n +"$first" | sed -e 's/^/  /')"; then
  printf 'garmin-notify-drain: could not print notices\n' >&2
  exit 0
fi
printf 'Garmin archive alert (%s):\n%s\n' "$label" "$printed"

delivered="$(printf '%s\n' "$snapshot" | tail -n 1)"
mkdir -p "$(dirname "$STATE")" 2>/dev/null ||
  printf 'garmin-notify-drain: cannot create %s\n' "$(dirname "$STATE")" >&2
printf '%s\n' "$delivered" >"$STATE" 2>/dev/null ||
  printf 'garmin-notify-drain: cannot write marker %s (this notice repeats)\n' "$STATE" >&2
exit 0
