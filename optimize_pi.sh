#!/usr/bin/env bash
# Optimize this Raspberry Pi 3B+ (1 GB) for running the app_msn TTS server.
# Usage:  sudo bash optimize_pi.sh            # keep the desktop
#         sudo bash optimize_pi.sh --headless # boot to console, frees ~200 MB RAM
# Everything here is reversible (systemctl enable ..., raspi-config for desktop).
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }

APP_DIR=/home/admin/py/app_msn
APP_USER=admin

echo "== Disabling services this Pi doesn't need"
# cups: printing | rpcbind/nfs: network file shares | bluetooth: currently off
# glamor-test, rp1-test: Pi 5 only | rpi-eeprom-update: Pi 3 has no EEPROM
for u in cups.service cups.socket cups.path cups-browsed.service \
         rpcbind.service rpcbind.socket nfs-blkmap.service nfs-client.target \
         bluetooth.service glamor-test.service rp1-test.service rpi-eeprom-update.service; do
  systemctl disable --now "$u" 2>/dev/null && echo "  off: $u" || true
done
# cloud-init only matters on first boot; stop it re-running every boot.
touch /etc/cloud/cloud-init.disabled 2>/dev/null && echo "  off: cloud-init" || true
# packagekitd used ~30% CPU right after boot (GUI update checker).
systemctl mask packagekit.service 2>/dev/null && echo "  off: packagekit" || true

echo "== Fewer SD-card writes: journal kept in RAM (max 30 MB)"
mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nStorage=volatile\nRuntimeMaxUse=30M\n' > /etc/systemd/journald.conf.d/ram.conf
systemctl restart systemd-journald

echo "== Installing app_msn as a service (auto-start on boot, auto-restart on crash)"
cat > /etc/systemd/system/app-msn.service <<EOF
[Unit]
Description=app_msn Text-to-Speech dashboard
After=network-online.target sound.target
Wants=network-online.target

[Service]
User=$APP_USER
Group=audio
SupplementaryGroups=audio
WorkingDirectory=$APP_DIR
Environment=PORT=80
Environment=XDG_RUNTIME_DIR=/run/user/1000
ExecStart=$APP_DIR/.venv/bin/python app.py
Restart=always
RestartSec=3
Nice=-5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable app-msn.service

if [ "${1:-}" = "--headless" ]; then
  echo "== Boot to console (no desktop). Undo: sudo systemctl set-default graphical.target"
  systemctl set-default multi-user.target
fi

echo
echo "Done. Reboot to apply:  sudo reboot"
echo "Service control: sudo systemctl status|restart|stop app-msn   logs: journalctl -u app-msn -f"
