#!/usr/bin/env bash
# Make the server allow exactly the devices in the uploaded list, and no others.
#
# The upload carries the device authority's certificate (ca.crt) and one .pem file per
# allowed device. These are public certificates: the matching private keys exist only
# on the devices themselves. A device whose file is no longer in the list is shut out
# as soon as Caddy reloads.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/common.sh"
need_root

SOURCE="${1:-$(dirname "$HERE")/devices}"
[ -f "$SOURCE/ca.crt" ] || die "No ca.crt in the upload. Create a device certificate first: deploy\\device-cert.ps1 new \"Name\""
shopt -s nullglob
incoming=("$SOURCE"/allowed/*.pem)
[ "${#incoming[@]}" -gt 0 ] || die "The list of allowed devices is empty, which would lock everyone out. Nothing was changed."

say "Checking the device certificates"
openssl x509 -in "$SOURCE/ca.crt" -noout >/dev/null 2>&1 || die "ca.crt is not a certificate."
now="$(date +%s)"
for cert in "${incoming[@]}"; do
  name="$(basename "$cert" .pem)"
  openssl verify -CAfile "$SOURCE/ca.crt" "$cert" >/dev/null 2>&1 \
    || die "$name.pem was not issued by this device authority, or has expired. Nothing was changed."
  ends="$(openssl x509 -in "$cert" -noout -enddate | cut -d= -f2)"
  days=$(( ( $(date -d "$ends" +%s) - now ) / 86400 ))
  who="$(openssl x509 -in "$cert" -noout -subject -nameopt multiline | sed -n 's/^ *commonName *= *//p')"
  if [ "$days" -lt 60 ]; then
    warn "$who: certificate ends in $days days. Issue a new one soon."
  else
    note "$who: good for $days more days"
  fi
done

say "Installing the list of ${#incoming[@]} allowed device(s)"
install -d -m 755 "$DEVICES_DIR" "$DEVICES_DIR/allowed"
install -m 644 "$SOURCE/ca.crt" "$DEVICES_DIR/ca.crt"
rm -f "$DEVICES_DIR"/allowed/*.pem
install -m 644 "${incoming[@]}" "$DEVICES_DIR/allowed/"

# Caddy reads the list when it loads its configuration, so it is told to load it again.
# (On the very first setup Caddy is not configured for Ridge yet; setup.sh does that next.)
if [ -f /etc/caddy/Caddyfile ] && grep -q ridge-devices /etc/caddy/Caddyfile && systemctl is-active --quiet caddy; then
  if ! systemctl reload caddy; then
    journalctl -u caddy -n 25 --no-pager -o cat || true
    die "Caddy did not reload (see above), so it is still using the previous list of devices."
  fi
  note "Caddy reloaded: only these devices can connect now."
fi
