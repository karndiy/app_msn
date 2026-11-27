#!/usr/bin/env bash
# Rename this Pi so it is reachable as http://appmsn.local (mDNS via avahi).
# Usage: sudo bash set_hostname.sh [name]   (default: appmsn)
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
NEW=${1:-appmsn}
OLD=$(hostname)

hostnamectl set-hostname "$NEW"
sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$NEW/" /etc/hosts
# cloud-init would reset the hostname on next boot; make it keep ours.
if [ -f /etc/cloud/cloud.cfg ]; then
  sed -i 's/^preserve_hostname:.*/preserve_hostname: true/' /etc/cloud/cloud.cfg
fi
systemctl enable --now avahi-daemon >/dev/null 2>&1 || true
systemctl restart avahi-daemon

echo "Hostname: $OLD -> $NEW"
echo "Open: http://$NEW.local"
