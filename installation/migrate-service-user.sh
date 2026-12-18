#!/usr/bin/env bash
# Move an existing Watchtower installation onto a dedicated service account.
#
# Older installations ran the application as a person's login account. Anyone who broke
# into the application then had that account: its sudo rights, SSH keys and files. This
# script gives the application an account of its own that owns nothing but its data:
#
#   * creates the account if needed (no login shell, home in /var/lib, member of the
#     video and render groups for the GPU and hardware video engines);
#   * hands it the data directory (recordings, snapshots, database, logs);
#   * makes .env readable by it, while the administrator keeps ownership;
#   * leaves the code with its current owner, so the application cannot change it;
#   * reinstalls the systemd units, the restart-only sudoers rule and the cron job
#     from deploy/ for the account, and records it as WATCHTOWER_SERVICE_USER in .env;
#   * restarts the application and checks that it serves and reaches the cameras.
#
# Usage:  sudo installation/migrate-service-user.sh [--user NAME] [--admin NAME]
#   --user NAME   the service account (default: WATCHTOWER_SERVICE_USER from .env,
#                 else "watchtower")
#   --admin NAME  an administrator who may also restart the application without a
#                 password (default: the account that ran sudo; "none" for nobody)
#
# Running it again is safe. The previous units, sudoers rule and cron job are copied to
# /var/backups/watchtower-<date>/ first.

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=installation/service-user.sh
. "${SCRIPT_DIR}/service-user.sh"
APP_ROOT="${WATCHTOWER_APP_ROOT}"
ENV_FILE="${APP_ROOT}/.env"

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
step() { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }

explicit_user="" admin="${SUDO_USER:-}"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --user) explicit_user="${2:-}"; shift 2 ;;
        --admin) admin="${2:-}"; shift 2 ;;
        -h|--help) sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "Unknown option: $1 (see --help)" ;;
    esac
done
[[ "${admin}" == "none" || "${admin}" == "root" ]] && admin=""

[[ "${EUID}" -eq 0 ]] || fail "Run as root: sudo $0"
[[ -f "${APP_ROOT}/app.py" && -f "${ENV_FILE}" ]] || fail "No installation with a .env in ${APP_ROOT}."

# Unlike resolve_service_user, never fall back to the account the unit runs as today:
# that is the login account this script moves the application away from.
SERVICE_USER="${explicit_user:-$(env_file_value "${ENV_FILE}" WATCHTOWER_SERVICE_USER)}"
SERVICE_USER="${SERVICE_USER:-${WATCHTOWER_DEFAULT_USER}}"
valid_service_user "${SERVICE_USER}" || fail "\"${SERVICE_USER}\" is not a valid service account."
[[ "${SERVICE_USER}" != "${admin}" ]] || fail "The service account must not be the administrator's account."
if id "${SERVICE_USER}" >/dev/null 2>&1; then
    if id -nG "${SERVICE_USER}" | grep -qwE "sudo|wheel|admin"; then
        fail "${SERVICE_USER} can use sudo; choose an account dedicated to this application."
    fi
    [[ "$(id -u "${SERVICE_USER}")" -lt 1000 ]] \
        || fail "${SERVICE_USER} looks like a person's account (uid >= 1000); choose a dedicated one."
fi

CURRENT_USER="$(systemctl show "${WATCHTOWER_SERVICE_UNIT}" -p User --value 2>/dev/null || true)"
WITH_BRIDGE=0
[[ -n "$(systemctl show "${WATCHTOWER_BRIDGE_UNIT}" -p FragmentPath --value 2>/dev/null)" ]] && WITH_BRIDGE=1

storage="$(env_file_value "${ENV_FILE}" SURVEILLANCE_STORAGE)"
storage="${storage:-./data}"
[[ "${storage}" == /* ]] || storage="${APP_ROOT}/${storage}"
STORAGE_DIR="$(realpath -m -- "${storage}")"
database="$(env_file_value "${ENV_FILE}" SURVEILLANCE_DATABASE)"
DATABASE_DIR=""
if [[ -n "${database}" ]]; then
    [[ "${database}" == /* ]] || database="${APP_ROOT}/${database}"
    DATABASE_DIR="$(dirname -- "$(realpath -m -- "${database}")")"
fi
case "${STORAGE_DIR}" in
    /|/etc|/etc/*|/usr|/usr/*|/home|/root|/var|/opt|"${APP_ROOT}") fail "Refusing to hand ${STORAGE_DIR} to the service account." ;;
esac

printf 'Service account:  %s (now: %s)\n' "${SERVICE_USER}" "${CURRENT_USER:-not installed}"
printf 'Data directory:   %s\n' "${STORAGE_DIR}"
printf 'Restart rights:   %s%s\n' "${SERVICE_USER}" "${admin:+ and ${admin}}"
printf 'WhatsApp bridge:  %s\n' "$([[ ${WITH_BRIDGE} -eq 1 ]] && echo installed || echo "not installed")"

BACKUP_DIR="/var/backups/watchtower-$(date +%Y%m%d-%H%M%S)"
step "Backing up the current units, sudoers rule and cron job to ${BACKUP_DIR}"
install -d -m 0700 "${BACKUP_DIR}"
for file in "/etc/systemd/system/${WATCHTOWER_SERVICE_UNIT}" "/etc/systemd/system/${WATCHTOWER_RESTART_UNIT}" \
        "/etc/systemd/system/${WATCHTOWER_BRIDGE_UNIT}" /etc/sudoers.d/surveillance-camera \
        /etc/cron.d/surveillance-analytics; do
    [[ -e "${file}" ]] && cp -a "${file}" "${BACKUP_DIR}/"
done
stat -c '%U:%G %a %n' "${ENV_FILE}" "${STORAGE_DIR}" > "${BACKUP_DIR}/ownership.txt" 2>/dev/null || true

step "Creating the service account ${SERVICE_USER}"
ensure_service_user "${SERVICE_USER}"
info "$(id "${SERVICE_USER}")"

step "Stopping the application"
systemctl stop "${WATCHTOWER_SERVICE_UNIT}" || true
[[ "${WITH_BRIDGE}" -eq 1 ]] && { systemctl stop "${WATCHTOWER_BRIDGE_UNIT}" || true; }

step "Handing the data to ${SERVICE_USER}"
install -d -m 0700 "${STORAGE_DIR}"
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${STORAGE_DIR}"
chmod 0700 "${STORAGE_DIR}"
if [[ -n "${DATABASE_DIR}" && "${DATABASE_DIR}" != "${STORAGE_DIR}"* ]]; then
    install -d -m 0700 "${DATABASE_DIR}"
    chown -R "${SERVICE_USER}:${SERVICE_USER}" "${DATABASE_DIR}"
fi
info "${STORAGE_DIR}: $(stat -c '%U:%G %a' "${STORAGE_DIR}")"

step "Settings file"
set_env_value "${ENV_FILE}" WATCHTOWER_SERVICE_USER "${SERVICE_USER}"
chown "${admin:-root}:${SERVICE_USER}" "${ENV_FILE}"
chmod 0640 "${ENV_FILE}"
info "${ENV_FILE}: $(stat -c '%U:%G %a' "${ENV_FILE}") (WATCHTOWER_SERVICE_USER=${SERVICE_USER})"

step "Checking that ${SERVICE_USER} cannot change the code"
writable="$(find "${APP_ROOT}" -path "${STORAGE_DIR}" -prune -o \
    \( -user "${SERVICE_USER}" -o -perm -0002 \) ! -type l -print 2>/dev/null | head -5)"
if [[ -n "${writable}" ]]; then
    find "${APP_ROOT}" -path "${STORAGE_DIR}" -prune -o -perm -0002 ! -type l -exec chmod o-w {} +
    find "${APP_ROOT}" -path "${STORAGE_DIR}" -prune -o -user "${SERVICE_USER}" ! -type l \
        -exec chown "${admin:-root}" {} +
    info "Fixed: files outside the data directory were writable by ${SERVICE_USER}."
else
    info "OK: only ${STORAGE_DIR} belongs to ${SERVICE_USER}."
fi

step "Installing the units, sudoers rule and cron job for ${SERVICE_USER}"
install_service_files "${SERVICE_USER}" "${WITH_BRIDGE}" "${admin}"
info "Installed (previous copies in ${BACKUP_DIR})."

step "Starting the application"
started="$(date '+%Y-%m-%d %H:%M:%S')"
[[ "${WITH_BRIDGE}" -eq 1 ]] && systemctl restart "${WATCHTOWER_BRIDGE_UNIT}"
systemctl restart "${WATCHTOWER_SERVICE_UNIT}"
log="${STORAGE_DIR}/logs/surveillance.log"
for _ in $(seq 1 90); do
    sleep 1
    if curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/surveillance-camera/login 2>/dev/null | grep -q 200 \
        && [[ -f "${log}" ]] && awk -v since="${started}" 'substr($0, 1, 19) >= since' "${log}" \
            | grep -q "RTSP capture connected"; then
        info "Running as $(ps -o user= -p "$(systemctl show "${WATCHTOWER_SERVICE_UNIT}" -p MainPID --value)") and connected to the cameras."
        step "Done"
        info "To undo: copy the files in ${BACKUP_DIR} back, run systemctl daemon-reload,"
        info "restore the owners listed in ${BACKUP_DIR}/ownership.txt, and restart."
        exit 0
    fi
done
systemctl --no-pager status "${WATCHTOWER_SERVICE_UNIT}" | head -15 || true
journalctl -u "${WATCHTOWER_SERVICE_UNIT}" -n 30 --no-pager || true
fail "The application did not come back within 90 seconds. The previous files are in ${BACKUP_DIR}."
