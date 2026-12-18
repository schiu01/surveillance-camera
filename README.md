# Watchtower camera surveillance

A Flask application for continuous RTSP camera capture, motion-triggered YOLO
detection, annotated event clips, live MJPEG views, and a searchable recording
archive. Camera streams are read at their configured/main-stream resolution.
The interface includes camera status, date-level video/person/vehicle/animal
counts, event thumbnails, and browser playback with detected-object overlays.
The event archive includes a rolling server-local timeline histogram with 30-minute
video counts across a 48-hour window. The timeline ends one hour after the next
top-of-hour boundary (up to 2 hours ahead) and supports selecting up to 48 hours.
Historical dates remain available from the date cards. The Analytics page
charts activity by date, hour, and weekday, with camera, period, and detection
filters plus trend commentary. Selecting a detection category highlights its
hourly activity and the selected day's 30-minute bins; selecting a histogram
bar lists the recordings behind it.
Recordings removed by disk cleanup remain in the drillthrough history and are
identified as unavailable, while retained clips link directly to playback.


### Multi-camera live view

The Overview live monitor has three view modes:

- **Single** streams one camera as MJPEG (`/surveillance-camera/live/<camera_id>`).
- **Grid** shows several cameras side by side as separate tiles. Each tile polls
  that camera's latest snapshot (one request at a time, roughly every 0.7 s, and
  paused while the tab is hidden), so a large grid does not keep one Gunicorn
  thread busy per camera. Double-click a tile to open that camera on its own.
- **Stitched** combines the selected cameras into a single image on the server and
  sends it as one MJPEG stream (`/surveillance-camera/live-stitched`). The layout
  can be a grid, side by side, or stacked. Each tile is scaled to fit (with black
  bars where needed), labelled with the camera name, and shows "No signal" when
  that camera has no frame. Use this mode when bandwidth or browser connection
  limits matter, or to show the whole site on a wall display from one URL.

Choose which cameras appear in Grid and Stitched modes with the camera chips
below the heading. The mode, layout, and camera selection are saved in the
browser. The stitched stream accepts `camera` (repeatable or comma-separated,
up to 16 cameras; all cameras by default), `layout` (`grid`, `horizontal`, or
`vertical`), and `width` (maximum output width in pixels, 320–3840, default 1920).
`/surveillance-camera/api/live-stitched/snapshot` returns a single stitched JPEG
and accepts the same parameters.

Besides the built-in grid, side-by-side, and stacked arrangements, you can build
your own stitched layouts under **Configuration → Stitched layouts**. Choose a
canvas size (presets include 16:9, 21:9, 32:9 panorama, square, and portrait),
add camera tiles, drag them into place, resize them from the corner handle, and
crop each camera to the region you want. Each tile can fill (crop overflow), fit
inside (letterbox), or stretch. Edges snap to the canvas and to neighbouring
tiles, arrow keys nudge the selected tile (Shift+arrow resizes), and later tiles
draw on top of earlier ones. The editor background is an exact server-rendered
preview. Layouts save separately with **Save layouts**, apply immediately, and
appear in the Overview's Stitched **Layout** menu (`/live-stitched?layout_id=<id>`).
Removing a camera removes its tiles from saved layouts.

### Playback timeline

The **Playback** page is a Ring-style footage viewer for one camera at a time.
A fixed red playhead sits in the middle of a timeline; drag the timeline (or
scroll it) to move through time, tap to jump, and Ctrl+scroll or the 15m–24h
buttons to zoom. Labels use server local time.

- **Recordings** are drawn as blocks that span exactly the time they were
  recorded, coloured by what was detected (person, vehicle, animal/other).
  Dragging across one scrubs its video frame by frame. **Play** plays the clip
  and carries on into the next recording; speed is 1×–8×.
- **Between recordings**, the viewer shows the nearest **timeline snapshot**
  (the grey band on the timeline). Times with neither show "No footage".
- **Live** (or dragging to the right edge) switches to the live stream.
- Keyboard: Space plays/pauses, ←/→ step 15 seconds, Shift+←/→ jump between
  recordings, L goes live. **Go to date** jumps to a day and shows all 24 hours.
- The Overview recording dialog has **Open in Playback**, and
  `/surveillance-camera/playback?camera=<id>&t=<epoch seconds>` links to any moment.

Timeline snapshots are small JPEG stills each camera saves at a regular
interval (default every 15 s, 1280 px wide, kept 7 days), under
`SURVEILLANCE_STORAGE/snapshots/<camera>/<UTC date>/<UTC hour>/`. They use the
camera's corrected orientation and have no detection boxes. Configure them under
**Configuration → Timeline snapshots** (applies immediately); the panel shows
storage used and an estimate per day. Snapshots only exist from when this
feature was installed onward. The hourly disk cleanup removes snapshots past
their retention, and under space pressure removes whichever is older: the
oldest recording or the oldest hour of snapshots.

### Per-camera orientation and schedules

Each camera on the Configuration page has:

- **Image orientation**: rotate 90°, 180°, or 270°, and **straighten** by up to
  ±45° for a slightly tilted camera. Straightening rotates the picture without
  zooming: the frame keeps its size and aspect ratio, and the small corner gaps
  are filled with black. The correction is applied as soon as a frame is captured, so
  motion and object detection, hot zones, recordings, thumbnails, live views,
  snapshots, and stitched views all use the corrected picture. Check the hot zone
  again after changing orientation.
- **Recording schedule** and **Motion detection schedule**, each set to *Always on*,
  *Always off*, *On only during these times*, or *Off during these times*. A time
  window has a start, an end, and weekdays, in server local time. A window that
  ends earlier than it starts runs overnight (its weekday is the day it starts),
  and a window whose start equals its end covers the whole day.
  - With **recording off**, motion and object detection and alerts keep running,
    but no clips are saved. A clip in progress is closed when recording turns off.
  - With **motion detection off**, the camera runs no motion or object detection,
    so it neither alerts nor records. The live view keeps working.

Orientation and schedule changes apply to running cameras as soon as the
configuration is saved, with no restart needed. Schedules are checked every 15
seconds. The Overview camera list marks cameras whose schedule currently has
motion detection or recording off.

## Requirements

- Python 3.10+
- FFmpeg and ffprobe available on `PATH` (camera decoding, and event clips cut
  from the camera's own stream without re-encoding)
- RTSP access to each camera
- A supported YOLO model file (the default `yolov8n.pt` is downloaded by
  Ultralytics the first time the application starts)
- Nginx and Gunicorn for a production deployment

Reolink RLC-1212A and Lorex E841CAB RTSP paths can vary by firmware and
recorder/NVR configuration. Verify each camera's RTSP URL independently before
adding it. The included `.env.example` contains common path examples, not
guaranteed model-specific URLs.

## Fresh-server installation package

For a clean Ubuntu or Debian server, use the self-contained installer and
portable source archive in [`installation/README.md`](installation/README.md).
Build the archive with `./installation/package.sh`, copy it to the new server,
extract it, and run `sudo ./installation/install.sh`. The installer provisions
the app, Python dependencies, FFmpeg, Nginx, systemd units, analytics cron job,
and optionally the WhatsApp bridge.

## Install and configure

```sh
python3 -m venv venv
. venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Keep only startup secrets and paths in `.env`: `FLASK_SECRET_KEY`, `APP_USERNAME`,
`APP_PASSWORD`, and `SURVEILLANCE_STORAGE` (optionally `SURVEILLANCE_DATABASE`,
`COOKIE_SECURE`, and `CAMERA_HW_DECODE`; see [Video decoding](#video-decoding)). Use a long random Flask secret and a strong UI password.
The application automatically reads `.env` from the project directory.

On first startup, runtime settings and any legacy `CAMERAS_JSON` and detection
settings are imported into SQLite. After that migration, SQLite is authoritative.
After confirming the first startup, remove those migrated runtime values and
camera credentials from `.env`; keep only the startup secrets and paths listed
above.
Sign in and use **Configuration** to add multiple camera sources, tune recording
and detection behavior, and save changes. Use **Save & restart application** to
apply them; camera and model changes take effect after restart. Camera passwords
are not returned to the browser after saving. The SQLite database is restricted
to owner-only permissions because it stores camera configuration.

The Configuration page also supports email alerts through SMTP, including
STARTTLS, implicit TLS, optional authentication, and a configurable cooldown.
Enable alert categories and directions independently for each camera. A hot-zone
alert is sent when a selected person's or vehicle's bounding box intersects that
camera's configured rectangular image zone while its centroid is moving. A
stationary object in the zone and bounding-box resizing without centroid movement
do not trigger alerts.
Configure its left/top (X1/Y1) and right/bottom (X2/Y2) coordinates with sliders
from 0% to 100%, with the origin at the upper-left. Both the sample SVG and the
latest available camera frame update to show the zone; the camera preview refreshes
every five seconds for saved cameras with an available image. Vehicle alerts from the
lower-right rule also require the current bounding box to intersect the hot zone; the
rule still requires downward and rightward object-center movement. These are
image-based heuristics, not identity tracking, so tune the zone for each camera
and expect occasional false positives/negatives. SMTP passwords are stored in the protected SQLite
database, are never returned by the configuration API, and a blank password
field keeps the saved value.
Person alerts explicitly say that a person was detected. Use **Send test
message** in the WhatsApp section to send a one-off test to the entered
international-format number; this does not change alert enablement or cooldowns.

WhatsApp is an independent, opt-in alternative channel. It uses the unofficial
Baileys WhatsApp Web protocol client; it is not affiliated with or supported by
Meta, and WhatsApp changes may interrupt it or restrict the linked account.
Install Node.js 20 or newer, then install and start the local bridge (the
direct dependencies are pinned in `package-lock.json`):

```sh
cd /opt/surveillance_camera/whatsapp-bridge
npm ci --omit=dev
sudo install -m 0644 ../deploy/systemd/surveillance-camera-whatsapp-bridge.service /etc/systemd/system/surveillance-camera-whatsapp-bridge.service
sudo systemctl daemon-reload
sudo systemctl enable --now surveillance-camera-whatsapp-bridge.service
```

Sign in to Watchtower, open **Configuration**, and scan the displayed QR code
from WhatsApp **Linked devices**. The bridge stores its linked-device session in
`/var/lib/surveillance-camera-whatsapp`; the service keeps the bridge bound to
loopback. Set an international-format recipient number and enable WhatsApp
alerts to activate delivery. Email and WhatsApp have independent switches and
cooldowns; with both disabled, no notification is sent. Alert-setting changes
take effect immediately after saving; camera/model changes still require
restarting the camera application.
WhatsApp detection alerts include a small, low-quality JPEG thumbnail of the
camera frame alongside the alert text. If an alert frame cannot be encoded or
the bridge does not confirm the image attachment, the alert is not sent as a
text-only substitute. At most one WhatsApp alert per camera and object category
is queued during the configured cooldown, even when both hot-zone and
lower-right rules match.
Recording thumbnails show an "Alert sent" badge only when an email or WhatsApp
delivery succeeded for a detection captured during that clip. Deliveries are
tracked from the time this feature is installed; older clips do not have
historical delivery status.
The bridge must remain running for WhatsApp alerts to be delivered.
The Configuration page's weekly notification schedule controls when either
channel may send. It uses the server's local timezone and selects whole
hours (:00 through :59) separately for each weekday. By default all hours are
allowed. For example, select only Monday 01:00, 02:00, and 20:00 to limit
notifications to those three hours on Mondays. The **Allow night hours**
button enables 21:00–05:59 on all weekdays; **Allow morning hours** enables
07:00–11:59 on all weekdays. These quick selections preserve any other hours
already selected.

The YOLO model must include COCO class names (the standard Ultralytics pretrained
models do). Person and vehicle classes are recorded when movement is confirmed;
animal classes are recorded on the same movement criteria when **Record detected
animal movement** is enabled for that camera. Other classes are ignored. The
included animal labels cover COCO animals and common additional species for
custom models. Standard COCO models do not have a raccoon class, so detecting
raccoons reliably requires a model trained to recognize them. The date archive's
"other" count represents clips with animals. Choose an already-downloaded model
path in Configuration to avoid downloading weights at startup.

## Run

The camera workers run inside the Flask process. Run exactly one Gunicorn worker
to avoid opening duplicate camera streams; Gunicorn threads can serve concurrent
web requests:

```sh
venv/bin/gunicorn --workers 1 --threads 8 --graceful-timeout 2 --bind 127.0.0.1:8000 app:app
```

Configure Nginx to proxy the application to `127.0.0.1:8000`. Since live views
use MJPEG, disable proxy buffering for `/surveillance-camera/live/` and allow
long-lived requests. The app is mounted at `/surveillance-camera/`; `/` returns
HTTP 403. For Nginx, proxy this prefix without stripping it:

```nginx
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
```

Set `COOKIE_SECURE=1` when the site is served over HTTPS. Media and API routes
require signing in to the web interface.

### Start automatically with systemd

The startup script uses `/opt/surveillance_camera/venv`, reads application
settings from `/opt/surveillance_camera/.env`, and runs one Gunicorn worker.
Install and enable the included service:

```sh
sudo install -m 0644 deploy/systemd/surveillance-camera.service /etc/systemd/system/surveillance-camera.service
sudo systemctl daemon-reload
sudo systemctl enable --now surveillance-camera.service
```

To enable the Configuration page's restart action, install the narrowly scoped
restart helper unit and sudoers rule for the service account:

```sh
sudo install -o root -g root -m 0644 deploy/systemd/surveillance-camera-restart.service /etc/systemd/system/surveillance-camera-restart.service
sudo systemctl daemon-reload
sudo install -o root -g root -m 0440 deploy/sudoers/surveillance-camera /etc/sudoers.d/surveillance-camera
sudo visudo -cf /etc/sudoers.d/surveillance-camera
```

On hosts that use an NVIDIA GPU, stop unattended-upgrades from updating
the NVIDIA driver. A driver upgrade without a reboot leaves the old kernel
module loaded, which breaks CUDA until the machine restarts. Upgrade these
packages by hand and reboot right after:

```sh
sudo install -o root -g root -m 0644 deploy/apt/51unattended-upgrades-nvidia /etc/apt/apt.conf.d/51unattended-upgrades-nvidia
```

The service unit stops Gunicorn workers in the service cgroup and limits
graceful shutdown to five seconds; Gunicorn gives active streaming requests two
seconds before closing them. This prevents live MJPEG viewers from holding a
command-line `systemctl restart surveillance-camera.service` open indefinitely.
After changing the unit, install it again and reload systemd:

```sh
sudo install -m 0644 deploy/systemd/surveillance-camera.service /etc/systemd/system/surveillance-camera.service
sudo systemctl daemon-reload
```

The helper delays the restart briefly and runs in its own systemd unit so the
requesting web process can return before it is stopped. The sudoers rule only
permits starting that fixed helper unit. Update its account if the main systemd
unit runs as a different user. Without these files installed, saving
configuration still works, but restarting must be done manually.

Check service status and logs with:

```sh
sudo systemctl status surveillance-camera.service
sudo journalctl -u surveillance-camera.service -f
```

The unit runs as the `chius` account; update `User` and `Group` in the unit if
the application files, `.env`, or data directory belong to a different account.
Application logs are also written to the configured storage directory.

## Video decoding

Each camera's stream is decoded by its own decoder process, which drops frames down
to the capture rate before they reach Python and sends two copies of each kept
frame: one at full resolution (live view, snapshots, thumbnails), and one at most
1280 px wide for motion and object detection. Detection boxes are scaled back to
full resolution. Recordings do not use these frames: they are copied straight from
the camera's stream.

`CAMERA_HW_DECODE` in `.env` chooses where decoding happens:

- `auto` (default): the best hardware decoder available, else the CPU.
  - On a Jetson, the hardware video decoder (NVDEC) through GStreamer
    (`surveillance/gst_decode.py`, run with the system `python3`, which needs the
    `python3-gi` and NVIDIA GStreamer packages that JetPack installs). FFmpeg cannot
    use NVDEC on a Jetson.
  - On other NVIDIA GPUs, FFmpeg's CUDA decoders (NVDEC and `scale_cuda`).

  If hardware decoding produces no frames but CPU decoding works, the camera uses the
  CPU for 10 minutes and then tries the hardware again.
- `cpu`: always decode on the CPU with FFmpeg.

On a Jetson, more of the work runs on the board's fixed-function engines:

- The VIC engine scales the full frame to at most `LIVE_FRAME_MAX_WIDTH` pixels wide
  (default 1920; 0 keeps the camera's resolution), so the CPU never copies 4K frames.
  Hot zones are stored as fractions of the frame, so they are unaffected.
- The NVJPG engine encodes the live picture straight from the decoder's memory
  while someone watches, for frames with no detection boxes to draw and cameras
  with no rotation or straightening. Other live frames are encoded by the
  application (on the GPU when CUDA is available).

The application also avoids per-frame work nobody needs. Frames stay in YUV until
something asks for them: the small frame only while motion detection is on, the
full frame only for the live view, a due snapshot, or an alert or clip thumbnail.
The live picture (a JPEG of every frame, with detection boxes) is made only while a
browser has asked for it in the last 5 seconds.

On a Jetson Orin Nano with a 4512x2512 H.265 and a 4K H.264 camera, whole-board power
went as follows (average CPU load in brackets):

| | Nobody watching | Both live views open |
|---|---|---|
| FFmpeg CPU decoding, 4K frames | 12.2 W (56%) | not measured |
| NVDEC, 4K frames | 6.9 W (23%) | 12.4 W (46%) |
| NVDEC, 1920 px frames, NVJPG live view | 6.4 W (16%) | 7.1 W (26%) |

On a desktop GTX 1070 with two 4K/11 MP H.265 cameras, by contrast, GPU decoding
saved about 0.55 CPU core but raised GPU power from about 11 W to about 37 W, so
`cpu` used less power overall there. The Health page shows which decoder each
camera is using. Restart the application after changing the setting.

## Recording and audio behavior

- Motion detection runs continuously; YOLO inference is only run when motion is
  present or an event is active.
- The application checks the installed PyTorch architectures against the GPU's
  compute capability, including CUDA-compatible minor-version binaries (for
  example, `sm_60` on an `sm_61` GPU). Unsupported GPUs use CPU inference; if a
  CUDA kernel-compatibility error still occurs, inference retries on CPU and
  remains on CPU for subsequent frames.
- An event includes at least three seconds of pre-roll and continues
  recording only after a person, vehicle, or enabled animal is confirmed moving
  in its tracked bounding box. Movement elsewhere in the frame, such as
  wind-driven shadows, does not start a clip. Once recording starts, any
  qualifying object detection keeps the clip open, including when the object
  stops moving. Recording ends after no qualifying object is detected for the
  configured disappearance grace period (three seconds by default, with a
  three-second minimum). Configure this duration on the Configuration page;
  it allows brief missed detections without cutting off an object still in view.
  A clip also ends ten seconds after its initial trigger if the object remains
  visible, or sooner if the configured maximum length is reached. The maximum
  length is configurable up to 25 seconds, including the pre-roll.
- Email and WhatsApp alerts use the same person/vehicle movement tracking before
  applying the configured direction, camera, and schedule rules.
- The live monitor can stop and restart its browser stream without stopping
  camera capture, object detection, or event recording.
- Event videos are cut from the camera's own stream without decoding or
  re-encoding: a background FFmpeg per camera copies the RTSP stream into
  two-second MPEG-TS segments under `SURVEILLANCE_STORAGE/.tmp/segments/`
  (the last two minutes are kept), and a clip joins the segments that cover the
  event into an MP4. Clips keep the camera's resolution, frame rate, and codec,
  and cost almost no CPU. That buffer runs only while both recording and motion
  detection are scheduled on, and holds one extra RTSP session per camera.
- A clip starts at the camera keyframe at or before the pre-roll, so set the
  camera's I-frame (keyframe) interval to about two seconds; a long interval
  makes clips start well before the event. The Health page shows each camera's
  interval.
- Detection boxes are then drawn into each saved clip in the background: a
  low-priority worker runs every frame through the object detector, draws the
  boxes, re-encodes the clip as H.264 (which every browser plays) and replaces
  the file. The Overview page shows "Processing video…" on a recording until
  that finishes; it can be played meanwhile, without boxes. Annotated clips are
  scaled to at most `RECORDING_OVERLAY_WIDTH` pixels wide (default 2560); set it
  to `0` to keep the camera's original video without boxes. Unfinished clips
  are picked up again after a restart, and the Health page shows the backlog.
  On a Jetson Orin Nano a 10-second 4.5K clip takes about 13 seconds.
- Rotation is stored as MP4 display rotation, which browsers apply (and which
  the box overlay bakes in); the straighten setting is not applied to
  recordings.
- With the overlay off, H.265 (HEVC) cameras produce H.265 clips (tagged
  `hvc1`), which play in Safari and Edge and in Chrome where hardware HEVC
  decoding is available, but not in most Firefox versions.
- The camera's audio track is included when the camera provides one (AAC is
  copied; other audio is converted to AAC). Disable audio from the
  Configuration page to leave it out.
- OpenCV RTSP capture uses TCP by default to reduce packet loss and corrupted
  HEVC frames. HEVC decoder warnings can still indicate a camera/network stream
  issue; consider selecting H.264 in the camera/NVR if the feed continues to
  lose frames.
- Event metadata is stored in SQLite and clips/thumbnails are saved under
  `SURVEILLANCE_STORAGE/<camera-id>/<server-local-date>/`.
- Application logs are written to `SURVEILLANCE_STORAGE/logs/surveillance.log`,
  rotated daily at server-local midnight, and retained for seven daily files total
  (the active file plus six archives). This includes HTTP request method/path,
  response status and duration, plus camera connect/reconnect and periodic
  capture-health messages. Query strings and camera credentials are not logged.
  Nginx access logs remain separate and need their own rotation configuration.
- Inference, camera capture, stream buffering, and event finalization run
  asynchronously from web request handlers.

The Overview page reports the current resident memory used by its application
process. The three-second pre-roll is held as compressed frames in memory, so
memory use scales with the number and resolution of cameras. Tune capture rate
from the Configuration page if necessary. The `yolov8n.pt` model is a starting
point for detection; supported GPUs use half-precision inference automatically,
while CPU inference remains full precision.

## Disk-space cleanup

The application does not delete recordings during normal requests. A scheduled
cleanup checks the filesystem containing `SURVEILLANCE_STORAGE` and, at or above
the **start** level, removes the oldest recorded events (video and thumbnail,
plus their database entries) until usage falls to the **target** level.
Optionally, it also deletes recordings older than a maximum age, whatever the
disk usage. Removed recordings stay in Analytics history, marked as unavailable.
If every recording is removed and usage is still above the target, the run
reports it and logs a warning.

Configure it under **Configuration → Disk cleanup** (stored in SQLite, applies
from the next run, no restart needed):

| Setting | Default | Range |
| --- | --- | --- |
| Run scheduled cleanup every hour | on | Turning it off makes the hourly job skip; it still records the check. |
| Start cleanup at (% disk used) | 90% | 50–99% |
| Clean down to (% disk used) | 70% | 10% up to 5 points below the start level |
| Delete recordings older than (days) | 0 (never) | 0–3650 |

The panel shows current disk usage against those levels, plus the last run and
the last run that actually removed files. For each it gives the time, trigger,
files and recordings removed, space freed, and disk used before and after. A
**Recent runs** table lists the last 20 runs; SQLite keeps the most recent 500.
**Run cleanup now** starts a manual run using the saved settings, even if the
scheduled cleanup is turned off. A lock file (`SURVEILLANCE_STORAGE/.cleanup.lock`)
ensures a manual run and the hourly job never overlap.

Schedule the hourly task using the same environment variables as the Gunicorn
service:

```cron
15 * * * * cd /opt/surveillance_camera && . venv/bin/activate && python -m surveillance
```

The task is safe to run repeatedly; media outside the configured storage
directory is never deleted.

### Daily activity report and trend history

The Analytics page combines retained events with immutable daily snapshots
stored in SQLite. The snapshots preserve per-camera daily counts, category
activity, and hourly distribution after old clips are removed during storage
cleanup. Trend commentary compares the average daily recordings in the two
halves of the selected period; it appears once snapshots cover both halves.
Individual recording metadata is also retained for histogram drillthrough.
Existing events are indexed on startup; subsequent disk cleanup preserves their
camera, timestamp, duration, and detection counts while removing media.

A daily cron job also writes a current overall JSON report to
`SURVEILLANCE_STORAGE/reports/surveillance-analytics.json`. Install the cron
entry with:

```sh
sudo install -m 0644 deploy/cron/surveillance-analytics /etc/cron.d/surveillance-analytics
```

The scheduled job snapshots the previous complete server-local day at 00:10
server time. Reported hour and weekday distributions use server-local time.
Event timestamps remain stored as UTC instants; dates, times, and analytics
are converted using the server timezone. Configure the `chius` account
and application paths in the cron file if the deployment uses different
values. You can also generate a report manually with
`venv/bin/python -m surveillance.report`.
On first startup after this timezone change, existing daily snapshots are
rebuilt from preserved event history using the server-local calendar.
