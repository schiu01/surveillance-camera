# Watchtower fresh-server installation package

This package provisions a clean Ubuntu or Debian server with the Watchtower
application, Python environment, FFmpeg, Nginx reverse proxy, systemd services,
restart permissions, and daily analytics cron job. The WhatsApp bridge is
included by default as an optional channel; alert sending remains off until
enabled in the Configuration page.

The installer targets `/opt/surveillance_camera` and is for a **fresh
installation**, not an in-place upgrade. It refuses to overwrite an existing
application or `.env`. It does not import videos, SQLite history, camera
credentials, or the existing machine's Python environment.

## Build the portable package

From the project directory on a machine that has the source:

```sh
./installation/package.sh
```

This creates `installation/watchtower-surveillance-installation.tar.gz` (a build
output: it is not kept in git). The
archive contains the application source, deployment units, and installer, but
excludes `.env`, recordings/database (`data/`), virtual environments, installed
Node modules, linked WhatsApp session state, and YOLO `.pt` model files.

Copy the archive to the new Ubuntu/Debian server, then extract it as a regular
user:

```sh
mkdir -p ~/watchtower-install
tar -xzf watchtower-surveillance-installation.tar.gz -C ~/watchtower-install
cd ~/watchtower-install
```

Review the installer before running it. It installs OS packages and configures
system services, so it must run as root:

```sh
sudo ./installation/install.sh
```

The installer prompts for a Linux service account, recording/database
directory, whether to install the WhatsApp bridge, and the web login
credentials. Choose a strong password of at least 12 characters. It generates
a random Flask signing secret and writes these startup values to `.env`. No
camera, email, or WhatsApp credentials are included in the package.

### The service account

The application runs as a dedicated system account (default `watchtower`), never
as a person's login account: anyone who breaks into the application gets that
account's rights, so it must not have sudo, SSH keys or anyone's files. The
installer creates it with no login shell and a home in `/var/lib`, and adds it to
the `video` and `render` groups for the GPU and hardware video engines.

| Path | Owner | Why |
|---|---|---|
| Application code, `venv/` | root | the application cannot change what it runs |
| `.env` | root, group = service account, mode 0640 | readable, not writable |
| data directory | service account, mode 0700 | recordings, snapshots, database, logs |

The account is never written into the repository. The templates in `deploy/` say
`@SERVICE_USER@`, and the scripts fill it in from (first match wins) a `--user`
option or `WATCHTOWER_SERVICE_USER` variable, `WATCHTOWER_SERVICE_USER` in `.env`,
the account the installed service runs as, or `watchtower`
(`installation/service-user.sh`).

An installation that runs as a login account can be moved onto a dedicated one:

```sh
sudo installation/migrate-service-user.sh            # account "watchtower"
sudo installation/migrate-service-user.sh --user cams
```

It backs up the current units first, hands the data directory to the account,
reinstalls the units, sudoers rule and cron job, restarts the application and
checks that it reaches the cameras. The administrator who ran `sudo` keeps
ownership of the code and `.env`, and may still restart the application without
a password (`--admin none` to drop that).

## First use

1. Open `http://<server-ip>/surveillance-camera/` from a trusted network and
   sign in with the credentials selected during installation.
2. In **Configuration**, add each camera's RTSP details, tune detection and
   recording settings, and save. Camera credentials are stored in the
   application's protected SQLite database.
3. If WhatsApp was selected during installation, open **Configuration** and
   scan the bridge QR code using WhatsApp **Linked devices**. Enter a recipient
   number and explicitly enable WhatsApp alerts. Baileys is an unofficial
   client; WhatsApp changes may interrupt it or restrict the linked account.
4. Configure SMTP in **Configuration** if email alerts are wanted; enable the
   channel and desired camera/category/direction rules.
5. In **Notification schedule**, select the weekday/hour windows when either
   channel may send. Times use the server's local timezone and each selected
   hour applies for its full 60 minutes. The default allows every hour.
6. For internet-facing use, configure HTTPS at the reverse proxy and set
   `COOKIE_SECURE=1` in `/opt/surveillance_camera/.env`, then restart the app:

   ```sh
   sudo systemctl restart surveillance-camera.service
   ```

If the WhatsApp service reports a missing package or Node.js version error,
run the repair script from the extracted installation source:

```sh
sudo ./installation/repair-whatsapp-bridge.sh
```

It installs Node.js 20 from the NodeSource `nodistro` repository, installs
locked bridge dependencies (owned by root, like the rest of the code), and
restarts the unit.

The app and bridge listen only on loopback behind Nginx. The installer does not
open firewall ports. Allow HTTP/HTTPS only from the networks that should access
the camera dashboard, and do not expose the unencrypted HTTP login to the
public internet.

## Installed services and scheduled work

- `surveillance-camera.service`: one Gunicorn worker, eight request threads,
  camera capture, event recording, and the Flask UI.
- `surveillance-camera-restart.service`: bounded helper used by the
  Configuration page's restart action.
- `surveillance-camera-whatsapp-bridge.service` (if selected): loopback-only
  WhatsApp bridge. Pairing is separate and alert delivery is disabled until
  configured in the UI.
- Nginx: reverse proxy on port 80, including unbuffered long-lived MJPEG
  streams.
- `/etc/cron.d/surveillance-analytics`: daily analytics report snapshot.
- Application storage: the selected storage directory, defaulting to
  `/opt/surveillance_camera/data`.

Useful commands:

```sh
sudo systemctl status surveillance-camera.service
sudo journalctl -u surveillance-camera.service -f
sudo systemctl status surveillance-camera-whatsapp-bridge.service
sudo journalctl -u surveillance-camera-whatsapp-bridge.service -f
sudo nginx -t
```

The YOLO model is downloaded by Ultralytics on first startup if it is not
already cached. The installer installs the Python dependencies declared in
`requirements.txt`; the selected PyTorch wheel determines whether NVIDIA CUDA
inference is available. The application falls back to CPU when CUDA is not
available or the GPU is unsupported. Install an NVIDIA driver and a
PyTorch/CUDA build compatible with that driver and GPU if acceleration is
required, then verify with:

```sh
/opt/surveillance_camera/venv/bin/python -c \
  'import torch; print("CUDA available:", torch.cuda.is_available()); print(torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU inference")'
```

## Important constraints

- Supported installer platforms: Ubuntu and Debian with Python 3.10 or newer,
  systemd, and apt.
- Camera setup is intentionally done after installation in the UI; camera
  RTSP access must work from the server.
- Keep the generated `.env` private. Back up the SQLite database and recording
  storage separately; the fresh installation archive intentionally contains
  neither.
- The default Nginx site is disabled to make the Watchtower site the port-80
  default. Existing Nginx configurations on a non-fresh server may need manual
  integration; this installer is not an upgrade or migration tool.
- For NVIDIA/CUDA, check the installed PyTorch and driver compatibility on the
  target host. CPU-only installations work without a GPU.
- The WhatsApp service requires Node.js 20 or newer and a completed
  `npm ci --omit=dev` in `/opt/surveillance_camera/whatsapp-bridge`.
