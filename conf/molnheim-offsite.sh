#!/bin/sh
# Copies the panel's backups to an off-site restic repository; run as root by
# molnheim-offsite.service with the settings of /etc/molnheim-offsite.env.
set -eu
newest=$(find "$MOLNHEIM_BACKUPS" -maxdepth 1 -name 'molnheim-backup-*' -mmin -1560)
if [ -z "$newest" ]; then
    echo "No backup from the last 26 hours in $MOLNHEIM_BACKUPS: is the panel's backup running?" >&2
    exit 1
fi
# Only exclude the panel's lock and unpublished directories, not nested dotfiles.
root=${MOLNHEIM_BACKUPS%/}
restic backup --tag molnheim --exclude "$root/.lock" --exclude "$root/.molnheim-backup-*" "$root"
restic forget --tag molnheim --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune
if [ -n "${MOLNHEIM_HEARTBEAT:-}" ]; then
    curl -fsS -m 10 --retry 3 -o /dev/null "$MOLNHEIM_HEARTBEAT"
fi
