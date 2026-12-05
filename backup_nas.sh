#!/usr/bin/env bash
# Back up results to the NAS (Unraid share reactor-backup, mounted at /mnt/reactor-backup via
# fstab + systemd automount).  Host script - NOT through run_openmc.sh.
#
#   ./backup_nas.sh            # local runs/ results/ logs/ queue/ + cloud bucket jobs/
#   ./backup_nas.sh --no-cloud # local only
#
# Layout on the share:  <host>/prism-fuel-cycle/{runs,results,logs,queue}
#                       cloud/<bucket>/jobs/<id>/...   (via ~/.cache/prism-backup; in-progress cloud runs; finished ones
#                                                       are also in runs/ once jobq copies them home)
# Nothing is ever deleted on the NAS (no --delete), so a run removed here stays backed up.
# Status goes to logs/backup_status.json (shown on the dashboard); output to logs/backup_nas.log.
# Nightly: deploy/prism-backup.{service,timer}.
set -uo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"
SHARE="${BACKUP_SHARE:-/mnt/reactor-backup}"
BUCKET="gs://prism-reactor-testing-runs"
GCLOUD="$(command -v gcloud || echo "$HOME/google-cloud-sdk/bin/gcloud")"
DEST="$SHARE/$(hostname -s)/prism-fuel-cycle"
STATUS="$ROOT/logs/backup_status.json"
CLOUD=1
[ "${1:-}" = "--no-cloud" ] && CLOUD=0

start=$(date +%s)
echo "===== backup $(date -Is) -> $DEST"
status() {   # status <ok|failed> <message>
  printf '{"time": "%s", "state": "%s", "message": "%s", "seconds": %d, "dest": "%s", "local_rc": %s, "cloud_rc": %s}\n' \
    "$(date -Is)" "$1" "$2" $(( $(date +%s) - start )) "$DEST" "${lrc:-null}" "${crc:-null}" > "$STATUS"
}

# ls triggers the automount; then make sure it really is the share, not the empty mountpoint
ls "$SHARE" >/dev/null 2>&1
if [ "$(stat -f -c %T "$SHARE" 2>/dev/null)" != "smb2" ] && [ "$(stat -f -c %T "$SHARE" 2>/dev/null)" != "cifs" ]; then
  echo "share not mounted at $SHARE"; status failed "share not mounted"; exit 2
fi
mkdir -p "$DEST" || { status failed "cannot create $DEST"; exit 2; }

# -rt: CIFS can't hold owner/perms; --modify-window copes with SMB timestamp rounding.
# Files written by containers are root-owned but world-readable; rc 23/24 = some files
# unreadable / vanished mid-run (a job writing), which the next run picks up.
rsync -rt --modify-window=2 --partial --stats \
  --exclude '*.tmp' --exclude '.lock' \
  runs results logs queue "$DEST/"
lrc=$?
echo "local rsync exit $lrc"

if [ $CLOUD = 1 ]; then
  # gcloud downloads to <file>_.gstmp and renames, which fails on the SMB share (ENOENT), so
  # mirror the bucket into a local cache first (only changed objects download), then rsync that.
  CACHE="${BACKUP_CLOUD_CACHE:-$HOME/.cache/prism-backup}/${BUCKET#gs://}/jobs"
  mkdir -p "$CACHE" "$SHARE/cloud/${BUCKET#gs://}/jobs"
  "$GCLOUD" --quiet storage rsync -r --no-user-output-enabled "$BUCKET/jobs" "$CACHE"
  crc=$?
  [ $crc = 0 ] && { rsync -rt --modify-window=2 --partial "$CACHE/" "$SHARE/cloud/${BUCKET#gs://}/jobs/"; crc=$?; }
  echo "cloud sync exit $crc"
fi

if { [ $lrc = 0 ] || [ $lrc = 23 ] || [ $lrc = 24 ]; } && [ "${crc:-0}" = 0 ]; then
  status ok "$( [ $lrc = 0 ] || echo 'some files skipped (in use); ' )done"
  echo "===== ok in $(( $(date +%s) - start )) s"
else
  status failed "rsync exit local=$lrc cloud=${crc:-n/a}"
  echo "===== FAILED"; exit 1
fi
