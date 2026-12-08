#!/usr/bin/env bash
# One-time setup for the Raspberry Pi (Raspberry Pi OS). Run ON THE PI, inside the
# weather-hub folder:   sudo ./pi-setup.sh
#
# What it does
#   1. Names the Pi "weatherhub", so it can be reached as weatherhub.local
#   2. Keeps Wi-Fi stable (turns off Wi-Fi power saving)
#   3. Installs Docker (runs the database, dashboard and hub)
#   4. Installs Tailscale: a private link with a fixed address that works from any Wi-Fi, anywhere
#   5. Starts the weather hub in live mode, with its own MQTT broker for the ESP32
#   6. LAST: gives the Ethernet port a fixed address, 192.168.50.1 (direct cable to the laptop)
# Safe to run again: steps already done are skipped.

set -euo pipefail
if [[ $EUID -ne 0 ]]; then
  echo "Please run with sudo:  sudo ./pi-setup.sh"
  exit 1
fi
cd "$(dirname "$0")"
OWNER="${SUDO_USER:-pi}"

echo
echo "== 1/6  Naming the Pi 'weatherhub'"
if [[ "$(hostname)" != "weatherhub" ]]; then
  hostnamectl set-hostname weatherhub
  if grep -q "^127.0.1.1" /etc/hosts; then
    sed -i "s/^127.0.1.1.*/127.0.1.1\tweatherhub/" /etc/hosts
  else
    printf "127.0.1.1\tweatherhub\n" >> /etc/hosts
  fi
fi
systemctl enable --now avahi-daemon >/dev/null 2>&1 || true
echo "   OK: reachable as weatherhub.local"

echo
echo "== 2/6  Keeping Wi-Fi stable"
mkdir -p /etc/NetworkManager/conf.d
printf "[connection]\nwifi.powersave = 2\n" > /etc/NetworkManager/conf.d/wifi-powersave-off.conf
systemctl reload NetworkManager >/dev/null 2>&1 || true
echo "   OK: Wi-Fi power saving off"

echo
echo "== 3/6  Docker"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
fi
usermod -aG docker "$OWNER"
systemctl enable --now docker >/dev/null
echo "   OK: Docker installed and starts on boot"

echo
echo "== 4/6  Tailscale (fixed private address that works anywhere)"
if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
systemctl enable --now tailscaled >/dev/null
if ! tailscale status >/dev/null 2>&1; then
  echo "   A sign-in link appears below. Open it on your laptop and approve the Pi."
  tailscale up --hostname=weatherhub
fi
TS_IP="$(tailscale ip -4 2>/dev/null | head -1 || true)"
echo "   OK: Tailscale address ${TS_IP:-unknown}"

echo
echo "== 5/6  Weather hub"
chmod +x run.sh
chmod -R a+rX . && chmod 600 .env 2>/dev/null || true
if [[ ! -f .env ]]; then
  sudo -u "$OWNER" ./run.sh init
fi
./run.sh live

echo
echo "============================================================"
echo " Setup finished."
echo "  Dashboard over the cable:   http://192.168.50.1:3000"
echo "  Dashboard on the same Wi-Fi: http://weatherhub.local:3000"
echo "  Dashboard from anywhere:    http://weatherhub:3000  (or http://${TS_IP:-<tailscale-ip>}:3000)"
echo "                              (laptop needs Tailscale on, same account)"
echo "============================================================"
echo
echo "Last step: the Ethernet port switches to 192.168.50.1 now."
echo "If you are connected over the cable, this window will disconnect. That is expected:"
echo "everything else is already done."
sleep 3
echo
echo "== 6/6  Fixed address on the Ethernet port: 192.168.50.1"
if command -v nmcli >/dev/null 2>&1; then
  nmcli con delete direct-cable >/dev/null 2>&1 || true
  nmcli con add type ethernet ifname eth0 con-name direct-cable \
    ipv4.method manual ipv4.addresses 192.168.50.1/24 ipv4.never-default yes \
    ipv6.method link-local connection.autoconnect yes >/dev/null
  nmcli con up direct-cable >/dev/null 2>&1 || echo "   (Cable not plugged in right now; it applies automatically when it is.)"
else
  if ! grep -q "^interface eth0" /etc/dhcpcd.conf 2>/dev/null; then
    printf "\ninterface eth0\nstatic ip_address=192.168.50.1/24\nnogateway\n" >> /etc/dhcpcd.conf
  fi
  systemctl restart dhcpcd >/dev/null 2>&1 || true
fi
echo "   OK: over the cable the Pi is always 192.168.50.1"

