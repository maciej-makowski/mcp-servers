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
# The checker runs with `umask 077`, so every mode here is set explicitly: a
# 0700 spool or a 0600 spool file would make the unprivileged drain blind, and
# the alarm would go nowhere with no diagnostic.
#
# Environment:
#   GARMIN_NOTICE_DIR   spool directory (default /var/lib/garmin-archive)
#   GARMIN_NOTICE_FILE  full spool path (overrides the directory)
#
# Deploy (root):
#   install -d -o root -g root -m 0755 /var/lib/garmin-archive
#   install -o root -g root -m 0755 garmin-archive-notify.sh \
#     /etc/garmin-archive/notify.sh
set -u

SPOOL_DIR="${GARMIN_NOTICE_DIR:-/var/lib/garmin-archive}"
NOTICE="${GARMIN_NOTICE_FILE:-$SPOOL_DIR/notices.log}"
KEEP_LINES=200

message="${*:-garmin archive checker alarm (no message given)}"
# One line per notice: embedded newlines and tabs would break the
# line-per-notice shape both the trim and the drain rely on.
flat="$(printf '%s' "$message" | tr '\n\r\t' '   ')"
stamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

fail() {  # fail <what>
  printf 'notify: %s (alarm still recorded in the caller log)\n' "$1" >&2
  exit 0
}

install -d -m 0755 "$SPOOL_DIR" 2>/dev/null || fail "cannot create $SPOOL_DIR"

append_notice() {
  printf '%s\t%s\n' "$stamp" "$flat" >>"$NOTICE" || return 1
  chmod 0644 "$NOTICE" 2>/dev/null || return 1
  # Bound the spool: a checker failing every day for months must not grow an
  # unbounded file. The temp file is chmod'ed before the rename, because it
  # inherits the caller's umask and would otherwise land 0600.
  lines="$(wc -l <"$NOTICE" 2>/dev/null)" || return 1
  case "$lines" in '' | *[!0-9]*) lines=0 ;; esac
  if [ "$lines" -gt "$KEEP_LINES" ]; then
    tail -n "$KEEP_LINES" "$NOTICE" >"$NOTICE.tmp" 2>/dev/null &&
      chmod 0644 "$NOTICE.tmp" 2>/dev/null &&
      mv -f "$NOTICE.tmp" "$NOTICE" 2>/dev/null || {
        rm -f "$NOTICE.tmp" 2>/dev/null
        return 1
      }
  fi
  return 0
}

# The append and the trim hold a lock so a manual checker run overlapping the
# 09:43 cron cannot lose a notice to the rename.
if command -v flock >/dev/null 2>&1; then
  (flock 9 && append_notice) 9>"$SPOOL_DIR/notices.lock" || fail "cannot lock $SPOOL_DIR/notices.lock"
else
  append_notice || fail "cannot append to $NOTICE"
fi

printf 'queued notice: %s\n' "$message"
exit 0
