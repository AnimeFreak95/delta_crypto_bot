#!/usr/bin/env bash
set -euo pipefail

# Runs on Ubuntu 22.04/24.04 (GCP e2-micro Always Free VM) to set up 24/7 Delta Bot.
APP_DIR="/opt/delta_bot"
SWAP_SIZE="2G"

echo "[1/5] Configuring ${SWAP_SIZE} swapfile for 1GB e2-micro stability..."
if ! swapon --show | grep -q "/swapfile"; then
  sudo fallocate -l "${SWAP_SIZE}" /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  if ! grep -q "/swapfile" /etc/fstab; then
    echo "/swapfile none swap sw 0 0" | sudo tee -a /etc/fstab >/dev/null
  fi
fi

echo "[2/5] Installing Python 3, venv, and system tools..."
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip curl

echo "[3/5] Preparing ${APP_DIR} and Python virtual environment..."
sudo mkdir -p "${APP_DIR}/data"
sudo chown -R "$USER:$USER" "${APP_DIR}"
cd "${APP_DIR}"

if [ ! -f ".env" ] && [ -f ".env.example" ]; then
  cp .env.example .env
fi

# Remove stale venv before recreating (avoids ensurepip failures on re-deploy)
rm -rf .venv

# Try standard venv first; fall back to --without-pip + manual pip bootstrap
if ! python3 -m venv .venv 2>/dev/null; then
  echo "  Standard venv failed — trying --without-pip fallback..."
  python3 -m venv --without-pip .venv
  curl -sS https://bootstrap.pypa.io/get-pip.py | .venv/bin/python3
fi

.venv/bin/pip install --upgrade pip setuptools wheel
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .

echo "[4/5] Running quick sanity test..."
.venv/bin/pytest -q

echo "[5/5] Installing and starting systemd service (delta_bot.service)..."
sudo cp delta_bot.service /etc/systemd/system/delta_bot.service
sudo sed -i "s|User=.*||g" /etc/systemd/system/delta_bot.service || true
sudo systemctl daemon-reload
sudo systemctl enable delta_bot
sudo systemctl restart delta_bot
sleep 3
sudo systemctl status delta_bot --no-pager -l || true

echo ""
echo "Deployment complete! Check health:"
curl -s http://127.0.0.1:8080/health || true
echo ""
