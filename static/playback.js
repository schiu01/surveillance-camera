// Playback: a Ring-style viewer. Drag the timeline under a fixed playhead; recordings play
// across the span they were recorded, and gaps show the nearest timeline snapshot.
(() => {
  const appBase = document.body.dataset.appBase;
  const timeZone = document.body.dataset.timezone || undefined;
  const $ = selector => document.querySelector(selector);
  const video = $("#pb-video");
  const image = $("#pb-image");
  const empty = $("#pb-empty");
  const canvas = $("#pb-timeline");
  const context = canvas.getContext("2d");
  const playButton = $("#pb-play");
  const badge = $("#pb-badge");
  const SECOND = 1000;
  const MINUTE = 60 * SECOND;
  const HOUR = 60 * MINUTE;
  const LIVE_TOLERANCE = 10 * SECOND;
  const FETCH_LIMIT = 48 * HOUR;
  const COLORS = {
    person: "#5da6ff",
    vehicle: "#e4a45f",
    animal: "#61d6a5",
    motion: "#8e9aab",
    snapshot: "#3a4656",
    future: "#0b0f15",
    tick: "#3b4757",
    label: "#8997a9",
    playhead: "#ff7373",
    background: "#10161e",
  };

  const state = {
    cameras: [],
    cameraId: "",
    playhead: Date.now(),
    span: HOUR,
    live: true,
    playing: false,
    muted: true,
    speed: 1,
    recordings: new Map(),   // id -> recording (times in ms)
    sortedRecordings: [],
    snapshots: [],           // sorted ms timestamps
    snapshotInterval: 15,
    loaded: [],              // merged [start, end] ms ranges already fetched
    pendingFetch: null,
    currentRecording: null,
    pendingSeek: null,
    shownSnapshot: null,
    serverOffset: 0,         // server clock minus browser clock
    retryAfter: 0,           // back off after a failed fetch
  };

  // ----- Time helpers (labels in the server's time zone) -----
  const now = () => Date.now() + state.serverOffset;
  const formatter = options => new Intl.DateTimeFormat([], { timeZone, ...options });
  const timeLabel = formatter({ hour: "2-digit", minute: "2-digit" });
  const timeLabelSeconds = formatter({ hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const dateLabel = formatter({ weekday: "short", month: "short", day: "numeric" });
  const fullLabel = formatter({ weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const partsFormatter = formatter({ year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });

  function zoneOffset(ms) {
    const parts = Object.fromEntries(partsFormatter.formatToParts(new Date(ms)).map(part => [part.type, part.value]));
    const asUtc = Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour, parts.minute, parts.second);
    return asUtc - Math.floor(ms / 1000) * 1000;
  }

  // Epoch ms of a wall-clock time in the server's zone.
  function zonedToEpoch(year, month, day, hour = 0, minute = 0) {
    let guess = Date.UTC(year, month - 1, day, hour, minute);
    for (let index = 0; index < 2; index += 1) guess = Date.UTC(year, month - 1, day, hour, minute) - zoneOffset(guess);
    return guess;
  }

  function alignDown(ms, step) {
    const offset = zoneOffset(ms);
    return Math.floor((ms + offset) / step) * step - offset;
  }

  // ----- Data -----
  const category = recording =>
    recording.persons ? "person" : recording.vehicles ? "vehicle" : recording.animals ? "animal" : "motion";

  function covered(start, end) {
    return state.loaded.some(([from, to]) => from <= start && to >= end);
  }

  function addLoaded(start, end) {
    const ranges = [...state.loaded, [start, end]].sort((a, b) => a[0] - b[0]);
    state.loaded = ranges.reduce((merged, range) => {
      const last = merged[merged.length - 1];
      if (last && range[0] <= last[1]) last[1] = Math.max(last[1], range[1]);
      else merged.push([...range]);
      return merged;
    }, []);
  }

  function resetData() {
    state.recordings = new Map();
    state.sortedRecordings = [];
    state.snapshots = [];
    state.loaded = [];
    state.currentRecording = null;
    state.shownSnapshot = null;
  }

  async function ensureData(center = state.playhead, span = state.span) {
    // Fetch the visible range plus a margin either side, within the API's 48-hour limit.
    const half = Math.min(span * 1.5, FETCH_LIMIT / 2);
    const from = Math.floor(center - half);
    const end = Math.min(Math.ceil(center + half), now() + HOUR);
    // The newest few minutes are refreshed by the periodic timer, not on every frame.
    if (!state.cameraId || state.pendingFetch || Date.now() < state.retryAfter) return;
    if (covered(from, Math.min(end, now() - 2 * MINUTE))) return;
    const cameraId = state.cameraId;
    const parameters = new URLSearchParams({ camera_id: cameraId, start: from / 1000, end: end / 1000 });
    state.pendingFetch = fetch(`${appBase}/api/timeline?${parameters}`, { cache: "no-store" })
      .then(async response => {
        const data = await response.json();
        if (!response.ok) throw new Error(data.description || "Unable to load the timeline.");
        if (cameraId !== state.cameraId) return;
        state.serverOffset = data.now * 1000 - Date.now();
        state.snapshotInterval = data.snapshot_interval;
        data.recordings.forEach(recording => {
          state.recordings.set(recording.id, {
            ...recording,
            start: recording.start * 1000,
            end: recording.end * 1000,
            detected: recording.detected_at * 1000,
          });
        });
        state.sortedRecordings = [...state.recordings.values()].sort((a, b) => a.start - b.start);
        const merged = new Set([...state.snapshots, ...data.snapshots.map(seconds => seconds * 1000)]);
        state.snapshots = [...merged].sort((a, b) => a - b);
        // The newest edge keeps growing, so never mark the live end as fully loaded.
        addLoaded(from, Math.min(end, now() - 2 * MINUTE));
      })
      .catch(error => {
        state.retryAfter = Date.now() + 5 * SECOND;
        showMessage("Timeline unavailable", error.message);
      })
      .finally(() => {
        state.pendingFetch = null;
        draw();
        if (!state.live) showAt(state.playhead);
        // The view may have moved, or the camera changed, while this request was in flight.
        ensureData();
      });
  }

  function recordingAt(ms) {
    return state.sortedRecordings.find(recording => recording.start <= ms && ms < recording.end) ?? null;
  }

  const nextRecording = ms => state.sortedRecordings.find(recording => recording.start > ms + 500) ?? null;
  const previousRecording = ms => [...state.sortedRecordings].reverse().find(recording => recording.start < ms - 2 * SECOND) ?? null;

  function nearestSnapshot(ms) {
    const list = state.snapshots;
    if (!list.length) return null;
    let low = 0;
    let high = list.length - 1;
    while (low < high) {
      const middle = Math.ceil((low + high) / 2);
      if (list[middle] <= ms) low = middle; else high = middle - 1;
    }
    const tolerance = Math.max(3 * state.snapshotInterval * SECOND, MINUTE);
    const before = list[low] <= ms ? list[low] : null;
    const after = list[low] > ms ? list[low] : list[low + 1] ?? null;
    if (before !== null && ms - before <= tolerance) return before;
    if (after !== null && after - ms <= tolerance) return after;
    return null;
  }

  // ----- Viewport -----
  function showOnly(element) {
    [video, image, empty].forEach(item => item.classList.toggle("hidden", item !== element));
  }

  function showMessage(title, detail) {
    $("#pb-empty-title").textContent = title;
    $("#pb-empty-detail").textContent = detail;
    showOnly(empty);
  }

  function setBadge(kind, text) {
    badge.className = `pb-badge pb-badge-${kind}`;
    $("#pb-badge-text").textContent = text;
  }

  function updateTimeLabel() {
    $("#pb-time").textContent = state.live ? `Live · ${fullLabel.format(now())}` : fullLabel.format(state.playhead);
  }

  function showInfo(recording) {
    const info = $("#pb-info");
    if (!recording) {
      info.classList.add("hidden");
      return;
    }
    const labels = [
      recording.persons && `${recording.persons} ${recording.persons === 1 ? "person" : "people"}`,
      recording.vehicles && `${recording.vehicles} vehicle${recording.vehicles === 1 ? "" : "s"}`,
      recording.animals && `${recording.animals} animal${recording.animals === 1 ? "" : "s"}`,
    ].filter(Boolean);
    $("#pb-info-thumb").src = recording.thumbnail_url;
    $("#pb-info-title").textContent = labels.length ? labels.join(" · ") : "Motion event";
    $("#pb-info-detail").textContent =
      `${timeLabelSeconds.format(recording.start)} – ${timeLabelSeconds.format(recording.end)} · ${Math.round((recording.end - recording.start) / 1000)} s`;
    $("#pb-info-download").href = recording.video_url;
    info.classList.remove("hidden");
  }

  function seekVideo(recording, ms) {
    const ratio = Math.min(0.999, Math.max(0, (ms - recording.start) / (recording.end - recording.start)));
    if (Number.isFinite(video.duration) && video.duration > 0 && video.readyState >= 1) {
      const target = ratio * video.duration;
      if (Math.abs(video.currentTime - target) > 0.15) {
        if (typeof video.fastSeek === "function" && !state.playing) video.fastSeek(target);
        else video.currentTime = target;
      }
    } else {
      state.pendingSeek = ratio;
    }
  }

  // Show what the camera saw at `ms`: a recording if one covers it, otherwise the nearest snapshot.
  function showAt(ms) {
    if (state.live) return;
    updateTimeLabel();
    const recording = recordingAt(ms);
    if (recording) {
      if (state.currentRecording?.id !== recording.id) {
        state.currentRecording = recording;
        state.pendingSeek = null;
        video.src = recording.video_url;
        video.playbackRate = state.speed;
      }
      seekVideo(recording, ms);
      showOnly(video);
      setBadge("recording", "RECORDING");
      showInfo(recording);
      if (state.playing && video.paused) video.play().catch(() => {});
      return;
    }
    if (state.currentRecording) {
      video.pause();
      state.currentRecording = null;
    }
    showInfo(null);
    const snapshot = nearestSnapshot(ms);
    if (snapshot !== null) {
      if (state.shownSnapshot !== snapshot) {
        state.shownSnapshot = snapshot;
        image.src = `${appBase}/api/timeline/snapshot/${encodeURIComponent(state.cameraId)}/${Math.round(snapshot / 1000)}.jpg`;
        image.alt = `Snapshot at ${timeLabelSeconds.format(snapshot)}`;
      }
      showOnly(image);
      setBadge("snapshot", `SNAPSHOT · ${timeLabelSeconds.format(snapshot)}`);
      return;
    }
    const first = state.snapshots[0];
    showMessage(
      state.pendingFetch ? "Loading…" : "No footage at this time",
      first && ms < first
        ? `Snapshots start at ${fullLabel.format(first)}. Earlier times show recordings only.`
        : "Nothing was recorded and no snapshot was saved here.",
    );
    setBadge("empty", "NO FOOTAGE");
  }

  function goLive() {
    state.live = true;
    state.playing = false;
    state.currentRecording = null;
    video.pause();
    video.removeAttribute("src");
    video.load();
    state.playhead = now();
    image.src = `${appBase}/live/${encodeURIComponent(state.cameraId)}?t=${Date.now()}`;
    image.alt = "Live camera stream";
    showOnly(image);
    setBadge("live", "LIVE");
    showInfo(null);
    updatePlayButton();
    updateTimeLabel();
    $("#pb-live").classList.add("active");
    ensureData();
    draw();
  }

  function leaveLive() {
    if (!state.live) return;
    state.live = false;
    state.shownSnapshot = null;
    image.removeAttribute("src");
    $("#pb-live").classList.remove("active");
  }

  function setPlayhead(ms, { fromVideo = false } = {}) {
    const latest = now();
    if (ms >= latest - LIVE_TOLERANCE && !fromVideo && !state.playing) {
      goLive();
      return;
    }
    leaveLive();
    state.playhead = Math.min(ms, latest);
    ensureData();
    draw();
    if (!fromVideo) showAt(state.playhead);
    else updateTimeLabel();
  }

  // ----- Playback -----
  function updatePlayButton() {
    playButton.textContent = state.playing ? "❚❚" : "▶";
    playButton.setAttribute("aria-label", state.playing ? "Pause" : "Play");
  }

  function play() {
    if (state.live) return;
    let recording = recordingAt(state.playhead);
    if (!recording) {
      // In a gap, playback continues from the next recording.
      recording = nextRecording(state.playhead);
      if (!recording) {
        goLive();
        return;
      }
      state.playhead = recording.start;
    }
    state.playing = true;
    updatePlayButton();
    showAt(state.playhead);
    video.play().catch(() => {});
  }

  function pause() {
    state.playing = false;
    video.pause();
    updatePlayButton();
  }

  video.addEventListener("loadedmetadata", () => {
    if (state.pendingSeek !== null && Number.isFinite(video.duration)) {
      video.currentTime = state.pendingSeek * video.duration;
      state.pendingSeek = null;
    }
    if (state.playing) video.play().catch(() => {});
  });

  // While a clip plays, the timeline follows the video.
  function followVideo() {
    const recording = state.currentRecording;
    if (state.playing && recording && !video.paused && Number.isFinite(video.duration) && video.duration > 0) {
      setPlayhead(recording.start + (video.currentTime / video.duration) * (recording.end - recording.start), { fromVideo: true });
    }
    window.requestAnimationFrame(followVideo);
  }
  window.requestAnimationFrame(followVideo);

  video.addEventListener("ended", () => {
    if (!state.playing || !state.currentRecording) return;
    const next = nextRecording(state.currentRecording.end - SECOND);
    if (next) {
      state.playhead = next.start;
      showAt(next.start);
      draw();
    } else {
      pause();
      state.playhead = state.currentRecording.end - 1;
      draw();
    }
  });

  // ----- Timeline drawing -----
  const TICK_STEPS = [MINUTE, 5 * MINUTE, 10 * MINUTE, 15 * MINUTE, 30 * MINUTE, HOUR, 2 * HOUR, 3 * HOUR, 6 * HOUR, 12 * HOUR];

  function resizeCanvas() {
    const ratio = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    canvas.width = Math.round(rect.width * ratio);
    canvas.height = Math.round(rect.height * ratio);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    draw();
  }

  function draw() {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!width) return;
    const msPerPx = state.span / width;
    const left = state.playhead - state.span / 2;
    const right = left + state.span;
    const x = ms => (ms - left) / msPerPx;
    context.clearRect(0, 0, width, height);
    context.fillStyle = COLORS.background;
    context.fillRect(0, 0, width, height);

    // Future time (nothing to show yet).
    const nowX = x(now());
    if (nowX < width) {
      context.fillStyle = COLORS.future;
      context.fillRect(Math.max(0, nowX), 0, width - Math.max(0, nowX), height);
    }

    // Snapshot coverage band.
    const gap = Math.max(2.5 * state.snapshotInterval * SECOND, msPerPx * 2);
    context.fillStyle = COLORS.snapshot;
    let spanStart = null;
    let previous = null;
    const flush = () => {
      if (spanStart !== null) context.fillRect(x(spanStart), height - 34, Math.max(2, x(previous) - x(spanStart)), 6);
    };
    for (const snapshot of state.snapshots) {
      if (snapshot < left - gap) continue;
      if (snapshot > right + gap) break;
      if (previous === null || snapshot - previous > gap) {
        flush();
        spanStart = snapshot;
      }
      previous = snapshot;
    }
    flush();

    // Recordings span the time they were recorded.
    for (const recording of state.sortedRecordings) {
      if (recording.end < left || recording.start > right) continue;
      const startX = x(recording.start);
      const barWidth = Math.max(3, x(recording.end) - startX);
      context.fillStyle = COLORS[category(recording)];
      context.globalAlpha = recording.id === state.currentRecording?.id ? 1 : 0.85;
      context.fillRect(startX, height - 52, barWidth, 22);
    }
    context.globalAlpha = 1;

    // Ticks and labels in the server's local time.
    const labelStep = TICK_STEPS.find(step => step / msPerPx >= 90) ?? 24 * HOUR;
    const minorStep = [...TICK_STEPS].reverse().find(step => step < labelStep && labelStep % step === 0 && step / msPerPx >= 10) ?? labelStep;
    context.strokeStyle = COLORS.tick;
    context.lineWidth = 1;
    context.beginPath();
    for (let tick = alignDown(left, minorStep); tick <= right; tick += minorStep) {
      const tickX = Math.round(x(tick)) + 0.5;
      context.moveTo(tickX, 0);
      context.lineTo(tickX, 7);
    }
    context.stroke();
    context.font = "11px 'DM Sans', 'Segoe UI', sans-serif";
    context.textAlign = "center";
    context.textBaseline = "top";
    for (let tick = alignDown(left, labelStep); tick <= right + labelStep; tick += labelStep) {
      const tickX = Math.round(x(tick)) + 0.5;
      context.strokeStyle = COLORS.tick;
      context.beginPath();
      context.moveTo(tickX, 0);
      context.lineTo(tickX, 14);
      context.stroke();
      const isMidnight = alignDown(tick, 24 * HOUR) === tick;
      context.fillStyle = isMidnight ? "#c7d1da" : COLORS.label;
      context.fillText(isMidnight ? dateLabel.format(tick) : timeLabel.format(tick), tickX, 17);
    }

    // Fixed playhead in the centre.
    const centre = Math.round(width / 2) + 0.5;
    context.strokeStyle = COLORS.playhead;
    context.lineWidth = 2;
    context.beginPath();
    context.moveTo(centre, 0);
    context.lineTo(centre, height);
    context.stroke();
    context.fillStyle = COLORS.playhead;
    context.beginPath();
    context.moveTo(centre - 6, 0);
    context.lineTo(centre + 6, 0);
    context.lineTo(centre, 8);
    context.fill();
    canvas.setAttribute("aria-valuetext", fullLabel.format(state.playhead));
  }

  // ----- Timeline interaction -----
  let drag = null;
  let frameRequested = false;

  canvas.addEventListener("pointerdown", event => {
    if (event.button !== 0) return;
    canvas.setPointerCapture(event.pointerId);
    drag = {
      x: event.clientX,
      playhead: state.live ? now() : state.playhead,
      moved: false,
      wasPlaying: state.playing,
    };
    // Scrubbing shows frames without playing; playback resumes when the drag ends.
    if (state.playing) {
      state.playing = false;
      video.pause();
    }
  });

  canvas.addEventListener("pointermove", event => {
    if (!drag) return;
    const dx = event.clientX - drag.x;
    if (Math.abs(dx) > 3) drag.moved = true;
    if (!drag.moved) return;
    const msPerPx = state.span / canvas.clientWidth;
    const target = Math.min(drag.playhead - dx * msPerPx, now());
    leaveLive();
    state.playhead = target;
    if (!frameRequested) {
      frameRequested = true;
      window.requestAnimationFrame(() => {
        frameRequested = false;
        draw();
        showAt(state.playhead);
      });
    }
  });

  const endDrag = event => {
    if (!drag) return;
    const { moved, wasPlaying } = drag;
    drag = null;
    if (!moved && event.type === "pointerup") {
      // A tap jumps to the time under the pointer.
      const rect = canvas.getBoundingClientRect();
      const msPerPx = state.span / rect.width;
      setPlayhead(state.playhead + (event.clientX - rect.left - rect.width / 2) * msPerPx);
    } else {
      setPlayhead(state.playhead);
    }
    if (wasPlaying && !state.live) {
      if (recordingAt(state.playhead)) {
        state.playing = true;
        video.play().catch(() => {});
      }
      updatePlayButton();
    }
  };
  canvas.addEventListener("pointerup", endDrag);
  canvas.addEventListener("pointercancel", endDrag);

  canvas.addEventListener("wheel", event => {
    event.preventDefault();
    if (event.ctrlKey || event.metaKey) {
      setSpan(state.span * (event.deltaY > 0 ? 1.25 : 0.8));
      return;
    }
    const delta = Math.abs(event.deltaX) > Math.abs(event.deltaY) ? event.deltaX : event.deltaY;
    const msPerPx = state.span / canvas.clientWidth;
    setPlayhead((state.live ? now() : state.playhead) + delta * msPerPx);
  }, { passive: false });

  function step(ms) {
    const wasPlaying = state.playing;
    setPlayhead((state.live ? now() : state.playhead) + ms);
    if (wasPlaying && recordingAt(state.playhead)) video.play().catch(() => {});
  }

  function jumpTo(recording) {
    if (!recording) return;
    setPlayhead(recording.start);
  }

  document.addEventListener("keydown", event => {
    if (event.target.closest("input, select, textarea")) return;
    if (event.key === " ") {
      event.preventDefault();
      if (state.playing) pause(); else play();
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      if (event.shiftKey) jumpTo(previousRecording(state.playhead)); else step(-15 * SECOND);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      if (event.shiftKey) jumpTo(nextRecording(state.playhead)); else step(15 * SECOND);
    } else if (event.key.toLowerCase() === "l") {
      goLive();
    }
  });

  function setSpan(span) {
    state.span = Math.min(24 * HOUR, Math.max(5 * MINUTE, span));
    document.querySelectorAll("#pb-zoom [data-span]").forEach(button => {
      button.setAttribute("aria-pressed", String(Number(button.dataset.span) * SECOND === state.span));
    });
    draw();
    ensureData();
  }

  // ----- Controls -----
  playButton.addEventListener("click", () => (state.playing ? pause() : play()));
  $("#pb-back").addEventListener("click", () => step(-15 * SECOND));
  $("#pb-forward").addEventListener("click", () => step(15 * SECOND));
  $("#pb-prev").addEventListener("click", () => jumpTo(previousRecording(state.live ? now() : state.playhead)));
  $("#pb-next").addEventListener("click", () => jumpTo(nextRecording(state.playhead)));
  $("#pb-live").addEventListener("click", goLive);
  $("#pb-speed").addEventListener("change", event => {
    state.speed = Number(event.target.value);
    video.playbackRate = state.speed;
  });
  $("#pb-mute").addEventListener("click", event => {
    state.muted = !state.muted;
    video.muted = state.muted;
    event.currentTarget.textContent = state.muted ? "🔇" : "🔊";
    event.currentTarget.setAttribute("aria-pressed", String(state.muted));
  });
  document.querySelectorAll("#pb-zoom [data-span]").forEach(button => {
    button.addEventListener("click", () => setSpan(Number(button.dataset.span) * SECOND));
  });
  $("#pb-date").addEventListener("change", event => {
    if (!event.target.value) return;
    const [year, month, day] = event.target.value.split("-").map(Number);
    pause();
    setSpan(24 * HOUR);
    setPlayhead(Math.min(zonedToEpoch(year, month, day, 12), now()));
  });

  function selectCamera(cameraId) {
    state.cameraId = cameraId;
    document.querySelectorAll("#pb-cameras button").forEach(button => {
      button.setAttribute("aria-pressed", String(button.dataset.camera === cameraId));
    });
    const wasLive = state.live;
    resetData();
    pause();
    video.removeAttribute("src");
    video.load();
    const url = new URL(window.location);
    url.searchParams.set("camera", cameraId);
    window.history.replaceState(null, "", url);
    if (wasLive) goLive();
    else setPlayhead(state.playhead);
    ensureData();
  }

  image.addEventListener("error", () => {
    if (state.live) showMessage("Live view unavailable", "The camera stream could not be opened.");
  });

  async function start() {
    resizeCanvas();
    new ResizeObserver(resizeCanvas).observe(canvas);
    setSpan(HOUR);
    try {
      const response = await fetch(`${appBase}/api/cameras`);
      if (!response.ok) throw new Error("Unable to load cameras.");
      state.cameras = await response.json();
    } catch (error) {
      showMessage("Cameras unavailable", error.message);
      return;
    }
    if (!state.cameras.length) {
      showMessage("No cameras configured", "Add a camera on the Configuration page.");
      return;
    }
    $("#pb-cameras").replaceChildren(...state.cameras.map(camera => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "view-mode-button";
      button.dataset.camera = camera.id;
      button.textContent = camera.name;
      button.addEventListener("click", () => selectCamera(camera.id));
      return button;
    }));
    const parameters = new URLSearchParams(window.location.search);
    const requested = parameters.get("camera");
    const at = Number(parameters.get("t"));
    const cameraId = state.cameras.some(camera => camera.id === requested) ? requested : state.cameras[0].id;
    if (Number.isFinite(at) && at > 0) {
      state.live = false;
      state.playhead = at * 1000;
      state.span = 15 * MINUTE;
      setSpan(state.span);
    }
    selectCamera(cameraId);
    // Keep the live edge and the "now" marker moving.
    window.setInterval(() => {
      if (state.live) {
        state.playhead = now();
        updateTimeLabel();
      }
      draw();
    }, SECOND);
    // Pick up new recordings and snapshots when viewing near the live edge.
    window.setInterval(() => {
      if (document.hidden || state.playhead < now() - state.span) return;
      state.loaded = state.loaded.map(([from, to]) => [from, Math.min(to, now() - 5 * MINUTE)]);
      ensureData();
    }, 20 * SECOND);
  }

  start();
})();
