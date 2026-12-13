#!/usr/bin/env bash
# Set up a fresh Ubuntu 24.04 droplet to run Ridge Finance.
#
# Run through deploy\push.ps1 setup, which uploads everything this needs. It is safe to
# run again: every step checks what is already there, so it is also how a changed
# setting in deploy/settings.conf reaches the server.
#
# What it does, in order:
#    1. installs the system packages, all from Ubuntu's and Caddy's own repositories;
#    2. turns on the firewall (web traffic and SSH only) and automatic security updates;
#    3. creates the two unprivileged users and the folders the app uses;
#    4. installs the app as a service that restarts itself;
#    5. sets up Caddy: HTTPS for your address, open only to the allowed devices;
#    6. sets up the nightly backup and the heartbeat, when they are filled in.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/common.sh"
need_root
# No questions on screen while packages install, and wait rather than fail if the
# server's own first-boot update is still running.
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
apt_get() { apt-get -o DPkg::Lock::Timeout=600 -y -qq "$@"; }

BUNDLE="$(dirname "$HERE")"
load_settings "$BUNDLE/settings.conf"

# ---------- checks before anything is changed ----------

[ -n "$DOMAIN" ] || die "DOMAIN is empty in deploy/settings.conf."
[[ "$DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ && "$DOMAIN" == *.* ]] \
  || die "DOMAIN should be a plain address such as books.example.ca, without https:// or a slash."
[ "$DOMAIN" != "books.example.ca" ] || die "DOMAIN in deploy/settings.conf is still the example. Put your own address there."
[[ "$BACKUP_KEEP_DAYS" =~ ^[0-9]+$ && "$BACKUP_KEEP_DAYS" -ge 1 ]] || die "BACKUP_KEEP_DAYS must be a number of days."
[ -f "/usr/share/zoneinfo/$TIMEZONE" ] || die "TIMEZONE '$TIMEZONE' is not a timezone this server knows."
if [ -n "$ACME_EMAIL" ]; then
  [[ "$ACME_EMAIL" =~ ^[^[:space:]@{}]+@[^[:space:]@{}]+$ ]] || die "ACME_EMAIL does not look like an email address."
fi
if [ "$SSH_FROM" != "any" ]; then
  [[ "$SSH_FROM" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || die "SSH_FROM must be 'any' or one IPv4 address."
  here_from="${SSH_CONNECTION%% *}"
  if [ -n "$here_from" ] && [ "$here_from" != "$SSH_FROM" ] && [ "${ALLOW_SSH_LOCKOUT:-}" != "yes" ]; then
    die "SSH_FROM is $SSH_FROM but you are connected from $here_from. Going on would lock you out of SSH. Correct SSH_FROM in deploy/settings.conf."
  fi
fi
[ -f "$BUNDLE/devices/ca.crt" ] || die "No device certificates were uploaded. On the laptop run: deploy\\device-cert.ps1 new \"Office laptop\""
if [ -n "$SPACES_BUCKET" ]; then
  [ -n "$SPACES_KEY" ] && [ -n "$SPACES_SECRET" ] || die "SPACES_BUCKET is set, so SPACES_KEY and SPACES_SECRET are needed too."
fi
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || warn "This was written for Ubuntu 24.04; this server reports ${PRETTY_NAME:-something else}."

# ---------- 1. packages ----------

say "Installing system packages"
apt_get update
apt_get install \
  python3 python3-venv sqlite3 openssl curl ca-certificates gnupg \
  debian-keyring debian-archive-keyring apt-transport-https \
  ufw fail2ban unattended-upgrades age rclone fonts-texgyre >/dev/null
note "Python $(python3 --version | cut -d' ' -f2), SQLite $(sqlite3 --version | cut -d' ' -f1)"

if ! command -v caddy >/dev/null 2>&1 || [ ! -f /etc/apt/sources.list.d/caddy-stable.list ]; then
  say "Adding Caddy's own package repository"
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
    > /etc/apt/sources.list.d/caddy-stable.list
  chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
  apt_get update
  apt_get install caddy >/dev/null
fi
note "$(caddy version | cut -d' ' -f1 | sed 's/^/Caddy /')"

# ---------- 2. clock, firewall, SSH, updates ----------

say "Setting the clock to $TIMEZONE"
timedatectl set-timezone "$TIMEZONE"

say "Turning on the firewall"
ufw --force reset >/dev/null
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
if [ "$SSH_FROM" = "any" ]; then
  ufw allow 22/tcp >/dev/null
  note "Open: web (80, 443) and SSH (22). SSH takes keys only, and fail2ban bans repeated failures."
else
  ufw allow from "$SSH_FROM" to any port 22 proto tcp >/dev/null
  note "Open: web (80, 443), and SSH (22) from $SSH_FROM only."
fi
ufw --force enable >/dev/null
rm -f /etc/ufw/*.rules.2* 2>/dev/null || true   # the copies 'reset' leaves behind

if [ -s /root/.ssh/authorized_keys ]; then
  say "SSH: keys only, no passwords"
  cat > /etc/ssh/sshd_config.d/00-ridge.conf <<'EOF'
# Ridge Finance: log in with an SSH key only.
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
EOF
  if sshd -t; then
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
  else
    rm -f /etc/ssh/sshd_config.d/00-ridge.conf
    warn "The SSH change was not accepted and has been undone."
  fi
else
  warn "No SSH key is installed for root, so password login is left as it is. Add a key and run the setup again."
fi
systemctl enable --now fail2ban >/dev/null 2>&1 || warn "fail2ban did not start."

say "Automatic security updates"
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
# Caddy comes from its own repository, which the automatic updates do not cover unless
# told to. The repository's name is read from apt rather than assumed.
caddy_origin="$(apt-cache policy 2>/dev/null | sed -n 's/.*release .*o=\(cloudsmith\/caddy\/[^,]*\).*/\1/p' | sort -u | sed -n '1p')" || true
{
  echo '// Ridge Finance: restart at 4 AM when an update needs it, and keep Caddy updated too.'
  echo 'Unattended-Upgrade::Automatic-Reboot "true";'
  echo 'Unattended-Upgrade::Automatic-Reboot-Time "04:00";'
  if [ -n "$caddy_origin" ]; then
    echo 'Unattended-Upgrade::Origins-Pattern {'
    echo "        \"origin=$caddy_origin\";"
    echo '};'
  fi
} > /etc/apt/apt.conf.d/52ridge-unattended-upgrades
systemctl enable --now unattended-upgrades >/dev/null 2>&1 || true
note "Security updates install daily; the server restarts itself at 4 AM when one needs it."
[ -n "$caddy_origin" ] || warn "Could not tell apt to update Caddy automatically. Update it by hand now and then: apt upgrade caddy"

# ---------- 3. users and folders ----------

say "Creating the app's users and folders"
id "$RIDGE_USER" >/dev/null 2>&1 \
  || useradd --system --user-group --home-dir "$DATA_DIR" --no-create-home --shell /usr/sbin/nologin "$RIDGE_USER"
id "$BACKUP_USER" >/dev/null 2>&1 \
  || useradd --system --user-group --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin "$BACKUP_USER"
usermod -a -G "$RIDGE_USER" "$BACKUP_USER"

install -d -m 755 "$APP_ROOT" "$APP_ROOT/releases" "$APP_ROOT/tools" "$ETC_DIR"
# The data: the app's user and group only. New files inherit the group (the 2 in 2770).
install -d -m 2770 -o "$RIDGE_USER" -g "$RIDGE_USER" "$DATA_DIR"
install -m 644 "$HERE/ridge-tmpfiles.conf" /etc/tmpfiles.d/ridge.conf
systemd-tmpfiles --create /etc/tmpfiles.d/ridge.conf

cat > "$ETC_DIR/ridge.env" <<EOF
# Ridge Finance: how the app runs on this server. Written by setup.sh.
RIDGE_ENV=prod
RIDGE_DATA_DIR=$DATA_DIR
RIDGE_TIMEZONE=$TIMEZONE
EOF
chmod 644 "$ETC_DIR/ridge.env"

# ---------- 4. the app ----------

install -m 644 "$HERE/ridge.service" /etc/systemd/system/ridge.service
systemctl daemon-reload
systemctl enable ridge >/dev/null 2>&1
bash "$HERE/release.sh"

# ---------- 5. Caddy and the device certificates ----------

bash "$HERE/devices.sh" "$BUNDLE/devices"

say "Configuring Caddy for https://$DOMAIN"
global=""
if [ -n "$ACME_EMAIL" ]; then
  global=$'{\n\temail '"$ACME_EMAIL"$'\n}\n'
fi
rendered="$(mktemp)"
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    __GLOBAL_OPTIONS__) printf '%s' "$global" ;;
    *) printf '%s\n' "${line//__DOMAIN__/$DOMAIN}" ;;
  esac
done < "$HERE/Caddyfile" > "$rendered"
# First a check of the wording only (adapt reads the file and opens nothing).
if ! caddy adapt --config "$rendered" --adapter caddyfile >/dev/null 2>&1; then
  caddy adapt --config "$rendered" --adapter caddyfile >/dev/null || true
  rm -f "$rendered"
  die "Caddy cannot read the configuration (see above). The previous configuration is still in place."
fi
# Then the real test: Caddy itself loads it. A reload that fails leaves the old
# configuration running, and the old file is put back.
previous_caddyfile="$(mktemp)"
cp /etc/caddy/Caddyfile "$previous_caddyfile" 2>/dev/null || true
install -m 644 "$rendered" /etc/caddy/Caddyfile
rm -f "$rendered"
systemctl enable caddy >/dev/null 2>&1
if systemctl is-active --quiet caddy; then caddy_change=reload; else caddy_change=start; fi
if ! systemctl "$caddy_change" caddy; then
  journalctl -u caddy -n 25 --no-pager -o cat || true
  [ -s "$previous_caddyfile" ] && install -m 644 "$previous_caddyfile" /etc/caddy/Caddyfile
  rm -f "$previous_caddyfile"
  die "Caddy did not accept the new configuration (see above). The previous one has been put back."
fi
rm -f "$previous_caddyfile"
note "Caddy is serving $DOMAIN to the allowed devices only."

# ---------- 6. nightly backup and heartbeat ----------

install -m 644 "$HERE/ridge-backup.service" "$HERE/ridge-backup.timer" \
  "$HERE/ridge-heartbeat.service" "$HERE/ridge-heartbeat.timer" /etc/systemd/system/
systemctl daemon-reload

new_key=""
if [ -n "$SPACES_BUCKET" ]; then
  say "Setting up the nightly backup to the bucket '$SPACES_BUCKET'"
  if [ ! -s "$ETC_DIR/backup-recipient.txt" ]; then
    # A key pair for the backups. The public half stays here and can only lock; the
    # private half, which unlocks, leaves the server (push.ps1 collects and removes it).
    new_key=/root/ridge-backup-private-key.txt
    rm -f "$new_key"
    ( umask 077; age-keygen -o "$new_key" 2>/dev/null )
    age-keygen -y "$new_key" > "$ETC_DIR/backup-recipient.txt"
    chmod 644 "$ETC_DIR/backup-recipient.txt"
  fi
  ( umask 077
    {
      echo '[spaces]'
      echo 'type = s3'
      echo 'provider = DigitalOcean'
      echo "access_key_id = $SPACES_KEY"
      echo "secret_access_key = $SPACES_SECRET"
      echo "endpoint = $SPACES_REGION.digitaloceanspaces.com"
      echo 'acl = private'
      echo 'no_check_bucket = true'
    } > "$ETC_DIR/rclone.conf"
    {
      echo '# Ridge Finance: the nightly backup. Written by setup.sh.'
      printf 'SPACES_BUCKET=%q\n' "$SPACES_BUCKET"
      printf 'BACKUP_KEEP_DAYS=%q\n' "$BACKUP_KEEP_DAYS"
      printf 'BACKUP_PING_URL=%q\n' "$BACKUP_PING_URL"
    } > "$ETC_DIR/backup.env"
  )
  chown "$BACKUP_USER:$BACKUP_USER" "$ETC_DIR/rclone.conf" "$ETC_DIR/backup.env"
  chmod 600 "$ETC_DIR/rclone.conf" "$ETC_DIR/backup.env"
  systemctl enable --now ridge-backup.timer >/dev/null 2>&1

  note "Running one backup now, to prove the bucket and key work..."
  if systemctl start ridge-backup.service; then
    note "$(journalctl -u ridge-backup.service -n 6 --no-pager -o cat | grep '^Backup done' | tail -n 1)"
  else
    journalctl -u ridge-backup.service -n 12 --no-pager -o cat || true
    warn "The test backup FAILED. Check the bucket name, region and key in deploy/settings.conf, then run the setup again."
  fi
else
  systemctl disable --now ridge-backup.timer >/dev/null 2>&1 || true
  warn "Nightly backup is NOT set up: SPACES_BUCKET is empty in deploy/settings.conf."
fi

if [ -n "$HEARTBEAT_URL" ]; then
  ( umask 077; printf 'HEARTBEAT_URL=%s\n' "$HEARTBEAT_URL" > "$ETC_DIR/heartbeat.env" )
  systemctl enable --now ridge-heartbeat.timer >/dev/null 2>&1
  note "Heartbeat: Healthchecks.io is pinged every 5 minutes while the app answers."
else
  systemctl disable --now ridge-heartbeat.timer >/dev/null 2>&1 || true
fi

# ---------- how it stands ----------

say "Checking the result"
healthy && note "The app is answering." || warn "The app is NOT answering. See: ridge logs"

# From here the site is tried the way a stranger would: without a certificate.
# --resolve keeps the test on this server even if the DNS record is not live yet.
sleep 3
got="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/" 2>/dev/null || true)"
case "$got" in
  000|"") note "A connection without a device certificate gets no answer, as it should." ;;
  *) warn "A connection WITHOUT a certificate got an answer (HTTP $got). Do not use the site until this is understood." ;;
esac

if ! getent ahosts "$DOMAIN" >/dev/null 2>&1; then
  warn "$DOMAIN does not resolve yet. Create its A record; Caddy fetches the HTTPS certificate once it does."
fi

has_user="$(as_ridge sqlite3 "$DATA_DIR/ridge.db" 'SELECT count(*) FROM "user";' 2>/dev/null || echo 0)"

say "Done"
note "Address:            https://$DOMAIN"
note "Devices allowed:    $(find "$DEVICES_DIR/allowed" -name '*.pem' | wc -l)"
if [ "$has_user" = "0" ]; then
  note "Next: create the login.  On the laptop:  deploy\\push.ps1 user"
fi
if [ -n "$new_key" ]; then
  echo
  echo "    A NEW BACKUP KEY was made: $new_key"
  echo "    It is the only thing that can open the nightly backups. push.ps1 now copies it"
  echo "    to the laptop (secrets\\backup-private-key.txt) and removes it from the server."
  echo "    Put it in your password manager."
fi
