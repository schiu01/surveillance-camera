# Shared by the installation scripts: which Linux account runs Watchtower, and how the
# deploy/ templates are installed for it. Source this file; it defines functions only.
#
# The account is never hard-coded. It is chosen, first match wins, from:
#   1. an explicit value (a --user option or the WATCHTOWER_SERVICE_USER variable),
#   2. WATCHTOWER_SERVICE_USER in the application's .env,
#   3. the User= of the installed surveillance-camera.service,
#   4. the default, "watchtower".
#
# The templates in deploy/ say @SERVICE_USER@ wherever the account belongs.

WATCHTOWER_APP_ROOT="${WATCHTOWER_APP_ROOT:-/opt/surveillance_camera}"
WATCHTOWER_DEFAULT_USER="watchtower"
WATCHTOWER_SERVICE_UNIT="surveillance-camera.service"
WATCHTOWER_RESTART_UNIT="surveillance-camera-restart.service"
WATCHTOWER_BRIDGE_UNIT="surveillance-camera-whatsapp-bridge.service"

# Print the value of KEY from an env file (no shell evaluation of the file).
env_file_value() {
    local file="$1" key="$2"
    [[ -r "${file}" ]] || return 0
    sed -n -E "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*//p" "${file}" \
        | tail -n 1 | sed -E "s/^\"(.*)\"\$/\1/; s/^'(.*)'\$/\1/"
}

valid_service_user() {
    [[ "$1" =~ ^[a-z_][a-z0-9_-]{0,31}$ && "$1" != "root" ]]
}

# resolve_service_user [explicit]: print the account to use.
resolve_service_user() {
    local user="${1:-${WATCHTOWER_SERVICE_USER:-}}"
    if [[ -z "${user}" ]]; then
        user="$(env_file_value "${WATCHTOWER_APP_ROOT}/.env" WATCHTOWER_SERVICE_USER)"
    fi
    if [[ -z "${user}" ]] && command -v systemctl >/dev/null 2>&1; then
        user="$(systemctl show "${WATCHTOWER_SERVICE_UNIT}" -p User --value 2>/dev/null || true)"
    fi
    user="${user:-${WATCHTOWER_DEFAULT_USER}}"
    if ! valid_service_user "${user}"; then
        printf 'ERROR: "%s" is not a valid service account (lower-case letters, digits, _ and -; not root).\n' \
            "${user}" >&2
        return 1
    fi
    printf '%s\n' "${user}"
}

# Create a locked system account for the application if it does not exist yet. It gets
# no login shell and its own home under /var/lib (libraries keep caches and settings
# there), and joins the groups that may use the GPU and the hardware video engines.
ensure_service_user() {
    local user="$1" home="/var/lib/$1" group
    if ! id "${user}" >/dev/null 2>&1; then
        useradd --system --user-group --home-dir "${home}" --create-home \
            --shell /usr/sbin/nologin --comment "Watchtower surveillance" "${user}"
    fi
    for group in video render; do
        if getent group "${group}" >/dev/null 2>&1; then
            usermod -a -G "${group}" "${user}"
        fi
    done
}

# render_template SRC DEST USER [MODE]: copy a deploy/ template with the account filled in.
render_template() {
    local source="$1" destination="$2" user="$3" mode="${4:-0644}" temporary
    valid_service_user "${user}" || { printf 'ERROR: invalid service account "%s".\n' "${user}" >&2; return 1; }
    temporary="$(mktemp "${destination}.XXXXXX")"
    sed "s/@SERVICE_USER@/${user}/g" "${source}" > "${temporary}"
    if grep -q "@SERVICE_USER@" "${temporary}"; then
        rm -f "${temporary}"
        printf 'ERROR: %s still has an unfilled @SERVICE_USER@.\n' "${source}" >&2
        return 1
    fi
    chmod "${mode}" "${temporary}"
    mv -f "${temporary}" "${destination}"
}

# install_sudoers USER [ADMIN]: let the account (and optionally an administrator) restart
# the application, and nothing else.
install_sudoers() {
    local user="$1" admin="${2:-}" target="/etc/sudoers.d/surveillance-camera" temporary
    temporary="$(mktemp /etc/sudoers.d/.surveillance-camera.XXXXXX)"
    sed "s/@SERVICE_USER@/${user}/g" "${WATCHTOWER_APP_ROOT}/deploy/sudoers/surveillance-camera" > "${temporary}"
    if [[ -n "${admin}" && "${admin}" != "${user}" ]]; then
        valid_service_user "${admin}" || { rm -f "${temporary}"; printf 'ERROR: invalid admin account "%s".\n' "${admin}" >&2; return 1; }
        sed "s/@SERVICE_USER@/${admin}/g" "${WATCHTOWER_APP_ROOT}/deploy/sudoers/surveillance-camera" >> "${temporary}"
    fi
    chmod 0440 "${temporary}"
    if ! visudo -cf "${temporary}" >/dev/null; then
        rm -f "${temporary}"
        printf 'ERROR: the generated sudoers rule failed visudo; nothing was changed.\n' >&2
        return 1
    fi
    mv -f "${temporary}" "${target}"
}

# install_service_files USER WITH_BRIDGE(0|1) [ADMIN]: units, sudoers rule and cron job.
install_service_files() {
    local user="$1" with_bridge="$2" admin="${3:-}" unit
    for unit in "${WATCHTOWER_SERVICE_UNIT}" "${WATCHTOWER_RESTART_UNIT}"; do
        render_template "${WATCHTOWER_APP_ROOT}/deploy/systemd/${unit}" "/etc/systemd/system/${unit}" "${user}"
    done
    if [[ "${with_bridge}" -eq 1 ]]; then
        render_template "${WATCHTOWER_APP_ROOT}/deploy/systemd/${WATCHTOWER_BRIDGE_UNIT}" \
            "/etc/systemd/system/${WATCHTOWER_BRIDGE_UNIT}" "${user}"
    fi
    install_sudoers "${user}" "${admin}"
    render_template "${WATCHTOWER_APP_ROOT}/deploy/cron/surveillance-analytics" \
        /etc/cron.d/surveillance-analytics "${user}"
    systemctl daemon-reload
}

# set_env_value FILE KEY VALUE: add or replace KEY=VALUE in an env file, keeping its mode.
set_env_value() {
    local file="$1" key="$2" value="$3"
    if grep -q -E "^[[:space:]]*${key}[[:space:]]*=" "${file}"; then
        sed -i -E "s|^[[:space:]]*${key}[[:space:]]*=.*\$|${key}=${value}|" "${file}"
    else
        printf '%s=%s\n' "${key}" "${value}" >> "${file}"
    fi
}
