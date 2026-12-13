#!/usr/bin/env bash
# Put a backup back in place of the live data.
#
#   sudo ridge restore /root/ridge.db
#       a database taken out of a downloaded backup zip
#   sudo ridge restore /root/ridge-2026-12-10-0330.tar.gz.age /root/backup-private-key.txt
#       a nightly backup, with the private key that opens it
#   sudo ridge restore latest /root/backup-private-key.txt
#       the newest nightly backup, fetched from the bucket
#
# The data being replaced is not deleted: it is moved to a folder beside it, named in
# the last line this prints.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/common.sh"
need_root

source_file="${1:-}"
key_file="${2:-}"
[ -n "$source_file" ] || die "Say what to restore. See the top of $HERE/restore.sh for the three forms."

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/pack"

if [ "$source_file" = "latest" ]; then
  [ -f "$ETC_DIR/rclone.conf" ] || die "Backups to Spaces are not set up on this server."
  # shellcheck disable=SC1091
  . "$ETC_DIR/backup.env"
  export RCLONE_CONFIG="$ETC_DIR/rclone.conf"
  newest="$(rclone lsf "spaces:$SPACES_BUCKET" --include 'ridge-*.tar.gz.age' --s3-no-check-bucket | sort | tail -n 1)"
  [ -n "$newest" ] || die "There are no backups in the bucket."
  say "Fetching $newest"
  rclone copyto "spaces:$SPACES_BUCKET/$newest" "$work/$newest" --s3-no-check-bucket
  source_file="$work/$newest"
fi
[ -f "$source_file" ] || die "File not found: $source_file"

say "Opening the backup"
case "$source_file" in
  *.age)
    [ -n "$key_file" ] && [ -f "$key_file" ] || die "A nightly backup needs the private key file as the second argument."
    age -d -i "$key_file" "$source_file" | tar -C "$work/pack" -xzf - \
      || die "The backup could not be opened. Is that the right key?"
    ;;
  *.tar.gz|*.tgz)
    tar -C "$work/pack" -xzf "$source_file"
    ;;
  *)
    cp "$source_file" "$work/pack/ridge.db"
    ;;
esac
[ -f "$work/pack/ridge.db" ] || die "There is no ridge.db in that backup."
verdict="$(sqlite3 "$work/pack/ridge.db" 'PRAGMA integrity_check;' 2>&1 || true)"
[ "$verdict" = "ok" ] || die "That database is damaged or is not a database: $verdict"
projects="$(sqlite3 "$work/pack/ridge.db" 'SELECT count(*) FROM projects;' 2>/dev/null || echo '?')"
expenses="$(sqlite3 "$work/pack/ridge.db" 'SELECT count(*) FROM expenses;' 2>/dev/null || echo '?')"
note "It holds $projects projects and $expenses expenses."

say "Replacing the live data"
aside="$DATA_DIR/before-restore-$(date +%Y%m%d-%H%M%S)"
systemctl stop ridge 2>/dev/null || true
# The data folder keeps the permissions the setup gave it; only the new folder is made here.
[ -d "$DATA_DIR" ] || install -d -m 2770 -o "$RIDGE_USER" -g "$RIDGE_USER" "$DATA_DIR"
install -d -m 770 -o "$RIDGE_USER" -g "$RIDGE_USER" "$aside"
for item in ridge.db ridge.db-wal ridge.db-shm; do
  [ -e "$DATA_DIR/$item" ] && mv "$DATA_DIR/$item" "$aside/"
done
install -m 660 -o "$RIDGE_USER" -g "$RIDGE_USER" "$work/pack/ridge.db" "$DATA_DIR/ridge.db"
if [ -d "$work/pack/uploads" ]; then
  [ -d "$DATA_DIR/uploads" ] && mv "$DATA_DIR/uploads" "$aside/"
  cp -r "$work/pack/uploads" "$DATA_DIR/uploads"
  chown -R "$RIDGE_USER:$RIDGE_USER" "$DATA_DIR/uploads"
  chmod -R u=rwX,g=rwX,o= "$DATA_DIR/uploads"
fi

if [ -f /etc/systemd/system/ridge.service ]; then
  systemctl start ridge
  wait_healthy 30 || die "The app did not start on the restored data. The previous data is in $aside. See: journalctl -u ridge"
fi
say "Restored. What was there before is kept in $aside"
note "Everyone has to log in again only if the password in the backup differs from today's."
