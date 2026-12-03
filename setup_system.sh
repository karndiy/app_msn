#!/usr/bin/env bash
# One-time setup for the System page (run on the Pi):  sudo bash setup_system.sh
#  - installs the app-msn service with start-up checks, a watchdog and memory limits
#  - lets the app (and only the app's user) run exactly these commands without a password:
#      systemctl restart app-msn | systemctl reboot | /usr/local/sbin/app-msn-os-update
# Undo: sudo rm /etc/sudoers.d/app-msn /usr/local/sbin/app-msn-os-update
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo bash $0"; exit 1; }

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_USER="${SUDO_USER:-admin}"

echo "== Service: /etc/systemd/system/app-msn.service"
sed -e "s#@DIR@#$APP_DIR#g" -e "s#@USER@#$APP_USER#g" "$APP_DIR/deploy/app-msn.service" \
  > /etc/systemd/system/app-msn.service
systemctl daemon-reload
systemctl enable app-msn.service >/dev/null

echo "== OS update helper: /usr/local/sbin/app-msn-os-update"
cat > /usr/local/sbin/app-msn-os-update <<'SH'
#!/bin/sh
# Called by app-msn's System page (via sudo). Installs updates for Raspberry Pi OS.
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade
apt-get -y autoremove
apt-get clean
SH
chown root:root /usr/local/sbin/app-msn-os-update
chmod 755 /usr/local/sbin/app-msn-os-update

echo "== Permissions: /etc/sudoers.d/app-msn"
TMP=$(mktemp)
cat > "$TMP" <<SUDO
# app-msn System page: restart the app, restart the Pi, install OS updates
$APP_USER ALL=(root) NOPASSWD: /usr/bin/systemctl restart app-msn, /usr/bin/systemctl reboot, /usr/local/sbin/app-msn-os-update
SUDO
visudo -cf "$TMP" >/dev/null
install -m 440 -o root -g root "$TMP" /etc/sudoers.d/app-msn
rm -f "$TMP"

echo "== Restarting app-msn"
systemctl restart app-msn
sleep 3
systemctl --no-pager --lines=0 status app-msn | head -5
echo "Done. Open the app → System."
