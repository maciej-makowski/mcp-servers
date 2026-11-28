#!/usr/bin/env bash
# garmin-archive-notify.sh — the checker's alarm hook.
#
#   garmin-archive-notify.sh "<message>"
#
# garmin-archive-check.sh calls this at /etc/garmin-archive/notify.sh when an
# assertion fails. It queues the message in a spool file and exits 0 on every
# path: a notification must never change the checker's verdict or its exit
# code (the caller already wrote the status file and logged the alarm).
#
# The spool is drained by garmin-notify-drain.sh, which a Hermes cron job runs
# so the message reaches Maciek in the chat. Until that job exists the notice
# is still on disk, greppable, and the checker's log lines remain authoritative.
#
# Environment:
#   GARMIN_NOTICE_DIR  spool directory (default /var/lib/garmin-archive)
#
# Deploy (root):
#   install -o root -g root -m 0755 garmin-archive-notify.sh \
#     /etc/garmin-archive/notify.sh
set -u

SPOOL_DIR="${GARMIN_NOTICE_DIR:-/var/lib/garmin-archive}"
NOTICE="$SPOOL_DIR/notices.log"
KEEP_LINES=200

message="${*:-garmin archive checker alarm (no message given)}"
printf 'queued notice: %s\n' "$message"

mkdir -p "$SPOOL_DIR" 2>/dev/null || {
  printf 'notify: cannot create %s (notice only in the caller log)\n' "$SPOOL_DIR" >&2
  exit 0
}

stamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
# One line per notice: tabs and newlines inside the message would break the
# line-per-notice shape the drain relies on.
flat="$(printf '%s' "$message" | tr '\n\r\t' '   ')"
if ! printf '%s\t%s\n' "$stamp" "$flat" >>"$NOTICE"; then
  printf 'notify: cannot append to %s\n' "$NOTICE" >&2
  exit 0
fi
chmod 0644 "$NOTICE" 2>/dev/null || true

# Bound the spool: a checker that fails every day for months must not grow an
# unbounded file. The drain reads whole lines and tolerates the rename.
lines="$(wc -l <"$NOTICE" 2>/dev/null || printf '0')"
case "$lines" in '' | *[!0-9]*) lines=0 ;; esac
if [ "$lines" -gt "$KEEP_LINES" ]; then
  tail -n "$KEEP_LINES" "$NOTICE" >"$NOTICE.tmp" 2>/dev/null &&
    mv -f "$NOTICE.tmp" "$NOTICE" 2>/dev/null || rm -f "$NOTICE.tmp" 2>/dev/null
fi

exit 0
