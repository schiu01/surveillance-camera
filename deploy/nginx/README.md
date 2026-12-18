# GeoIP access restriction for nginx

Only visitors from allowed countries (Canada by default), this machine, and the local
network can reach the sites. Everyone else has the connection closed (`444`).
Let's Encrypt challenges under `/.well-known/acme-challenge/` stay open to every
country so certificate renewals keep working.

Requires the GeoIP2 module (`libnginx-mod-http-geoip2`) and the `geoip2` block in
`/etc/nginx/nginx.conf` that sets `$geoip2_country_code` (already present).

## Install

`scripts/deploy-nginx-security.sh` does everything, and is safe to run again:

```sh
sudo --preserve-env=MAXMIND_ACCOUNT_ID,MAXMIND_LICENSE_KEY scripts/deploy-nginx-security.sh
```

1. Backs up `/etc/nginx` to `/var/backups/nginx-<time>`.
2. Installs `geo-restrict.conf` (to `conf.d/`) and `geo-block.conf` (to `snippets/`),
   removes the old unused `$allowed_country` map from `nginx.conf`, and adds
   `include snippets/geo-block.conf;` to every server block with a real
   `server_name` (using `nginx_geo_edit.py`).
3. With `--domain NAME`, gets a Let's Encrypt certificate for the site that serves
   the surveillance app, with an HTTP to HTTPS redirect.
4. Installs `geoipupdate`, writes `/etc/GeoIP.conf` (mode 0600) and enables
   `geoipupdate-maxmind.timer`, which refreshes the GeoLite2 databases on Tuesdays
   and Fridays and reloads nginx. Needs a free MaxMind account; without the
   environment variables it asks for the account ID and license key.

Each nginx change is checked with `nginx -t` before reloading; if the check fails the
backup is restored and nginx keeps its previous configuration. Skip steps with
`--skip-geo`, `--skip-certbot` or `--skip-geoipupdate`; add `--restart-app` to restart
the surveillance app at the end.

## Allow more countries

Add a line per ISO country code to the `map $geoip2_country_code $geo_allowed_country`
block in `/etc/nginx/conf.d/geo-restrict.conf` (for example `US 1;`), then reload nginx.

## Check it

`/var/log/nginx/access_geoip.log` records each request's country. Blocked requests
are logged with status `444`:

```sh
grep ' 444 ' /var/log/nginx/access_geoip.log | tail
```
