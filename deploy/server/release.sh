#!/usr/bin/env bash
# Install the uploaded code as a new release and switch the site over to it.
#
# Used by setup.sh the first time and by every later deploy. The order matters:
#   1. the new release is built beside the running one, which keeps serving;
#   2. it is started once against a COPY of the data, so a release that cannot start,
#      or whose upgrade of the tables fails, is thrown away before it touches anything;
#   3. the site stops for a few seconds, the database is copied aside, the site starts
#      on the new release;
#   4. if it does not answer, the previous release and that copy are put back together.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/common.sh"
need_root

BUNDLE="$(dirname "$HERE")"
[ -d "$BUNDLE/app" ] || die "No app folder in $BUNDLE. Run this through deploy/push.ps1."
[ -f "$HERE/requirements.lock" ] || die "requirements.lock is missing from the upload."
id "$RIDGE_USER" >/dev/null 2>&1 || die "The server has not been set up yet. Run the setup first."

stamp="$(date +%Y%m%d-%H%M%S)"
new="$APP_ROOT/releases/$stamp"
previous=""
[ -L "$APP_ROOT/current" ] && previous="$(readlink -f "$APP_ROOT/current")"

say "Building release $stamp"
install -d -m 755 "$APP_ROOT/releases" "$new"
cp -r "$BUNDLE/app" "$new/app"
cp "$HERE/requirements.lock" "$new/requirements.lock"
find "$new/app" -type d -name __pycache__ -prune -exec rm -rf {} +
python3 -m venv "$new/venv"
# Only the exact files named in the lock, checked against their hashes; nothing is compiled here.
"$new/venv/bin/pip" install --quiet --disable-pip-version-check --no-cache-dir \
  --require-hashes --only-binary=:all: -r "$new/requirements.lock"
"$new/venv/bin/python" -m compileall -q "$new/app"
chmod -R a+rX "$new"
note "Packages installed."

say "Trying the new release on a copy of the data"
trial="$(mktemp -d)"
chown "$RIDGE_USER:$RIDGE_USER" "$trial"
if [ -f "$DATA_DIR/ridge.db" ]; then
  as_ridge sqlite3 "$DATA_DIR/ridge.db" ".timeout 10000" ".backup '$trial/ridge.db'"
fi
if ! as_ridge_in "$new" env RIDGE_ENV=prod RIDGE_DATA_DIR="$trial" "$new/venv/bin/python" -c \
      "from app.application import create_app; create_app()"; then
  rm -rf "$trial" "$new"
  die "The new release does not start. Nothing on the live site was changed."
fi
rm -rf "$trial"
note "It starts, and the tables upgrade cleanly."

# The helper scripts (backup, restore, the 'ridge' command) travel with every release.
install -d -m 755 "$APP_ROOT/tools"
install -m 644 "$HERE"/*.sh "$APP_ROOT/tools/"
install -m 755 "$HERE/ridge" /usr/local/bin/ridge

say "Switching the site to release $stamp"
keep="$DATA_DIR/before-deploy"
copy=""
systemctl stop ridge 2>/dev/null || true
if [ -f "$DATA_DIR/ridge.db" ]; then
  install -d -m 770 -o "$RIDGE_USER" -g "$RIDGE_USER" "$keep"
  copy="$keep/ridge-$stamp.db"
  as_ridge sqlite3 "$DATA_DIR/ridge.db" ".timeout 10000" ".backup '$copy'"
  note "Database copied to $copy"
fi
ln -sfn "$new" "$APP_ROOT/current"

if [ -f /etc/systemd/system/ridge.service ]; then
  systemctl start ridge
  if ! wait_healthy 30; then
    echo
    journalctl -u ridge -n 40 --no-pager || true
    if [ -n "$previous" ] && [ -d "$previous" ]; then
      say "The new release did not answer. Putting the previous one back"
      systemctl stop ridge || true
      if [ -n "$copy" ]; then
        rm -f "$DATA_DIR/ridge.db-wal" "$DATA_DIR/ridge.db-shm"
        as_ridge cp "$copy" "$DATA_DIR/ridge.db"
      fi
      ln -sfn "$previous" "$APP_ROOT/current"
      systemctl start ridge
      wait_healthy 30 || die "The previous release did not come back either. See: journalctl -u ridge"
      die "The new release was not put live. The previous release and its data are back in place."
    fi
    die "The app did not start. The lines above say why."
  fi
  note "The app is answering."
fi

# Keep the last few releases and database copies; clear out older ones.
ls -1dt "$APP_ROOT"/releases/*/ 2>/dev/null | tail -n "+$((KEEP_RELEASES + 1))" | while read -r old; do
  old="${old%/}"
  [ "$old" = "$new" ] || [ "$old" = "$previous" ] || rm -rf "$old"
done
if [ -d "$keep" ]; then
  ls -1t "$keep"/ridge-*.db 2>/dev/null | tail -n +6 | xargs -r rm -f
fi

say "Release $stamp is live"
