#!/usr/bin/env bash
set -Eeuo pipefail

APP_ROOT="/opt/surveillance_camera"
BRIDGE_DIR="${APP_ROOT}/whatsapp-bridge"
SERVICE_NAME="surveillance-camera-whatsapp-bridge.service"
# shellcheck source=installation/service-user.sh
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/service-user.sh"

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

if [[ "${EUID}" -ne 0 ]]; then
    fail "Run as root, for example: sudo ./installation/repair-whatsapp-bridge.sh"
fi

[[ -f "${BRIDGE_DIR}/package-lock.json" ]] || fail "WhatsApp bridge package files are missing from ${BRIDGE_DIR}."
command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
command -v runuser >/dev/null 2>&1 || fail "runuser is required."

[[ -n "$(systemctl show "${SERVICE_NAME}" -p FragmentPath --value)" ]] || fail "The WhatsApp bridge service is not installed."
SERVICE_USER="$(resolve_service_user)" || exit 1
id "${SERVICE_USER}" >/dev/null 2>&1 || fail "Service account ${SERVICE_USER} does not exist."

systemctl stop "${SERVICE_NAME}"

KEYRING="/etc/apt/keyrings/nodesource.gpg"
install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
    | gpg --dearmor --yes -o "${KEYRING}"
chmod 0644 "${KEYRING}"
ARCH="$(dpkg --print-architecture)"
printf 'deb [arch=%s signed-by=%s] https://deb.nodesource.com/node_20.x nodistro main\n' \
    "${ARCH}" "${KEYRING}" \
    > /etc/apt/sources.list.d/nodesource.list

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y nodejs

NODE_MAJOR="$(node --version | sed -E 's/^v([0-9]+).*/\1/')"
[[ "${NODE_MAJOR}" -ge 20 ]] || fail "Node.js 20 or newer is required; found $(node --version)."

# Installed as the owner of the code (root), not as the service account, which must not
# be able to change the code it runs.
(
    cd "${BRIDGE_DIR}"
    npm ci --omit=dev
)

(
    cd "${BRIDGE_DIR}"
    node --input-type=module -e 'await import("@whiskeysockets/baileys")'
)

render_template "${APP_ROOT}/deploy/systemd/surveillance-camera-whatsapp-bridge.service" \
    "/etc/systemd/system/${SERVICE_NAME}" "${SERVICE_USER}"

systemctl daemon-reload
systemctl reset-failed "${SERVICE_NAME}"
systemctl enable --now "${SERVICE_NAME}"

for attempt in $(seq 1 20); do
    if curl --silent --fail http://127.0.0.1:8765/status >/dev/null; then
        printf 'WhatsApp bridge is running with Node.js %s.\n' "$(node --version)"
        systemctl --no-pager --full status "${SERVICE_NAME}"
        exit 0
    fi
    sleep 1
done

systemctl --no-pager --full status "${SERVICE_NAME}" || true
journalctl -u "${SERVICE_NAME}" -n 40 --no-pager
fail "Bridge HTTP status did not become available."
