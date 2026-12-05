#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Weabot 2.0 Bare-Metal VPS Bootstrap (Ubuntu / Debian)
# Usage:
#   sudo WEABOT_DOMAIN=trade.example.com bash /opt/weabot/deploy/bootstrap.sh
# ==============================================================================

WEABOT_DIR="${WEABOT_DIR:-/opt/weabot}"
WEABOT_USER="${WEABOT_USER:-weabot}"
WEABOT_DOMAIN="${WEABOT_DOMAIN:-}"

if [[ "${EUID}" -ne 0 ]]; then
  echo "[ERROR] Please run as root (sudo bash $0)" >&2
  exit 1
fi

if [[ ! -f "${WEABOT_DIR}/pyproject.toml" ]]; then
  echo "[ERROR] ${WEABOT_DIR}/pyproject.toml not found. Upload project to ${WEABOT_DIR} first." >&2
  exit 1
fi

echo "=== [1/9] Checking Polymarket geoblock status ==="
GEO_RESP=$(curl -fsSL --max-time 8 https://polymarket.com/api/geoblock || echo '{"error":"unreachable"}')
echo "Geoblock response: ${GEO_RESP}"
if echo "${GEO_RESP}" | grep -q '"blocked":true'; then
  echo "[WARN] This VPS IP is geoblocked by Polymarket! Configure PROXY_ENABLED=true with a non-blocked exit proxy in .env."
fi

echo "=== [2/9] Installing base packages, sqlite3, git, chrony, ufw, psmisc ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
  ca-certificates curl gnupg lsb-release git sqlite3 ufw chrony psmisc \
  debian-keyring debian-archive-keyring apt-transport-https

echo "=== [3/9] Configuring UTC timezone and NTP clock sync ==="
timedatectl set-timezone UTC || true
systemctl enable --now chrony || true

echo "=== [4/9] Ensuring Swap (>=1.5GB if RAM < 2GB) ==="
TOTAL_MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [[ "${TOTAL_MEM_MB}" -lt 2048 ]] && ! swapon --show | grep -q '/swapfile'; then
  echo "Detected ${TOTAL_MEM_MB}MB RAM; creating 1.5GB /swapfile..."
  fallocate -l 1536M /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=1536
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "=== [5/9] Installing Node.js 22 & Caddy ==="
if ! command -v node >/dev/null 2>&1 || [[ "$(node -v | sed 's/^v//' | cut -d. -f1)" -lt 20 ]]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y nodejs
fi

if ! command -v caddy >/dev/null 2>&1; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  apt-get update -y
  apt-get install -y caddy
fi

echo "=== [6/9] Creating ${WEABOT_USER} user & Python 3.12 virtualenv ==="
if ! id -u "${WEABOT_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "${WEABOT_DIR}" --shell /bin/bash "${WEABOT_USER}"
fi
mkdir -p "${WEABOT_DIR}/data" "${WEABOT_DIR}/logs" "${WEABOT_DIR}/backups"
chown -R "${WEABOT_USER}:${WEABOT_USER}" "${WEABOT_DIR}"

# Prefer system python3.12+, otherwise install managed Python 3.12 via uv
PY_BIN=""
for candidate in python3.13 python3.12 python3; do
  if command -v "${candidate}" >/dev/null 2>&1; then
    VER=$("${candidate}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
    if [[ "$(printf '%s\n' "3.12" "${VER}" | sort -V | head -n1)" == "3.12" ]]; then
      PY_BIN="$(command -v "${candidate}")"
      break
    fi
  fi
done

if [[ -n "${PY_BIN}" ]]; then
  echo "Using system Python: ${PY_BIN}"
  apt-get install -y python3-venv || true
  su - "${WEABOT_USER}" -c "cd '${WEABOT_DIR}' && '${PY_BIN}' -m venv .venv && .venv/bin/pip install --upgrade pip && .venv/bin/pip install -e . 'opentelemetry-api<1.46'"
else
  echo "System Python < 3.12; installing uv + managed Python 3.12..."
  if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
  fi
  su - "${WEABOT_USER}" -c "cd '${WEABOT_DIR}' && uv python install 3.12 && uv venv --python 3.12 --seed .venv && .venv/bin/pip install --upgrade pip && .venv/bin/pip install -e . 'opentelemetry-api<1.46'"
fi

echo "=== [7/9] Building frontend (web/dist) ==="
su - "${WEABOT_USER}" -c "cd '${WEABOT_DIR}/web' && (npm ci || npm install) && npm run build"

echo "=== [8/9] Preparing .env and systemd units ==="
if [[ ! -f "${WEABOT_DIR}/.env" ]]; then
  cp "${WEABOT_DIR}/.env.example" "${WEABOT_DIR}/.env"
  TOKEN=$(openssl rand -hex 32)
  sed -i "s|^API_AUTH_TOKEN=.*|API_AUTH_TOKEN=${TOKEN}|" "${WEABOT_DIR}/.env"
  if [[ -n "${WEABOT_DOMAIN}" ]]; then
    sed -i "s|^API_ALLOWED_ORIGINS=.*|API_ALLOWED_ORIGINS=https://${WEABOT_DOMAIN}|" "${WEABOT_DIR}/.env"
  fi
  echo "[INFO] Generated new .env with random API_AUTH_TOKEN. Remember to configure wallet keys if live trading."
fi
chown "${WEABOT_USER}:${WEABOT_USER}" "${WEABOT_DIR}/.env"
chmod 600 "${WEABOT_DIR}/.env"

cp "${WEABOT_DIR}/deploy/weabot.service" /etc/systemd/system/weabot.service
cp "${WEABOT_DIR}/deploy/weabot-backup.service" /etc/systemd/system/weabot-backup.service
cp "${WEABOT_DIR}/deploy/weabot-backup.timer" /etc/systemd/system/weabot-backup.timer
systemctl daemon-reload
systemctl enable weabot.service weabot-backup.timer

echo "=== [9/9] Configuring Caddy & UFW firewall ==="
if [[ -n "${WEABOT_DOMAIN}" ]]; then
  cp "${WEABOT_DIR}/deploy/Caddyfile" /etc/caddy/Caddyfile
  mkdir -p /etc/systemd/system/caddy.service.d
  cat > /etc/systemd/system/caddy.service.d/weabot.conf <<EOF
[Service]
Environment="WEABOT_DOMAIN=${WEABOT_DOMAIN}"
Environment="WEABOT_UPSTREAM=127.0.0.1:8001"
EOF
  systemctl daemon-reload
  systemctl enable --now caddy
  systemctl reload caddy || systemctl restart caddy
fi

ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw allow 443/udp
ufw --force enable

systemctl restart weabot.service
systemctl start weabot-backup.timer

echo "=============================================================================="
echo "Weabot deployment finished!"
echo "  Service status : systemctl status weabot --no-pager"
echo "  Live logs      : journalctl -u weabot -f"
echo "  Health check   : curl -s http://127.0.0.1:8001/api/health"
if [[ -n "${WEABOT_DOMAIN}" ]]; then
  echo "  Web console    : https://${WEABOT_DOMAIN}"
fi
echo "=============================================================================="
