#!/usr/bin/env bash
# Install (or update after a change) the systemd units, the restart-only sudoers rule and
# the nightly report cron job from deploy/, for the application's service account.
#
# Usage:  sudo installation/install-services.sh [--user NAME] [--admin NAME] [--enable]
#   --user NAME   the service account (default: see installation/service-user.sh)
#   --admin NAME  an administrator who may also restart the application without a password
#   --enable      also enable and start the application (and the WhatsApp bridge, if
#                 its unit is installed)
#
# The account must already exist and own the data directory; to move an installation
# off a login account, use installation/migrate-service-user.sh instead.

set -Eeuo pipefail
# shellcheck source=installation/service-user.sh
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/service-user.sh"

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

explicit_user="" admin="" enable=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --user) explicit_user="${2:-}"; shift 2 ;;
        --admin) admin="${2:-}"; shift 2 ;;
        --enable) enable=1; shift ;;
        -h|--help) sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "Unknown option: $1 (see --help)" ;;
    esac
done
[[ "${EUID}" -eq 0 ]] || fail "Run as root: sudo $0"

SERVICE_USER="$(resolve_service_user "${explicit_user}")" || exit 1
id "${SERVICE_USER}" >/dev/null 2>&1 || fail "Account ${SERVICE_USER} does not exist (installation/migrate-service-user.sh creates it)."
if id -nG "${SERVICE_USER}" | grep -qwE "sudo|wheel|admin"; then
    fail "${SERVICE_USER} can use sudo; the application needs an account dedicated to it."
fi

with_bridge=0
[[ -n "$(systemctl show "${WATCHTOWER_BRIDGE_UNIT}" -p FragmentPath --value 2>/dev/null)" ]] && with_bridge=1
install_service_files "${SERVICE_USER}" "${with_bridge}" "${admin}"
printf 'Installed the units, sudoers rule and cron job for %s.\n' "${SERVICE_USER}"
if [[ "${enable}" -eq 1 ]]; then
    systemctl enable --now "${WATCHTOWER_SERVICE_UNIT}"
    [[ "${with_bridge}" -eq 1 ]] && systemctl enable --now "${WATCHTOWER_BRIDGE_UNIT}"
fi
printf 'Restart to apply: sudo systemctl restart %s\n' "${WATCHTOWER_SERVICE_UNIT}"
