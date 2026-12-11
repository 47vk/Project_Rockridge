#!/usr/bin/env bash
# Shared by the Ridge server scripts. Sourced by them, never run on its own.

RIDGE_USER=ridge
BACKUP_USER=ridge-backup
APP_ROOT=/opt/ridge
DATA_DIR=/var/lib/ridge
ETC_DIR=/etc/ridge
SOCKET=/run/ridge/ridge.sock
DEVICES_DIR=/etc/caddy/ridge-devices
KEEP_RELEASES=3

say()  { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
warn() { printf '    WARNING: %s\n' "$*" >&2; }
die()  { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }

need_root() { [ "$(id -u)" -eq 0 ] || die "Run this as root (sudo)."; }

# Run a command as the app's own user, from the given folder, with a clean environment,
# creating files that the app's user and group can read and write and nobody else can.
as_ridge_in() {
  local dir="$1"
  shift
  runuser -u "$RIDGE_USER" -- env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    sh -c 'umask 007; cd "$0" && exec "$@"' "$dir" "$@"
}
as_ridge() { as_ridge_in / "$@"; }

# True when the app answers on its socket.
healthy() { curl -fsS --max-time 5 --unix-socket "$SOCKET" http://ridge/healthz >/dev/null 2>&1; }

wait_healthy() {
  local tries="${1:-30}"
  while [ "$tries" -gt 0 ]; do
    healthy && return 0
    sleep 1
    tries=$((tries - 1))
  done
  return 1
}

# Read NAME=value lines from a settings file into shell variables of the same name.
# The file is read as text, never run, so a secret may hold any character.
SETTING_NAMES="DOMAIN SERVER ACME_EMAIL SSH_FROM TIMEZONE SPACES_BUCKET SPACES_REGION SPACES_KEY SPACES_SECRET BACKUP_KEEP_DAYS HEARTBEAT_URL BACKUP_PING_URL"

load_settings() {
  local file="$1" line key value name
  [ -f "$file" ] || die "Settings file not found: $file"
  for name in $SETTING_NAMES; do printf -v "$name" '%s' ''; done
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*(#.*)?$ ]] && continue
    [[ "$line" =~ ^[[:space:]]*([A-Z][A-Z0-9_]*)[[:space:]]*=(.*)$ ]] \
      || die "Cannot read this line of $(basename "$file"): $line"
    key="${BASH_REMATCH[1]}"
    value="${BASH_REMATCH[2]}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    if [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]]; then value="${BASH_REMATCH[1]}"; fi
    case " $SETTING_NAMES " in
      *" $key "*) printf -v "$key" '%s' "$value" ;;
      *) die "Unknown setting $key in $(basename "$file")" ;;
    esac
  done < "$file"
  TIMEZONE="${TIMEZONE:-America/Toronto}"
  SSH_FROM="${SSH_FROM:-any}"
  SPACES_REGION="${SPACES_REGION:-nyc3}"
  BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
}
