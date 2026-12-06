#!/usr/bin/env bash
# garmin-archive-backup.sh — nightly off-host backup of the Garmin local archive (carriage via the proton MCP relay, Rev 9 M9).
#
# Implements garmin-local-archive-design-final.md (Rev 7 ADOPTED) §6.1 steps
# 1-8 on the matrix-offsite rails (P9): stamp dir + SHA256SUMS + manifest,
# tar (umask 077), age encryption with the matrix recipient (decided M3),
# upload as hermes via the proton CLI to /garmin-backups, the UPLOADED
# sentinel, and the Drive-side 14 d prune with disjoint patterns. The
# steps never destroy the local stamp on failure (§6.1 step 7).
#
# Deploy (root; this repo ships the script, the box gets the cron):
#   install -o root -g root -m 0700 garmin-archive-backup.sh /usr/local/sbin/
#   install -o root -g root -m 0700 garmin-mcp-relay.py /usr/local/sbin/
#   install -o root -g root -m 0700 garmin-drive-listing.py /usr/local/sbin/
#   /etc/cron.d/garmin-archive:  47 4 * * * root /usr/local/sbin/garmin-archive-backup.sh >> /var/log/garmin-archive.log 2>&1
# One-time prerequisite: the /garmin-backups Drive folder exists
# (the script creates it on first run when missing; the matrix doc's lesson).
set -u
# Full PATH export: /etc/cron.d's minimal PATH lacks /usr/sbin (runuser) and
# /usr/local/bin (age) — inherited errata lesson (matrix doc §3.1 step 4).
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
umask 077

STORE_DIR=/home/mcp/garmin-store
STAMP_ROOT=/srv/backups/garmin
LOG=/var/log/garmin-archive.log
AGE_RECIPIENT_FILE=/etc/matrix-backup/age-recipient
RELAY_PY=/usr/local/sbin/garmin-mcp-relay.py
DRIVE_HELPER=/usr/local/sbin/garmin-drive-listing.py
KEEP_LOCAL=7
KEEP_DRIVE_DAYS=14
DATE=$(date +%F)
STAMP="$STAMP_ROOT/garmin-archive-$DATE"
TARBALL=/var/tmp/garmin-archive-$DATE.tar
AGE_FILE=/var/tmp/garmin-archive-$DATE.age

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

# The script appends to its own log so a MANUAL run lands the UPLOADED
# sentinel where the checker's grep looks for it. The cron line keeps its
# `>> $LOG 2>&1` redirect (both append to the same file; idempotent). Without
# this, a manual run prints the sentinel to the invoking terminal and it
# vanishes: the 2026-11-28 09:28 upload was real (Drive stamp verified) yet
# the 09:43 checker alarmed "sentinel missing" because the log never saw it.
exec >>"$LOG" 2>&1

log "=== garmin-archive-backup start $DATE"

if [ ! -d "$STORE_DIR" ]; then
  log "ERROR: store dir $STORE_DIR missing (is GARMIN_STORE_DIR deployed?)"
  exit 1
fi
if [ ! -r "$AGE_RECIPIENT_FILE" ]; then
  log "ERROR: age recipient file $AGE_RECIPIENT_FILE missing (matrix rails, M3)"
  exit 1
fi

# Step 2 (first half): local retention — the newest 7 stamps, pruned first
# (the matrix §3.1 shape: the retention pass lives inside the nightly script).
ls -1dt "$STAMP_ROOT"/garmin-archive-* 2>/dev/null | tail -n +"$((KEEP_LOCAL + 1))" |
while IFS= read -r old; do
  rm -rf -- "$old"
  log "pruned local stamp $old"
done

# Step 2: stamp dir = the store content (activities/, raw/, perday/, point/,
# index.db, state/). cp -a keeps the archive's own mcp:mcp ownership so a
# restore untars with it (§6.2).
rm -rf -- "$STAMP"
mkdir -p "$STAMP_ROOT" "$STAMP"
if ! cp -a "$STORE_DIR/." "$STAMP/"; then
  log "ERROR: stamp copy from $STORE_DIR failed"
  rm -rf -- "$STAMP"
  exit 1
fi

# Step 3: per-file SHA256SUMS + manifest.txt.
cd "$STAMP" || exit 1
find . -type f ! -name SHA256SUMS ! -name manifest.txt -print0 | LC_ALL=C sort -z |
  xargs -0 sha256sum > SHA256SUMS || { log "ERROR: sha256sum failed"; exit 1; }
ACTIVITY_COUNT=$(find activities -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l)
SCHEMA=$(python3 -c 'import json,sys
try:
    print(json.load(open(sys.argv[1])).get("schema_version", "unknown"))
except Exception:
    print("unknown")' "$STORE_DIR/state/sync-state.json" 2>/dev/null || echo unknown)
cat > manifest.txt <<MANIFEST
stamp_type: garmin-archive
date: $DATE
source_host: $(hostname)
store_dir: $STORE_DIR
activity_count: $ACTIVITY_COUNT
schema_version: $SCHEMA
created_utc: $(date -u +%Y-%m-%dT%H:%M:%SZ)
MANIFEST

# Step 4: tar (umask 077 already set) -> age encrypt with the matrix
# recipient (decided M3) -> shred the plaintext tar.
if ! tar -C "$STAMP" -cf "$TARBALL" .; then
  log "ERROR: tar failed"
  exit 1
fi
AGE_RECIPIENT=$(cat "$AGE_RECIPIENT_FILE")
if [ -z "$AGE_RECIPIENT" ]; then
  log "ERROR: age recipient file is empty"
  shred -u "$TARBALL" 2>/dev/null || rm -f -- "$TARBALL"
  exit 1
fi
if ! age -r "$AGE_RECIPIENT" -o "$AGE_FILE" "$TARBALL"; then
  log "ERROR: age encrypt failed"
  shred -u "$TARBALL" 2>/dev/null || rm -f -- "$TARBALL"
  exit 1
fi
shred -u "$TARBALL" 2>/dev/null || rm -f -- "$TARBALL"

# Step 5: upload through the proton MCP relay (design Rev 9 M9). The
# hermes-side proton CLI was offboarded 2026-11-05; the artifact is staged
# root-owned 0644 into the shared spool (mounted into the proton container)
# and the upload runs as a loopback tools/call. The bearer is read from the
# proton env file as root and exported for the relay helper; it is never
# echoed. The /garmin-backups folder is a one-time manual create (the MCP
# exposes no folder-create verb); a missing folder fails loudly here and
# the 09:43 checker alarms on the missing sentinel.
if [ ! -x "$RELAY_PY" ]; then
  log "ERROR: relay helper $RELAY_PY missing (deploy/ install step)"
  rm -f -- "$AGE_FILE"
  exit 1
fi
MCP_RELAY_BEARER="$(grep -E '^MCP_BEARER=' /home/mcp/env/proton.env 2>/dev/null | tail -1 | cut -d= -f2-)"
if [ -z "$MCP_RELAY_BEARER" ]; then
  log "ERROR: MCP_BEARER missing from /home/mcp/env/proton.env"
  rm -f -- "$AGE_FILE"
  exit 1
fi
export MCP_RELAY_BEARER
STAGE="/srv/mcp_files/send/garmin-archive-$DATE.age"
EXPECTED_SIZE=$(stat -c %s "$AGE_FILE")
install -m 0644 "$AGE_FILE" "$STAGE" \
  || { log "ERROR: spool stage failed"; rm -f -- "$AGE_FILE"; exit 1; }
# Ask the folder whether today's stamp is already there. A failed upload is
# not proof that nothing landed (the failure can come after the bytes were
# committed), and a failed attempt also leaves a server-side DRAFT revision,
# so a blind retry answers HTTP 409 "Draft revision already exists" and can
# never succeed. Checking the folder first turns that case into a success and
# keeps the one retry for a transfer that really did not land.
offhost_present() {  # sets PRESENT_DETAIL; 0 when the stamp is off-host
  local listing
  listing="$(mktemp /tmp/garmin-present.XXXXXX)" || {
    PRESENT_DETAIL="cannot create a temp file"; return 1; }
  if ! python3 "$RELAY_PY" '{"action":"list","params":{"dir":"/garmin-backups","limit":0}}' \
       >"$listing" 2>/dev/null; then
    PRESENT_DETAIL="the folder listing failed"
    rm -f "$listing"
    return 1
  fi
  if PRESENT_DETAIL="$(python3 "$DRIVE_HELPER" present "$listing" \
       "garmin-archive-$DATE.age" "$EXPECTED_SIZE" 2>&1)"; then
    rm -f "$listing"
    return 0
  fi
  rm -f "$listing"
  return 1
}

UPLOAD_ARGS="$(printf '{"action":"upload","params":{"path":"%s","dir":"/garmin-backups","if_exists":"replace"},"confirm":true}' "$STAGE")"
# Verify through the shared helper (one implementation with the checker and
# the prune) and retry once. Judging the envelope here by hand is what hid
# the 2026-12-02/04/05 failures: the old walker skipped a gated preview
# envelope together with its children and logged "MISMATCH name=None
# size=None", so the payload that explained the failure never reached the
# log. The helper names the real fault (failed call, gated preview, wrong
# object) and the reason is logged with the payload snippet either way.
RETRY_SLEEP="${GARMIN_UPLOAD_RETRY_SLEEP:-60}"
ATTEMPT=1
VERIFIED=0
while [ "$ATTEMPT" -le 2 ]; do
  UP_OUT="$(python3 "$RELAY_PY" "$UPLOAD_ARGS" 2>&1)"
  UP_RC=$?
  if [ "$UP_RC" -ne 0 ]; then
    log "ERROR: proton upload failed via relay (attempt $ATTEMPT/2; rc $UP_RC): ${UP_OUT:0:300}"
  else
    UP_TMP="$(mktemp /tmp/garmin-upload.XXXXXX)" || UP_TMP=""
    if [ -n "$UP_TMP" ] && printf '%s\n' "$UP_OUT" >"$UP_TMP" \
       && VERIFY_ERR="$(python3 "$DRIVE_HELPER" verify-upload "$UP_TMP" \
            "garmin-archive-$DATE.age" "$EXPECTED_SIZE" 2>&1)"; then
      VERIFIED=1
      [ -n "$UP_TMP" ] && rm -f "$UP_TMP"
      break
    fi
    log "ERROR: upload not verified (attempt $ATTEMPT/2): ${VERIFY_ERR:-could not read the relay output} (relay: ${UP_OUT:0:300})"
    [ -n "$UP_TMP" ] && rm -f "$UP_TMP"
  fi
  if offhost_present; then
    VERIFIED=1
    log "upload was not confirmed but the stamp is already off-host: $PRESENT_DETAIL (treating it as uploaded)"
    break
  fi
  ATTEMPT=$((ATTEMPT + 1))
  if [ "$ATTEMPT" -le 2 ]; then
    log "retrying the upload in ${RETRY_SLEEP}s"
    sleep "$RETRY_SLEEP"
  fi
done
if [ "$VERIFIED" != 1 ]; then
  # §6.1 step 7: the local stamp survives; the missing UPLOADED line for
  # today is exactly what the 09:43 checker alarms on.
  log "ERROR: giving up on the upload (local stamp kept: $STAMP)"
  case "$UP_OUT" in
    *"Draft revision already exists"*)
      # The failed attempt left a draft revision bound to the target link, so
      # no repeat upload can succeed until Proton clears it (observed
      # 2026-12-06: attempt 1 died mid-transfer, attempt 2 got HTTP 409 2500).
      # Re-running later is the safe move; the local stamp is intact.
      log "note: a draft revision is stuck on the target; re-run the pipeline later rather than retrying in place" ;;
  esac
  rm -f -- "$STAGE" "$AGE_FILE"
  exit 1
fi
rm -f -- "$STAGE" "$AGE_FILE"
log "UPLOADED garmin-archive-$DATE"

# Step 6: Drive-side prune through the relay (Rev 9 M9). Retention 14 d
# (decided M1/OD-5); the CLI's pattern+age delete has no MCP equivalent, so
# the script composes it: one relay list, a client-side filter that parses
# the stamp date out of each garmin-archive-<date>.age name, then one gated
# trash per batch with confirm=true as the script's standing operator
# approval (recorded in the design). A failing prune never blocks anything:
# the checker's retention assertion (Rev 9) alarms on drift.
PRUNE_REFS=""
PRUNE_LISTED=0
PRUNE_LIST="$(mktemp /tmp/garmin-drive-prune.XXXXXX)" || PRUNE_LIST=""
# limit 0 asks for the WHOLE folder: a truncated page would hide the oldest
# stamps from the prune (and, on a very old folder, from the checker).
if [ -n "$PRUNE_LIST" ] \
   && python3 "$RELAY_PY" '{"action":"list","params":{"dir":"/garmin-backups","limit":0}}' >"$PRUNE_LIST" 2>>"$LOG" \
   && PRUNE_REFS="$(python3 "$DRIVE_HELPER" prune-refs "$PRUNE_LIST" --keep-days "$KEEP_DRIVE_DAYS" 2>>"$LOG")"; then
  PRUNE_LISTED=1
else
  # A prune that cannot read the listing is not "nothing to prune": the
  # checker's retention assertion (Rev 9) is what alarms on the drift.
  log "WARN: drive prune listing failed (retention drift falls to the checker)"
  PRUNE_REFS=""
fi
[ -n "$PRUNE_LIST" ] && rm -f "$PRUNE_LIST"
if [ "$PRUNE_LISTED" = 1 ]; then
  if [ -n "$PRUNE_REFS" ] && [ "$PRUNE_REFS" != "[]" ]; then
    TRASH_OUT="$(python3 "$RELAY_PY" \
      "$(printf '{"action":"trash","params":{"refs":%s},"confirm":true}' "$PRUNE_REFS")" 2>>"$LOG")"
    TRASH_RC=$?
    # The relay returns rc 0 for ANY structuredContent, including a failed
    # call ({"success": false, "exit_code": 1, "meaning": "not found"}), so
    # the log line alone would report a prune that never happened.
    TRASH_TMP="$(mktemp /tmp/garmin-drive-trash.XXXXXX)" || TRASH_TMP=""
    if [ "$TRASH_RC" -eq 0 ] && [ -n "$TRASH_TMP" ] \
       && printf '%s\n' "$TRASH_OUT" >"$TRASH_TMP" \
       && python3 "$DRIVE_HELPER" check "$TRASH_TMP" 2>>"$LOG"; then
      log "drive prune: trashed older-than-14d stamps (out: ${TRASH_OUT:0:120})"
    else
      log "WARN: drive prune trash failed (relay rc $TRASH_RC; the checker retention assertion catches the drift)"
    fi
    [ -n "$TRASH_TMP" ] && rm -f "$TRASH_TMP"
  else
    log "drive prune: nothing older than 14 d"
  fi
fi

log "=== garmin-archive-backup done $DATE"
