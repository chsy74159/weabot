#!/usr/bin/env bash
set -euo pipefail
umask 077

# ==============================================================================
# Weabot 2.0 Bare-Metal VPS Bootstrap (Ubuntu / Debian)
# Usage:
#   sudo WEABOT_DOMAIN=trade.example.com bash /opt/weabot/deploy/bootstrap.sh
# ==============================================================================

WEABOT_DIR="${WEABOT_DIR:-/opt/weabot}"
WEABOT_USER="${WEABOT_USER:-weabot}"
WEABOT_DOMAIN="${WEABOT_DOMAIN:-}"

if [[ ! "${WEABOT_DIR}" =~ ^/[A-Za-z0-9._/-]+$ ]] || [[ "${WEABOT_DIR}" == *".."* ]]; then
  echo "[ERROR] Invalid WEABOT_DIR format: '${WEABOT_DIR}'. Must be a safe absolute path." >&2
  exit 1
fi

if [[ ! "${WEABOT_USER}" =~ ^[a-z_][a-z0-9_-]*$ ]]; then
  echo "[ERROR] Invalid WEABOT_USER format: '${WEABOT_USER}'." >&2
  exit 1
fi

if [[ -n "${WEABOT_DOMAIN}" ]]; then
  if [[ ! "${WEABOT_DOMAIN}" =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$ ]]; then
    echo "[ERROR] Invalid WEABOT_DOMAIN format: '${WEABOT_DOMAIN}'." >&2
    exit 1
  fi
fi

TMP_DIR=""
cleanup_tmp() {
  if [[ -n "${TMP_DIR}" && -d "${TMP_DIR}" ]]; then
    rm -rf "${TMP_DIR}"
  fi
}
trap cleanup_tmp EXIT
TMP_DIR=$(mktemp -d)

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
  curl --proto '=https' --tlsv1.2 -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key -o "${TMP_DIR}/nodesource.gpg.key"
  [[ -s "${TMP_DIR}/nodesource.gpg.key" ]]
  gpg --dearmor --yes -o /usr/share/keyrings/nodesource.gpg < "${TMP_DIR}/nodesource.gpg.key"
  chmod 644 /usr/share/keyrings/nodesource.gpg
  printf 'deb [signed-by=/usr/share/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main\n' > "${TMP_DIR}/nodesource.list"
  install -m 644 "${TMP_DIR}/nodesource.list" /etc/apt/sources.list.d/nodesource.list
  apt-get update -y
  apt-get install -y nodejs
fi

if ! command -v caddy >/dev/null 2>&1; then
  curl --proto '=https' --tlsv1.2 -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' -o "${TMP_DIR}/caddy.gpg.key"
  [[ -s "${TMP_DIR}/caddy.gpg.key" ]]
  gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg < "${TMP_DIR}/caddy.gpg.key"
  chmod 644 /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl --proto '=https' --tlsv1.2 -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' -o "${TMP_DIR}/caddy-stable.list"
  [[ -s "${TMP_DIR}/caddy-stable.list" ]]
  install -m 644 "${TMP_DIR}/caddy-stable.list" /etc/apt/sources.list.d/caddy-stable.list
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
  su - "${WEABOT_USER}" -s /bin/bash -c 'cd "$1" && "$2" -m venv .venv && .venv/bin/pip install --upgrade pip && .venv/bin/pip install -e . "opentelemetry-api<1.46"' -- _ "${WEABOT_DIR}" "${PY_BIN}"
else
  echo "System Python < 3.12; installing uv + managed Python 3.12..."
  if ! command -v uv >/dev/null 2>&1; then
    curl --proto '=https' --tlsv1.2 -LsSf https://astral.sh/uv/install.sh -o "${TMP_DIR}/uv-install.sh"
    [[ -s "${TMP_DIR}/uv-install.sh" ]]
    env UV_INSTALL_DIR=/usr/local/bin sh "${TMP_DIR}/uv-install.sh"
  fi
  su - "${WEABOT_USER}" -s /bin/bash -c 'cd "$1" && uv python install 3.12 && uv venv --python 3.12 --seed .venv && .venv/bin/pip install --upgrade pip && .venv/bin/pip install -e . "opentelemetry-api<1.46"' -- _ "${WEABOT_DIR}"
fi

echo "=== [7/9] Building frontend (web/dist) ==="
su - "${WEABOT_USER}" -s /bin/bash -c 'cd "$1/web" && (npm ci || npm install) && npm run build' -- _ "${WEABOT_DIR}"

echo "=== [8/9] Preparing .env and systemd units ==="
if [[ ! -f "${WEABOT_DIR}/.env" ]]; then
  ENV_TMP=$(mktemp "${TMP_DIR}/.env.XXXXXX")
  chmod 600 "${ENV_TMP}"
  WEABOT_ENV_EXAMPLE="${WEABOT_DIR}/.env.example" \
  WEABOT_ENV_OUT="${ENV_TMP}" \
  WEABOT_DOMAIN_VAL="${WEABOT_DOMAIN}" \
  "${WEABOT_DIR}/.venv/bin/python" - <<'PY'
import os
import secrets
from pathlib import Path

src = Path(os.environ["WEABOT_ENV_EXAMPLE"]).read_text(encoding="utf-8")
token = secrets.token_hex(32)
domain = os.environ.get("WEABOT_DOMAIN_VAL", "").strip()
out_lines = []
for line in src.splitlines():
    if line.startswith("API_AUTH_TOKEN="):
        out_lines.append(f"API_AUTH_TOKEN={token}")
    elif domain and line.startswith("API_ALLOWED_ORIGINS="):
        out_lines.append(f"API_ALLOWED_ORIGINS=https://{domain}")
    else:
        out_lines.append(line)
Path(os.environ["WEABOT_ENV_OUT"]).write_text("\n".join(out_lines) + "\n", encoding="utf-8")
PY
  install -m 600 -o "${WEABOT_USER}" -g "${WEABOT_USER}" "${ENV_TMP}" "${WEABOT_DIR}/.env"
  rm -f "${ENV_TMP}"
  echo "[INFO] Generated new .env with random API_AUTH_TOKEN. Remember to configure wallet keys if live trading."
fi
chown "${WEABOT_USER}:${WEABOT_USER}" "${WEABOT_DIR}/.env"
chmod 600 "${WEABOT_DIR}/.env"

install -m 644 "${WEABOT_DIR}/deploy/weabot.service" /etc/systemd/system/weabot.service
install -m 644 "${WEABOT_DIR}/deploy/weabot-backup.service" /etc/systemd/system/weabot-backup.service
install -m 644 "${WEABOT_DIR}/deploy/weabot-backup.timer" /etc/systemd/system/weabot-backup.timer
systemctl daemon-reload
systemctl enable weabot.service weabot-backup.timer

if [[ -d /etc/needrestart/conf.d ]]; then
  cat > "${TMP_DIR}/99-weabot.conf" <<'EOF'
# Prevent unattended-upgrades/needrestart from automatically restarting weabot.service
$nrconf{override_rc}{qr(^weabot\.service$)} = 0;
EOF
  install -m 644 "${TMP_DIR}/99-weabot.conf" /etc/needrestart/conf.d/99-weabot.conf
fi

echo "=== [9/9] Configuring Caddy & UFW firewall ==="
if [[ -n "${WEABOT_DOMAIN}" ]]; then
  install -m 644 "${WEABOT_DIR}/deploy/Caddyfile" /etc/caddy/Caddyfile
  install -d -m 755 /etc/systemd/system/caddy.service.d
  cat > "${TMP_DIR}/caddy-weabot.conf" <<EOF
[Service]
Environment="WEABOT_DOMAIN=${WEABOT_DOMAIN}"
Environment="WEABOT_UPSTREAM=127.0.0.1:8001"
EOF
  install -m 644 "${TMP_DIR}/caddy-weabot.conf" /etc/systemd/system/caddy.service.d/weabot.conf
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
