#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/srv/makasna-dashboard}"
SERVICE_USER="${SERVICE_USER:-makasna}"
ENV_FILE="${ENV_FILE:-/etc/makasna-dashboard.env}"
DATA_DIR="/var/lib/makasna"
LOG_DIR="/var/log/makasna"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run this installer as root: sudo bash scripts/install.sh" >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y git python3 python3-venv python3-pip ffmpeg curl jq ca-certificates openssl

if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --home "${APP_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

if [[ ! -f "${APP_DIR}/app.py" ]]; then
  echo "Application source not found at ${APP_DIR}. Clone the repository there first." >&2
  exit 1
fi

# Stop the old process before copying its state and replacing its environment.
systemctl stop makasna-dashboard 2>/dev/null || true

python3 -m venv "${APP_DIR}/.venv"
"${APP_DIR}/.venv/bin/python" -m pip install --upgrade pip wheel
"${APP_DIR}/.venv/bin/python" -m pip install -r "${APP_DIR}/requirements.txt"
find "${APP_DIR}" -maxdepth 1 -name '*.py' -print0 | xargs -0 "${APP_DIR}/.venv/bin/python" -m compileall -q

# Migrate legacy state while root can still read mode-0600 files from the old source tree.
install -d -o "${SERVICE_USER}" -g "${SERVICE_USER}" -m 0750 "${DATA_DIR}" "${LOG_DIR}"
for state_file in auth_config.json routes.json forwards.json events.json share_links.json client_credentials.json srt_gateway.json remote_prod_ports.json security_state.sqlite3 security_state.sqlite3-wal resource_state.sqlite3 resource_state.sqlite3-wal; do
  legacy_source="${APP_DIR}/${state_file}"
  if [[ ! -f "${legacy_source}" && -f "${APP_DIR}/data/${state_file}" ]]; then
    legacy_source="${APP_DIR}/data/${state_file}"
  fi
  if [[ -f "${legacy_source}" && ! -e "${DATA_DIR}/${state_file}" ]]; then
    install -m 600 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${legacy_source}" "${DATA_DIR}/${state_file}"
  fi
done
for legacy_log_dir in "${APP_DIR}/logs" "${APP_DIR}/data/logs"; do
  if [[ -d "${legacy_log_dir}" ]]; then
    find "${legacy_log_dir}" -maxdepth 1 -type f -name '*.log*' -exec cp -an {} "${LOG_DIR}/" \; || true
  fi
done
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${DATA_DIR}" "${LOG_DIR}"

# Application code and virtualenv remain root-owned/read-only to the service.
chown -R root:root "${APP_DIR}"
chmod -R u+rwX,go-w "${APP_DIR}"

if [[ ! -f "${ENV_FILE}" ]]; then
  install -m 600 -o root -g root "${APP_DIR}/.env.example" "${ENV_FILE}"
  SECRET=$(openssl rand -hex 32)
  MTX_SECRET=$(openssl rand -hex 32)
  sed -i "s/^SECRET_KEY=.*/SECRET_KEY=${SECRET}/" "${ENV_FILE}"
  sed -i "s/^MEDIAMTX_AUTH_SECRET=.*/MEDIAMTX_AUTH_SECRET=${MTX_SECRET}/" "${ENV_FILE}"
  echo "Created ${ENV_FILE}. Set PUBLIC_HOST/SERVER_PUBLIC_IP and sync MEDIAMTX_AUTH_SECRET into /etc/mediamtx/mediamtx.yml if using MediaMTX."
fi
for setting in "MAKASNA_DATA_DIR=${DATA_DIR}" "MAKASNA_LOG_DIR=${LOG_DIR}" "MAKASNA_SECURITY_DB=${DATA_DIR}/security_state.sqlite3" "MAKASNA_RESOURCE_DB=${DATA_DIR}/resource_state.sqlite3" "MAKASNA_CLIENT_CREDENTIALS_FILE=${DATA_DIR}/client_credentials.json"; do
  key="${setting%%=*}"
  if grep -qE "^${key}=" "${ENV_FILE}"; then
    sed -i "s|^${key}=.*|${setting}|" "${ENV_FILE}"
  else
    printf '%s\n' "${setting}" >> "${ENV_FILE}"
  fi
done
chown root:root "${ENV_FILE}"
chmod 600 "${ENV_FILE}"

# Apply safe UDP socket buffer tuning for SRT hosts (sized safely for 1 GB RAM VPSes).
if [[ -f "${APP_DIR}/config/99-makasna-srt.conf" ]]; then
  install -m 644 "${APP_DIR}/config/99-makasna-srt.conf" /etc/sysctl.d/99-makasna-srt.conf
  sysctl -p /etc/sysctl.d/99-makasna-srt.conf >/dev/null || true
fi

# Auto-tune low-spec VPS (<= 1 vCPU or <= 1200 MB RAM): fewer Gunicorn workers and optional swap safety net.
TOTAL_CPUS="$(nproc 2>/dev/null || echo 1)"
TOTAL_MEM_MB="$(awk '/MemTotal:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 1024)"
DROPIN_DIR="/etc/systemd/system/makasna-dashboard.service.d"
if [[ "${TOTAL_CPUS}" -le 1 || "${TOTAL_MEM_MB}" -le 1200 ]]; then
  echo "Detected low-spec VPS (${TOTAL_CPUS} vCPU, ${TOTAL_MEM_MB} MB RAM); applying low-overhead dashboard tuning."
  install -d -m 755 "${DROPIN_DIR}"
  cat > "${DROPIN_DIR}/low-spec.conf" <<'EOF'
[Service]
ExecStart=
ExecStart=/srv/makasna-dashboard/.venv/bin/gunicorn --workers 1 --threads 4 --worker-class gthread --bind 0.0.0.0:${PORT} app:app
EOF
  SWAP_TOTAL_KB="$(awk '/SwapTotal:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)"
  FREE_DISK_MB="$(df -Pm / | awk 'NR==2 {print $4}' 2>/dev/null || echo 0)"
  if [[ "${SWAP_TOTAL_KB}" -eq 0 && ! -e /swapfile && "${FREE_DISK_MB}" -ge 4096 ]]; then
    echo "Creating 1G /swapfile as an OOM safety net (vm.swappiness=10)..."
    (fallocate -l 1G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=1024 status=none) && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  fi
elif [[ -f "${DROPIN_DIR}/low-spec.conf" ]]; then
  rm -f "${DROPIN_DIR}/low-spec.conf"
fi

install -m 644 "${APP_DIR}/systemd/makasna-dashboard.service" /etc/systemd/system/makasna-dashboard.service
install -m 644 "${APP_DIR}/systemd/makasna-srt-gateway.service" /etc/systemd/system/makasna-srt-gateway.service
systemctl daemon-reload
systemctl enable makasna-dashboard
# Gateway is installed but deliberately not enabled or started until UDP firewall policy is reviewed.

if systemctl is-active --quiet mediamtx; then
  echo "MediaMTX is active. Checking its API..."
  curl --fail --silent http://127.0.0.1:9997/v3/paths/list >/dev/null || {
    echo "MediaMTX is running but its API check failed." >&2
    exit 1
  }
else
  echo "MediaMTX is not active. Install/configure it, then run: systemctl enable --now mediamtx"
fi

systemctl restart makasna-dashboard
systemctl --no-pager --full status makasna-dashboard
