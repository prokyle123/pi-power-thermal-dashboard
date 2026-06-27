#!/usr/bin/env bash
set -euo pipefail

APP_NAME="pi-power-dashboard"
APP_DIR="/opt/${APP_NAME}"
DATA_DIR="/var/lib/${APP_NAME}"
LOG_DIR="/var/log/${APP_NAME}"
SERVICE_NAME="${APP_NAME}.service"
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo bash install.sh"
  exit 1
fi

apt_install_if_available() {
  local pkg="$1"
  if apt-cache show "$pkg" >/dev/null 2>&1; then
    apt-get install -y "$pkg"
  else
    echo "Optional package not available on this distro: $pkg"
  fi
}

echo "[1/6] Installing system dependencies..."
apt-get update
for pkg in python3 python3-venv python3-pip python3-dev python3-smbus i2c-tools curl rsync; do
  apt_install_if_available "$pkg"
done

# Best-effort optional helpers. The dashboard continues without unavailable ones.
for pkg in libgpiod2 python3-libgpiod linux-cpupower cpufrequtils; do
  apt_install_if_available "$pkg"
done

echo "[2/6] Installing application files..."
install -d -m 0755 "$APP_DIR" "$DATA_DIR" "$LOG_DIR"
rsync -a --delete \
  --exclude ".git" \
  --exclude ".venv" \
  --exclude "__pycache__" \
  --exclude "*.pyc" \
  --exclude "dashboard.log" \
  --exclude "settings.json" \
  "$SOURCE_DIR/" "$APP_DIR/"

echo "[3/6] Creating Python environment..."
if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
  # system-site-packages makes python3-smbus installed by apt visible to the app.
  python3 -m venv --system-site-packages "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/python" -m pip install --upgrade pip wheel
"$APP_DIR/.venv/bin/python" -m pip install -r "$APP_DIR/requirements.txt"

echo "[4/6] Downloading local dashboard chart library..."
install -d -m 0755 "$APP_DIR/static"
curl -fsSL "https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js" \
  -o "$APP_DIR/static/echarts.min.js"

echo "[5/6] Installing systemd service..."
install -m 0644 "$APP_DIR/systemd/pi-power-dashboard.service" \
  "/etc/systemd/system/${SERVICE_NAME}"
systemctl daemon-reload
systemctl enable --now "$SERVICE_NAME"

echo "[6/6] Complete."
echo
echo "Dashboard: http://$(hostname -I | awk '{print $1}'):5000"
echo "Status:    sudo systemctl status ${SERVICE_NAME} --no-pager -l"
echo "Logs:      sudo journalctl -u ${SERVICE_NAME} -f"
echo
echo "If using I2C or 1-Wire sensors, enable those interfaces in your Pi/SBC firmware settings and reboot if required."
