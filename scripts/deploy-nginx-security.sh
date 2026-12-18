#!/usr/bin/env bash
# Deploy the nginx security fixes found in the configuration review:
#
#   1. GeoIP restriction: only Canada, this machine and the local network reach the
#      sites (Let's Encrypt challenges stay open). Replaces the old, unused and
#      inverted $allowed_country map.
#   2. HTTPS for the site given with --domain, if it serves the surveillance app (and
#      its login) over plain HTTP.
#   3. Automatic MaxMind GeoLite2 updates (twice a week), so the country lookups
#      do not go stale.
#   4. Optionally, restart the surveillance app to load its latest code.
#
# Usage:
#   sudo scripts/deploy-nginx-security.sh [options]
#
# Options:
#   --skip-geo           do not install the GeoIP restriction
#   --domain NAME        request a certificate for NAME (also CERT_DOMAIN=NAME);
#                        without it the certificate step is skipped
#   --skip-certbot       do not request a certificate
#   --skip-geoipupdate   do not set up GeoLite2 database updates
#   --restart-app        restart the surveillance app at the end
#   -h, --help           show this help
#
# MaxMind credentials (free account: https://www.maxmind.com/en/geolite2/signup) come
# from MAXMIND_ACCOUNT_ID and MAXMIND_LICENSE_KEY, an existing /etc/GeoIP.conf, or a
# prompt. Pass them through sudo with:  sudo --preserve-env=MAXMIND_ACCOUNT_ID,MAXMIND_LICENSE_KEY ...
#
# Every step can be run again safely. nginx is backed up first; if its configuration
# test fails, the backup is restored and nginx keeps running the old configuration.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NGINX_DIR="${NGINX_DIR:-/etc/nginx}"   # overridable for testing
EDITOR_SCRIPT="${REPO_DIR}/deploy/nginx/nginx_geo_edit.py"
CERT_DOMAIN="${CERT_DOMAIN:-}"
MAXMIND_DIR=/var/maxmind
GEOIP_CONF=/etc/GeoIP.conf

do_geo=1 do_certbot=1 do_geoipupdate=1 do_restart=0
arguments=("$@")
for index in "${!arguments[@]}"; do
    argument="${arguments[${index}]}"
    if [ "${argument}" = "--domain" ]; then
        CERT_DOMAIN="${arguments[$((index + 1))]:-}"
        continue
    fi
    [ "${index}" -gt 0 ] && [ "${arguments[$((index - 1))]}" = "--domain" ] && continue
    case "${argument}" in
        --skip-geo) do_geo=0 ;;
        --skip-certbot) do_certbot=0 ;;
        --skip-geoipupdate) do_geoipupdate=0 ;;
        --restart-app) do_restart=1 ;;
        -h|--help) sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown option: ${argument} (see --help)" >&2; exit 2 ;;
    esac
done

step() { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '    WARNING: %s\n' "$*" >&2; }

if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root: sudo $0 $*" >&2
    exit 1
fi
for command in nginx python3 systemctl; do
    command -v "${command}" >/dev/null || { echo "Missing required command: ${command}" >&2; exit 1; }
done

BACKUP_DIR="${BACKUP_ROOT:-/var/backups}/nginx-$(date +%Y%m%d-%H%M%S)"

backup_nginx() {
    if [ ! -d "${BACKUP_DIR}" ]; then
        mkdir -p "$(dirname "${BACKUP_DIR}")"
        cp -a "${NGINX_DIR}" "${BACKUP_DIR}"
        info "Backed up ${NGINX_DIR} to ${BACKUP_DIR}"
    fi
}

# Test the configuration and reload, or put the backup back and stop.
test_and_reload_nginx() {
    if nginx -t 2>&1 | sed 's/^/    /'; then
        systemctl reload nginx
        info "nginx reloaded."
    else
        warn "nginx rejected the new configuration; restoring ${BACKUP_DIR}."
        rm -rf "${NGINX_DIR}"
        cp -a "${BACKUP_DIR}" "${NGINX_DIR}"
        nginx -t >/dev/null 2>&1 && info "Previous configuration restored (nginx was not reloaded)."
        exit 1
    fi
}

# nginx.conf plus the real files behind sites-enabled/.
nginx_site_files() {
    printf '%s\n' "${NGINX_DIR}/nginx.conf"
    for link in "${NGINX_DIR}"/sites-enabled/*; do
        [ -e "${link}" ] && readlink -f "${link}"
    done
}

add_geo_includes() {
    local files=()
    mapfile -t files < <(nginx_site_files)
    python3 -I "${EDITOR_SCRIPT}" add-include "${files[@]}"
}

# 1. GeoIP restriction --------------------------------------------------------------------
if [ "${do_geo}" -eq 1 ]; then
    step "Installing the GeoIP restriction (allowed: Canada, this machine, local network)"
    [ -f "${NGINX_DIR}/modules-enabled/50-mod-http-geoip2.conf" ] \
        || { echo "The nginx GeoIP2 module is not enabled (apt install libnginx-mod-http-geoip2)." >&2; exit 1; }
    [ -s "${MAXMIND_DIR}/GeoLite2-Country.mmdb" ] \
        || { echo "Missing ${MAXMIND_DIR}/GeoLite2-Country.mmdb." >&2; exit 1; }
    backup_nginx
    install -o root -g root -m 0644 "${REPO_DIR}/deploy/nginx/geo-restrict.conf" "${NGINX_DIR}/conf.d/geo-restrict.conf"
    install -o root -g root -m 0644 "${REPO_DIR}/deploy/nginx/geo-block.conf" "${NGINX_DIR}/snippets/geo-block.conf"
    info "Installed conf.d/geo-restrict.conf and snippets/geo-block.conf"
    python3 -I "${EDITOR_SCRIPT}" remove-old-map "${NGINX_DIR}/nginx.conf"
    add_geo_includes
    test_and_reload_nginx
fi

# 2. HTTPS for the surveillance site -------------------------------------------------------
if [ "${do_certbot}" -eq 1 ] && [ -z "${CERT_DOMAIN}" ]; then
    step "HTTPS"
    info "No --domain given; skipping the certificate step."
elif [ "${do_certbot}" -eq 1 ]; then
    [[ "${CERT_DOMAIN}" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "Invalid --domain: ${CERT_DOMAIN}" >&2; exit 2; }
    step "HTTPS for ${CERT_DOMAIN}"
    if ! command -v certbot >/dev/null; then
        warn "certbot is not installed; skipping (apt install certbot python3-certbot-nginx)."
    elif certbot certificates -d "${CERT_DOMAIN}" 2>/dev/null | grep -q "Domains:.*${CERT_DOMAIN}"; then
        info "A certificate for ${CERT_DOMAIN} already exists."
    else
        backup_nginx
        # certbot adds the 443 listener and an HTTP->HTTPS redirect, and undoes its own
        # changes if validation fails (for example when port 80 is not reachable).
        if certbot --nginx --non-interactive --redirect --cert-name "${CERT_DOMAIN}" -d "${CERT_DOMAIN}"; then
            info "Certificate installed; ${CERT_DOMAIN} now redirects to HTTPS."
        else
            warn "certbot could not get a certificate for ${CERT_DOMAIN}; the site stays on HTTP."
            warn "Check that DNS for ${CERT_DOMAIN} points here and port 80 is forwarded."
        fi
    fi
    # certbot creates a new redirect server block; give it the GeoIP check too.
    if [ "${do_geo}" -eq 1 ] || [ -f "${NGINX_DIR}/snippets/geo-block.conf" ]; then
        backup_nginx
        add_geo_includes
    fi
    test_and_reload_nginx
fi

# 3. GeoLite2 database updates -------------------------------------------------------------
if [ "${do_geoipupdate}" -eq 1 ]; then
    step "Automatic MaxMind GeoLite2 updates"
    if ! command -v geoipupdate >/dev/null; then
        info "Installing geoipupdate..."
        apt-get install -y -q geoipupdate >/dev/null
    fi
    account_id="${MAXMIND_ACCOUNT_ID:-}"
    license_key="${MAXMIND_LICENSE_KEY:-}"
    if [ -z "${account_id}" ] && [ -f "${GEOIP_CONF}" ]; then
        account_id="$(awk '$1 == "AccountID" {print $2}' "${GEOIP_CONF}")"
        license_key="$(awk '$1 == "LicenseKey" {print $2}' "${GEOIP_CONF}")"
        [ "${license_key}" = "000000000000" ] && account_id="" license_key=""   # package placeholder
    fi
    if [ -z "${account_id}" ] && [ -t 0 ]; then
        read -r -p "    MaxMind account ID (blank to skip): " account_id
        [ -n "${account_id}" ] && { read -r -s -p "    MaxMind license key: " license_key; echo; }
    fi
    if [ -z "${account_id}" ] || [ -z "${license_key}" ]; then
        warn "No MaxMind credentials; GeoLite2 updates are not set up."
        warn "Create a free account at https://www.maxmind.com/en/geolite2/signup and run this again."
    else
        umask 077
        cat > "${GEOIP_CONF}" <<EOF
# Written by ${REPO_DIR}/scripts/deploy-nginx-security.sh
AccountID ${account_id}
LicenseKey ${license_key}
EditionIDs GeoLite2-Country GeoLite2-City
DatabaseDirectory ${MAXMIND_DIR}
EOF
        umask 022
        chmod 0600 "${GEOIP_CONF}"
        install -o root -g root -m 0644 "${REPO_DIR}/deploy/systemd/geoipupdate-maxmind.service" /etc/systemd/system/
        install -o root -g root -m 0644 "${REPO_DIR}/deploy/systemd/geoipupdate-maxmind.timer" /etc/systemd/system/
        systemctl daemon-reload
        systemctl enable --now geoipupdate-maxmind.timer >/dev/null
        info "Downloading the current databases..."
        if systemctl start geoipupdate-maxmind.service; then
            info "Databases updated: $(ls -l --time-style=+%F "${MAXMIND_DIR}"/*.mmdb | awk '{print $7, $6}' | tr '\n' ' ')"
            info "Updates run Tuesdays and Fridays: $(systemctl list-timers geoipupdate-maxmind.timer --no-legend | awk '{print $1, $2, $3}')"
        else
            warn "The first download failed; check the credentials: journalctl -u geoipupdate-maxmind.service"
        fi
    fi
fi

# 4. Surveillance app ----------------------------------------------------------------------
if [ "${do_restart}" -eq 1 ]; then
    step "Restarting the surveillance app"
    systemctl start --no-block surveillance-camera-restart.service
    info "Restart requested; it takes about 30 seconds to reconnect to the cameras."
fi

step "Done"
if [ -d "${BACKUP_DIR}" ]; then
    info "Previous nginx configuration: ${BACKUP_DIR}"
fi
info "Blocked visitors are logged with status 444:  grep ' 444 ' /var/log/nginx/access_geoip.log | tail"
