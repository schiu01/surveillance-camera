#!/usr/bin/env bash
set -Eeuo pipefail

APP_ROOT="/opt/surveillance_camera"
SERVICE_NAME="surveillance-camera"
BRIDGE_SERVICE_NAME="surveillance-camera-whatsapp-bridge"
SOURCE_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

if [[ "${EUID}" -ne 0 ]]; then
    fail "Run as root, for example: sudo ./installation/install.sh"
fi

if [[ ! -f "${SOURCE_ROOT}/app.py" || ! -f "${SOURCE_ROOT}/requirements.txt" ]]; then
    fail "Run this installer from a complete Watchtower source package."
fi

if [[ -e "${APP_ROOT}/app.py" || -e "${APP_ROOT}/.env" ]]; then
    fail "${APP_ROOT} already contains an installation. This script only installs to a clean target."
fi

if [[ -f /etc/os-release ]]; then
    . /etc/os-release
else
    fail "Cannot identify this operating system."
fi

case "${ID:-}" in
    ubuntu|debian) ;;
    *) fail "This installer supports Ubuntu and Debian only." ;;
esac

if ! command -v apt-get >/dev/null 2>&1; then
    fail "apt-get is required."
fi

SERVICE_USER="${WATCHTOWER_SERVICE_USER:-surveillance}"
read -r -p "Linux service account [${SERVICE_USER}]: " input
SERVICE_USER="${input:-${SERVICE_USER}}"
[[ "${SERVICE_USER}" =~ ^[a-z_][a-z0-9_-]*$ ]] || fail "Invalid Linux username."
[[ "${SERVICE_USER}" != "root" ]] || fail "The application must not run as root."

STORAGE_DIR="${WATCHTOWER_STORAGE_DIR:-${APP_ROOT}/data}"
read -r -p "Recording and database directory [${STORAGE_DIR}]: " input
STORAGE_DIR="${input:-${STORAGE_DIR}}"
if [[ "${STORAGE_DIR}" != /* ]]; then
    STORAGE_DIR="${APP_ROOT}/${STORAGE_DIR}"
fi
STORAGE_DIR="$(realpath -m -- "${STORAGE_DIR}")"

read -r -p "Install optional WhatsApp bridge? [Y/n]: " input
case "${input:-Y}" in
    y|Y|yes|YES) INSTALL_WHATSAPP=1 ;;
    n|N|no|NO) INSTALL_WHATSAPP=0 ;;
    *) fail "Answer yes or no for the WhatsApp bridge." ;;
esac

read -r -p "Web login username [admin]: " APP_USERNAME
APP_USERNAME="${APP_USERNAME:-admin}"
[[ -n "${APP_USERNAME}" ]] || fail "The web login username cannot be empty."

read -r -s -p "Web login password (at least 12 characters): " APP_PASSWORD
printf '\n'
[[ "${#APP_PASSWORD}" -ge 12 ]] || fail "Choose a password with at least 12 characters."
read -r -s -p "Confirm web login password: " APP_PASSWORD_CONFIRM
printf '\n'
[[ "${APP_PASSWORD}" == "${APP_PASSWORD_CONFIRM}" ]] || fail "Passwords do not match."

if [[ -d "${APP_ROOT}" ]] && [[ -n "$(find "${APP_ROOT}" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
    fail "${APP_ROOT} is not empty. Move or back up its contents before a fresh installation."
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y \
    ca-certificates \
    cron \
    curl \
    ffmpeg \
    gnupg \
    nginx \
    pkg-config \
    python3 \
    python3-dev \
    python3-venv \
    rsync \
    sudo \
    build-essential

python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else "Python 3.10 or newer is required.")'

if [[ "${INSTALL_WHATSAPP}" -eq 1 ]]; then
    KEYRING="/etc/apt/keyrings/nodesource.gpg"
    install -d -m 0755 /etc/apt/keyrings
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
        | gpg --dearmor --yes -o "${KEYRING}"
    chmod 0644 "${KEYRING}"
    ARCH="$(dpkg --print-architecture)"
    printf 'deb [arch=%s signed-by=%s] https://deb.nodesource.com/node_20.x nodistro main\n' \
        "${ARCH}" "${KEYRING}" \
        > /etc/apt/sources.list.d/nodesource.list
    apt-get update
    apt-get install -y nodejs
    node_major="$(node --version | sed -E 's/^v([0-9]+).*/\1/')"
    [[ "${node_major}" -ge 20 ]] || fail "Node.js 20 or newer is required for the WhatsApp bridge."
fi

install -d -m 0755 "${APP_ROOT}"
rsync -a \
    --exclude='/.env' \
    --exclude='/venv/' \
    --exclude='/.venv/' \
    --exclude='/data/' \
    --exclude='/whatsapp-bridge/node_modules/' \
    --exclude='/whatsapp-bridge/session/' \
    --exclude='*.pt' \
    --exclude='__pycache__/' \
    --exclude='*.py[cod]' \
    --exclude='/.pytest_cache/' \
    "${SOURCE_ROOT}/" "${APP_ROOT}/"

if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "${APP_ROOT}" --no-create-home \
        --shell /usr/sbin/nologin "${SERVICE_USER}"
fi
if ! getent group "${SERVICE_USER}" >/dev/null 2>&1; then
    groupadd --system "${SERVICE_USER}"
fi

chown -R "${SERVICE_USER}:${SERVICE_USER}" "${APP_ROOT}"
install -d -o "${SERVICE_USER}" -g "${SERVICE_USER}" -m 0700 "${STORAGE_DIR}"

python3 -m venv "${APP_ROOT}/venv"
"${APP_ROOT}/venv/bin/python" -m pip install --upgrade pip
"${APP_ROOT}/venv/bin/python" -m pip install -r "${APP_ROOT}/requirements.txt"

INSTALL_SECRET_KEY="$("${APP_ROOT}/venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(48))')"
export INSTALL_SECRET_KEY INSTALL_STORAGE_DIR="${STORAGE_DIR}"
export INSTALL_APP_USERNAME="${APP_USERNAME}"
export INSTALL_APP_PASSWORD="${APP_PASSWORD}"
"${APP_ROOT}/venv/bin/python" - <<'PY'
import os
from pathlib import Path
from dotenv import set_key

env_path = Path("/opt/surveillance_camera/.env")
entries = {
    "FLASK_SECRET_KEY": os.environ["INSTALL_SECRET_KEY"],
    "APP_USERNAME": os.environ["INSTALL_APP_USERNAME"],
    "APP_PASSWORD": os.environ["INSTALL_APP_PASSWORD"],
    "SURVEILLANCE_STORAGE": os.environ["INSTALL_STORAGE_DIR"],
    "COOKIE_SECURE": "0",
}
for key, value in entries.items():
    set_key(str(env_path), key, value, quote_mode="always")
PY
chmod 0600 "${APP_ROOT}/.env"
chown "${SERVICE_USER}:${SERVICE_USER}" "${APP_ROOT}/.env"
unset INSTALL_APP_USERNAME INSTALL_APP_PASSWORD INSTALL_SECRET_KEY INSTALL_STORAGE_DIR
unset APP_USERNAME APP_PASSWORD APP_PASSWORD_CONFIRM

for unit in surveillance-camera.service surveillance-camera-restart.service; do
    sed \
        -e "s/^User=chius$/User=${SERVICE_USER}/" \
        -e "s/^Group=chius$/Group=${SERVICE_USER}/" \
        "${APP_ROOT}/deploy/systemd/${unit}" \
        > "/etc/systemd/system/${unit}"
done

if [[ "${INSTALL_WHATSAPP}" -eq 1 ]]; then
    sed \
        -e "s/^User=chius$/User=${SERVICE_USER}/" \
        -e "s/^Group=chius$/Group=${SERVICE_USER}/" \
        "${APP_ROOT}/deploy/systemd/surveillance-camera-whatsapp-bridge.service" \
        > "/etc/systemd/system/${BRIDGE_SERVICE_NAME}.service"
    (
        cd "${APP_ROOT}/whatsapp-bridge"
        npm ci --omit=dev
    )
fi

printf '%s ALL=(root) NOPASSWD: /usr/bin/systemctl start --no-block surveillance-camera-restart.service\n' \
    "${SERVICE_USER}" > /etc/sudoers.d/surveillance-camera
chmod 0440 /etc/sudoers.d/surveillance-camera
visudo -cf /etc/sudoers.d/surveillance-camera

sed "s/ chius / ${SERVICE_USER} /" \
    "${APP_ROOT}/deploy/cron/surveillance-analytics" \
    > /etc/cron.d/surveillance-analytics
chmod 0644 /etc/cron.d/surveillance-analytics

cat > /etc/nginx/sites-available/surveillance-camera <<'NGINX'
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    client_max_body_size 2m;

    location = /surveillance-camera {
        return 301 /surveillance-camera/;
    }

    location /surveillance-camera/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}
NGINX

if [[ -L /etc/nginx/sites-enabled/default ]]; then
    rm /etc/nginx/sites-enabled/default
fi
ln -sfn /etc/nginx/sites-available/surveillance-camera \
    /etc/nginx/sites-enabled/surveillance-camera
nginx -t

systemctl daemon-reload
systemctl enable --now nginx
systemctl enable --now cron
systemctl enable --now "${SERVICE_NAME}.service"
if [[ "${INSTALL_WHATSAPP}" -eq 1 ]]; then
    systemctl enable --now "${BRIDGE_SERVICE_NAME}.service"
fi

printf '\nInstallation finished.\n'
printf 'Open: http://<server-ip>/surveillance-camera/\n'
printf 'Sign in with the username and password you entered, then add cameras in Configuration.\n'
printf 'Check application logs with: journalctl -u %s -f\n' "${SERVICE_NAME}"
if [[ "${INSTALL_WHATSAPP}" -eq 1 ]]; then
    printf 'Pair WhatsApp by scanning the QR code in Configuration. Alerts remain disabled until enabled there.\n'
fi
