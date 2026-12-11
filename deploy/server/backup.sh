#!/usr/bin/env bash
# The nightly backup. Run by ridge-backup.service as the ridge-backup user.
#
#   1. copy the database while the app keeps running, and check the copy;
#   2. pack it with the uploaded files and encrypt the pack to the backup key
#      (the server holds only the public half, so it cannot read its own backups);
#   3. upload it to the Spaces bucket and confirm it arrived;
#   4. delete uploads older than the keep period;
#   5. leave a note for the Settings page, and ping Healthchecks.io if that is set up.
set -euo pipefail

DATA_DIR=/var/lib/ridge
ETC_DIR=/etc/ridge
export RCLONE_CONFIG="$ETC_DIR/rclone.conf"

fail() { echo "BACKUP FAILED: $*" >&2; exit 1; }

# shellcheck disable=SC1091
. "$ETC_DIR/backup.env"
[ -n "${SPACES_BUCKET:-}" ] || fail "no bucket is configured in $ETC_DIR/backup.env"
[ -s "$ETC_DIR/backup-recipient.txt" ] || fail "the backup public key is missing"
[ -f "$DATA_DIR/ridge.db" ] || fail "there is no database at $DATA_DIR/ridge.db"
recipient="$(tr -d '[:space:]' < "$ETC_DIR/backup-recipient.txt")"
keep_days="${BACKUP_KEEP_DAYS:-14}"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/pack"

sqlite3 "$DATA_DIR/ridge.db" ".timeout 20000" ".backup '$work/pack/ridge.db'"
verdict="$(sqlite3 "$work/pack/ridge.db" 'PRAGMA integrity_check;')"
[ "$verdict" = "ok" ] || fail "the copy of the database did not pass its check: $verdict"
if [ -d "$DATA_DIR/uploads" ]; then
  cp -a "$DATA_DIR/uploads" "$work/pack/uploads"
fi

name="ridge-$(date +%Y-%m-%d-%H%M).tar.gz.age"
tar -C "$work/pack" -czf - . | age -r "$recipient" -o "$work/$name"
size="$(stat -c %s "$work/$name")"

remote="spaces:$SPACES_BUCKET"
rclone copyto "$work/$name" "$remote/$name" --s3-no-check-bucket
arrived="$(rclone lsf --format s "$remote/$name" --s3-no-check-bucket | tr -d '[:space:]')"
[ "$arrived" = "$size" ] || fail "the upload did not arrive whole (sent $size bytes, bucket has ${arrived:-nothing})"

# Old copies go only after tonight's is safely there.
rclone delete "$remote" --include 'ridge-*.tar.gz.age' --min-age "${keep_days}d" --s3-no-check-bucket

printf '{"at": "%s", "file": "%s", "bytes": %s}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$size" \
  > "$DATA_DIR/backup-status.json.new"
mv "$DATA_DIR/backup-status.json.new" "$DATA_DIR/backup-status.json"

if [ -n "${BACKUP_PING_URL:-}" ]; then
  curl -fsS --max-time 10 --retry 3 -o /dev/null "$BACKUP_PING_URL" || echo "note: could not reach Healthchecks.io" >&2
fi
echo "Backup done: $name ($size bytes), kept for $keep_days days."
