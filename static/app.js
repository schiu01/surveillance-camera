const cameraList = document.querySelector("#camera-list");
const cameraSelect = document.querySelector("#live-camera");
const liveToggle = document.querySelector("#live-toggle");
const liveImage = document.querySelector("#live-image");
const placeholder = document.querySelector("#live-placeholder");
const liveCaption = document.querySelector("#live-caption");
const dateList = document.querySelector("#date-list");
const emptyState = document.querySelector("#empty-state");
const eventSection = document.querySelector("#event-section");
const eventGrid = document.querySelector("#event-grid");
const loadMoreButton = document.querySelector("#load-more");
const timelineHistogram = document.querySelector("#timeline-histogram");
const timelineDrilldown = document.querySelector("#timeline-recording-drilldown");
const timelineFrom = document.querySelector("#timeline-from");
const timelineTo = document.querySelector("#timeline-to");
const timelineLabels = document.querySelector("#timeline-labels");
const filterEmptyState = document.querySelector("#filter-empty-state");
const filterButtons = [...document.querySelectorAll(".filter-button")];
const clearFiltersButton = document.querySelector("#clear-filters");
const dialog = document.querySelector("#video-dialog");
const video = document.querySelector("#event-video");
const appBase = document.body.dataset.appBase;
const serverTimezone = document.body.dataset.timezone || "UTC";

let cameras = [];
let liveStreamRunning = true;
let selectedDate = "";
let selectedFilters = new Set();
let loadedEvents = [];
let totalEvents = 0;
let rollingTimeline = true;
let timelineAnchor = 0;
let timelineDomainMinutes = 1559;
const EVENT_PAGE_SIZE = 24;
const TIMELINE_BIN_MINUTES = 30;
const TIMELINE_MIN_GAP = 15;
const TIMELINE_MAX_SPAN = 2880;
const ROLLING_WINDOW_MINUTES = 2880;
const MINUTE_MS = 60 * 1000;
const HOUR_MS = 60 * MINUTE_MS;

function categoryText(event) {
  const categories = [];
  if (event.persons) categories.push(`${event.persons} ${event.persons === 1 ? "person" : "people"}`);
  if (event.vehicles) categories.push(`${event.vehicles} ${event.vehicles === 1 ? "vehicle" : "vehicles"}`);
  if (event.animals) categories.push(`${event.animals} ${event.animals === 1 ? "animal" : "animals"}`);
  return categories;
}

function formatTime(value) {
  return new Date(value).toLocaleTimeString([], {
    timeZone: serverTimezone, hour: "numeric", minute: "2-digit",
  });
}

function localDateKey(value = new Date()) {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: serverTimezone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(value);
  const fields = Object.fromEntries(parts.map(part => [part.type, part.value]));
  return `${fields.year}-${fields.month}-${fields.day}`;
}

function localDateTimeToEpoch(date, minute) {
  const [year, month, day] = date.split("-").map(Number);
  const desired = Date.UTC(year, month - 1, day, 0, minute);
  let epoch = desired;
  const formatter = new Intl.DateTimeFormat("en-US", {
    timeZone: serverTimezone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  });
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const fields = Object.fromEntries(
      formatter.formatToParts(new Date(epoch)).map(part => [part.type, part.value]),
    );
    const represented = Date.UTC(
      Number(fields.year), Number(fields.month) - 1, Number(fields.day),
      Number(fields.hour), Number(fields.minute), Number(fields.second),
    );
    const correction = desired - represented;
    epoch += correction;
    if (!correction) break;
  }
  return epoch;
}

function formatTimelineMinute(value) {
  const epoch = rollingTimeline
    ? timelineAnchor + value * MINUTE_MS
    : localDateTimeToEpoch(selectedDate, value);
  return new Date(epoch).toLocaleString("en-GB", {
    timeZone: serverTimezone,
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
}

function configureTimeline(date, rolling) {
  rollingTimeline = rolling;
  if (rolling) {
    const now = Date.now();
    const currentHour = Number(new Intl.DateTimeFormat("en-US", {
      timeZone: serverTimezone,
      hour: "2-digit",
      hourCycle: "h23",
    }).format(new Date(now)));
    const currentDate = localDateKey(new Date(now));
    const nextHourMinute = (currentHour + 1) * 60;
    const nextHourDate = nextHourMinute < 1440
      ? currentDate
      : new Date(Date.parse(`${currentDate}T00:00:00Z`) + 24 * HOUR_MS)
        .toISOString().slice(0, 10);
    const nextHour = localDateTimeToEpoch(nextHourDate, nextHourMinute % 1440);
    timelineDomainMinutes = ROLLING_WINDOW_MINUTES;
    timelineAnchor = nextHour + HOUR_MS - timelineDomainMinutes * MINUTE_MS;
    timelineFrom.min = "0";
    timelineFrom.max = String(timelineDomainMinutes);
    timelineTo.min = "0";
    timelineTo.max = String(timelineDomainMinutes);
    timelineFrom.value = "0";
    timelineTo.value = String(timelineDomainMinutes);
  } else {
    timelineAnchor = localDateTimeToEpoch(date, 0);
    timelineDomainMinutes = 1440;
    timelineFrom.min = "0";
    timelineFrom.max = "1440";
    timelineTo.min = "0";
    timelineTo.max = "1440";
    timelineFrom.value = "0";
    timelineTo.value = "1440";
  }
}

function updateTimelineSelection() {
  const from = Number(timelineFrom.value);
  const to = Number(timelineTo.value);
  document.querySelector("#timeline-from-label").textContent = formatTimelineMinute(from);
  document.querySelector("#timeline-to-label").textContent = formatTimelineMinute(to);
  timelineHistogram.style.setProperty("--range-start", `${from / timelineDomainMinutes * 100}%`);
  timelineHistogram.style.setProperty("--range-end", `${to / timelineDomainMinutes * 100}%`);
  const tickStep = 360;
  const ticks = [];
  for (let minute = 0; minute <= timelineDomainMinutes; minute += tickStep) {
    ticks.push(minute);
  }
  if (ticks[ticks.length - 1] !== timelineDomainMinutes) ticks.push(timelineDomainMinutes);
  timelineLabels.replaceChildren(...ticks.map(minute => {
    const label = document.createElement("span");
    label.textContent = formatTimelineMinute(minute);
    return label;
  }));
  [...timelineHistogram.children].forEach((bar, index) => {
    const binStart = index * TIMELINE_BIN_MINUTES;
    const binEnd = binStart + TIMELINE_BIN_MINUTES;
    bar.classList.toggle("outside-range", binEnd <= from || binStart >= to);
  });
}

async function loadTimeline(date) {
  const parameters = new URLSearchParams();
  if (rollingTimeline) {
    parameters.set("from_time", new Date(timelineAnchor).toISOString());
    parameters.set(
      "to_time",
      new Date(timelineAnchor + timelineDomainMinutes * MINUTE_MS).toISOString(),
    );
  } else if (date) {
    parameters.set("date", date);
  }
  for (const category of selectedFilters) {
    parameters.append("category", category);
  }
  const response = await fetch(`${appBase}/api/events/timeline?${parameters}`);
  if (!response.ok) throw new Error("Unable to load recording timeline.");
  const timeline = await response.json();
  if (rollingTimeline) {
    timelineAnchor = Date.parse(timeline.from_time);
    timelineDomainMinutes = Math.floor(
      (Date.parse(timeline.to_time) - timelineAnchor) / MINUTE_MS,
    );
  } else {
    timelineDomainMinutes = 1440;
  }
  timelineHistogram.style.setProperty("--timeline-bin-count", timeline.bins.length);
  timelineFrom.max = String(timelineDomainMinutes);
  timelineTo.max = String(timelineDomainMinutes);
  const maximum = Math.max(1, ...timeline.bins);
  timelineHistogram.replaceChildren();
  timeline.bins.forEach((count, index) => {
    const personCount = timeline.person_bins[index] || 0;
    const bar = document.createElement("button");
    bar.type = "button";
    const start = index * timeline.bin_minutes;
    const end = start + timeline.bin_minutes;
    bar.className = "timeline-bar";
    bar.style.setProperty(
      "--bar-height",
      `${Math.max(personCount > 0 ? 14 : 3, count / maximum * 100)}%`,
    );
    if (count > 0) {
      const countLabel = document.createElement("span");
      countLabel.className = "timeline-count";
      countLabel.textContent = String(count);
      bar.append(countLabel);
    }
    if (personCount > 0) {
      const personMarker = document.createElement("span");
      personMarker.className = "timeline-person-marker";
      personMarker.setAttribute("aria-hidden", "true");
      bar.append(personMarker);
    }
    bar.title = `${formatTimelineMinute(start)}–${formatTimelineMinute(end)}: `
      + `${count} ${count === 1 ? "video" : "videos"}`
      + (personCount > 0
        ? `, ${personCount} ${personCount === 1 ? "video" : "videos"} with people`
        : "");
    bar.setAttribute("aria-label", `${bar.title}. Select to show recordings.`);
    bar.addEventListener("click", () => showTimelineRecordings(
      rollingTimeline ? new Date(timelineAnchor + start * MINUTE_MS).toISOString() : null,
      rollingTimeline ? new Date(timelineAnchor + end * MINUTE_MS).toISOString() : null,
      `${formatTimelineMinute(start)}–${formatTimelineMinute(end)}`,
      rollingTimeline ? null : date,
      rollingTimeline ? null : index,
    ));
    timelineHistogram.append(bar);
  });
  updateTimelineSelection();
}

function renderDrilldownRecordings(list, recordings) {
  list.replaceChildren();
  if (!recordings.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No recordings were captured in this histogram period.";
    list.append(empty);
    return;
  }
  recordings.forEach(recording => {
    const item = document.createElement("article");
    item.className = "drilldown-item";
    const details = document.createElement("div");
    const camera = document.createElement("strong");
    camera.textContent = recording.camera_name;
    const metadata = document.createElement("p");
    metadata.textContent = `${new Date(recording.detected_at).toLocaleString([], {
      timeZone: serverTimezone,
    })} · `
      + `${Math.round(recording.duration)} sec`
      + (recording.persons ? ` · ${recording.persons} people` : "")
      + (recording.vehicles ? ` · ${recording.vehicles} vehicles` : "")
      + (recording.animals ? ` · ${recording.animals} other` : "");
    details.append(camera, metadata);
    const action = document.createElement("span");
    if (recording.availability === "available") {
      const link = document.createElement("a");
      link.href = recording.video_url;
      link.textContent = "Play recording";
      link.target = "_blank";
      link.rel = "noopener";
      action.append(link);
    } else {
      action.className = "drilldown-unavailable";
      action.textContent = recording.availability === "removed"
        ? "Removed during cleanup"
        : "Media file unavailable";
    }
    item.append(details, action);
    list.append(item);
  });
}

async function showTimelineRecordings(
  fromTime, toTime, label, localDate = null, binIndex = null,
) {
  const title = document.querySelector("#timeline-recording-title");
  const status = document.querySelector("#timeline-recording-status");
  const list = document.querySelector("#timeline-recording-list");
  timelineDrilldown.classList.remove("hidden");
  title.textContent = `Recordings · ${label}`;
  status.textContent = "Loading recordings…";
  list.replaceChildren();
  timelineDrilldown.scrollIntoView({ behavior: "smooth", block: "start" });
  try {
    const parameters = localDate !== null
      ? new URLSearchParams({ local_date: localDate, bin_index: String(binIndex) })
      : new URLSearchParams({ from_time: fromTime, to_time: toTime });
    for (const category of selectedFilters) parameters.append("category", category);
    const response = await fetch(`${appBase}/api/analytics/recordings?${parameters}`);
    const result = await response.json();
    if (!response.ok) throw new Error(result.description || "Unable to load recordings.");
    renderDrilldownRecordings(list, result.recordings);
    status.textContent = `${result.total} ${result.total === 1 ? "recording" : "recordings"} in this time bin.`;
  } catch (error) {
    status.textContent = error.message;
  }
}

const liveGrid = document.querySelector("#live-grid");
const viewModeButtons = [...document.querySelectorAll(".view-mode-button")];
const stitchLayoutSelect = document.querySelector("#stitch-layout");
const cameraPicker = document.querySelector("#camera-picker");
const cameraPickerOptions = document.querySelector("#camera-picker-options");
const cameraPickerAll = document.querySelector("#camera-picker-all");
const LIVE_PREFS_KEY = "watchtower.liveView";
const GRID_REFRESH_MS = 700;
const GRID_RETRY_MS = 3000;
const MAX_STITCHED_CAMERAS = 16;

function readLivePreferences() {
  try {
    const stored = JSON.parse(window.localStorage.getItem(LIVE_PREFS_KEY) || "{}");
    return {
      mode: ["single", "grid", "stitched"].includes(stored.mode) ? stored.mode : "single",
      layout: typeof stored.layout === "string" && stored.layout ? stored.layout : "grid",
      cameras: Array.isArray(stored.cameras) ? stored.cameras.map(String) : null,
    };
  } catch {
    return { mode: "single", layout: "grid", cameras: null };
  }
}

const livePreferences = readLivePreferences();
let liveViewMode = livePreferences.mode;
// null means "all cameras", so newly added cameras appear automatically.
let multiCameraSelection = livePreferences.cameras;
let gridTiles = new Map();
let liveViewKey = "";
let customLayouts = [];
stitchLayoutSelect.value = livePreferences.layout;

function customLayoutId() {
  return stitchLayoutSelect.value.startsWith("custom:") ? stitchLayoutSelect.value.slice(7) : "";
}

async function loadStitchLayouts() {
  try {
    const response = await fetch(`${appBase}/api/stitch-layouts`);
    if (!response.ok) return;
    customLayouts = (await response.json()).layouts;
  } catch {
    return;
  }
  const wanted = stitchLayoutSelect.value || livePreferences.layout;
  stitchLayoutSelect.querySelector("optgroup")?.remove();
  if (customLayouts.length) {
    const group = document.createElement("optgroup");
    group.label = "Custom layouts";
    customLayouts.forEach(layout => group.append(new Option(layout.name, `custom:${layout.id}`)));
    stitchLayoutSelect.append(group);
  }
  const available = [...stitchLayoutSelect.options].some(option => option.value === wanted);
  stitchLayoutSelect.value = available ? wanted : "grid";
}

function saveLivePreferences() {
  try {
    window.localStorage.setItem(LIVE_PREFS_KEY, JSON.stringify({
      mode: liveViewMode, layout: stitchLayoutSelect.value, cameras: multiCameraSelection,
    }));
  } catch {
    // Preferences are a convenience; the view works without storage.
  }
}

function cameraConnectionText(camera) {
  return camera.state === "connected" ? "Connected" : camera.last_error || camera.state;
}

function selectedMultiCameras() {
  if (multiCameraSelection === null) return cameras;
  const selected = cameras.filter(camera => multiCameraSelection.includes(camera.id));
  return selected;
}

async function loadCameras(preferredCamera = cameraSelect.value) {
  const response = await fetch(`${appBase}/api/cameras`);
  if (!response.ok) throw new Error("Unable to load camera status.");
  cameras = await response.json();
  document.querySelector("#camera-count").textContent = cameras.length;
  document.querySelector("#system-status").textContent = cameras.length === 0
    ? "No cameras configured"
    : cameras.every(c => c.state === "connected") ? "All cameras online" : "Camera connection issue";
  cameraSelect.replaceChildren(new Option("Select a camera", ""));
  cameraList.replaceChildren();
  cameras.forEach(camera => {
    const option = new Option(camera.name, camera.id);
    cameraSelect.add(option);
    const link = document.createElement("button");
    link.className = "camera-item";
    const paused = [
      camera.motion_active === false ? "Motion off" : "",
      camera.motion_active !== false && camera.recording_active === false ? "Rec off" : "",
    ].filter(Boolean);
    link.innerHTML = `<span class="camera-status ${camera.state === "connected" ? "online" : ""}"></span><span>${escapeHtml(camera.name)}</span>${paused.map(text => `<span class="camera-paused" title="Set by this camera's schedule in Configuration">${text}</span>`).join("")}`;
    link.addEventListener("click", () => {
      cameraSelect.value = camera.id;
      setViewMode("single");
    });
    cameraList.append(link);
  });
  if (multiCameraSelection !== null) {
    multiCameraSelection = multiCameraSelection.filter(id => cameras.some(camera => camera.id === id));
  }
  renderCameraPicker();
  if (cameras.length) {
    const cameraId = cameras.some(camera => camera.id === preferredCamera)
      ? preferredCamera : cameras[0].id;
    cameraSelect.value = cameraId;
  } else {
    cameraSelect.replaceChildren(new Option("No cameras configured", ""));
  }
  renderLiveView();
}

function renderCameraPicker() {
  cameraPickerOptions.replaceChildren();
  cameras.forEach(camera => {
    const button = document.createElement("button");
    button.type = "button";
    const selected = multiCameraSelection === null || multiCameraSelection.includes(camera.id);
    button.className = `filter-button${selected ? " selected" : ""}`;
    button.setAttribute("aria-pressed", String(selected));
    button.innerHTML = `<span class="camera-status ${camera.state === "connected" ? "online" : ""}"></span>${escapeHtml(camera.name)}`;
    button.addEventListener("click", () => toggleMultiCamera(camera.id));
    cameraPickerOptions.append(button);
  });
  const all = multiCameraSelection === null;
  cameraPickerAll.classList.toggle("selected", all);
  cameraPickerAll.setAttribute("aria-pressed", String(all));
}

function toggleMultiCamera(cameraId) {
  const current = selectedMultiCameras().map(camera => camera.id);
  const next = current.includes(cameraId)
    ? current.filter(id => id !== cameraId)
    : cameras.map(camera => camera.id).filter(id => id === cameraId || current.includes(id));
  multiCameraSelection = next.length === cameras.length ? null : next;
  saveLivePreferences();
  renderCameraPicker();
  renderLiveView();
}

function setViewMode(mode) {
  liveViewMode = mode;
  saveLivePreferences();
  renderLiveView();
}

function showPlaceholder(title, description) {
  document.querySelector("#placeholder-title").textContent = title;
  document.querySelector("#placeholder-description").textContent = description;
  placeholder.classList.remove("hidden");
  liveCaption.classList.add("hidden");
}

function stopSingleStream() {
  liveImage.removeAttribute("src");
  liveImage.dataset.cameraId = "";
  liveImage.classList.add("hidden");
}

function stopGrid() {
  gridTiles.forEach(tile => tile.stop());
  gridTiles = new Map();
  liveGrid.replaceChildren();
  liveGrid.classList.add("hidden");
}

function renderLiveView() {
  viewModeButtons.forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.viewMode === liveViewMode));
  });
  const multi = liveViewMode !== "single";
  const customLayout = liveViewMode === "stitched"
    ? customLayouts.find(layout => layout.id === customLayoutId()) : null;
  cameraPicker.classList.toggle("hidden", !multi || cameras.length === 0 || Boolean(customLayout));
  document.querySelector("#single-camera-label").classList.toggle("hidden", multi);
  document.querySelector("#stitch-layout-label").classList.toggle("hidden", liveViewMode !== "stitched");
  liveToggle.disabled = cameras.length === 0;
  liveToggle.textContent = liveStreamRunning ? "Stop stream" : "Start stream";
  liveToggle.setAttribute("aria-pressed", String(liveStreamRunning));

  const viewCameras = customLayout
    ? cameras.filter(camera => customLayout.tiles.some(tile => tile.camera_id === camera.id))
    : multi ? selectedMultiCameras() : cameras.filter(camera => camera.id === cameraSelect.value);
  const titles = {
    single: viewCameras[0]?.name || "Choose a camera",
    grid: "Camera grid",
    stitched: customLayout ? customLayout.name : "Stitched view",
  };
  document.querySelector("#live-title").textContent = titles[liveViewMode];

  if (!cameras.length || !viewCameras.length || !liveStreamRunning) {
    liveViewKey = "";
    stopSingleStream();
    stopGrid();
    if (!cameras.length) showPlaceholder("Live camera feed", "Add a camera from Configuration to view its live stream.");
    else if (!viewCameras.length) showPlaceholder("No cameras selected", "Choose one or more cameras to show in this view.");
    else showPlaceholder("Live stream stopped", "Select Start stream to resume viewing. Camera detection and recording continue.");
    return;
  }

  placeholder.classList.add("hidden");
  liveCaption.classList.remove("hidden");
  const onlineCount = viewCameras.filter(camera => camera.state === "connected").length;
  document.querySelector("#live-camera-name").textContent = liveViewMode === "single"
    ? viewCameras[0].name : `${viewCameras.length} ${viewCameras.length === 1 ? "camera" : "cameras"}`;
  document.querySelector("#camera-connection").textContent = liveViewMode === "single"
    ? cameraConnectionText(viewCameras[0]) : `${onlineCount} of ${viewCameras.length} connected`;

  // Only rebuild streams when what is being shown changes, so periodic status refreshes do not flicker.
  // Include the custom layout itself, so edits saved on the Configuration page reload the stream.
  const key = [
    liveViewMode, stitchLayoutSelect.value, customLayout ? JSON.stringify(customLayout) : "",
    ...viewCameras.map(camera => camera.id),
  ].join("|");
  if (key === liveViewKey) {
    if (liveViewMode === "grid") viewCameras.forEach(camera => gridTiles.get(camera.id)?.update(camera));
    return;
  }
  liveViewKey = key;

  if (liveViewMode === "grid") {
    stopSingleStream();
    startGrid(viewCameras);
    return;
  }
  stopGrid();
  liveImage.removeAttribute("src");
  if (liveViewMode === "single") {
    liveImage.dataset.cameraId = viewCameras[0].id;
    liveImage.alt = `${viewCameras[0].name} live stream`;
    liveImage.src = `${appBase}/live/${encodeURIComponent(viewCameras[0].id)}?t=${Date.now()}`;
  } else {
    const parameters = customLayout
      ? new URLSearchParams({ layout_id: customLayout.id, t: Date.now() })
      : new URLSearchParams({ layout: stitchLayoutSelect.value, t: Date.now() });
    if (!customLayout) {
      viewCameras.slice(0, MAX_STITCHED_CAMERAS).forEach(camera => parameters.append("camera", camera.id));
    }
    liveImage.dataset.cameraId = "";
    liveImage.alt = `Stitched live view of ${viewCameras.map(camera => camera.name).join(", ")}`;
    liveImage.src = `${appBase}/live-stitched?${parameters}`;
  }
  liveImage.classList.remove("hidden");
}

function createGridTile(camera) {
  const figure = document.createElement("figure");
  figure.className = "live-grid-tile";
  const image = document.createElement("img");
  image.alt = `${camera.name} live view`;
  const caption = document.createElement("figcaption");
  const status = document.createElement("span");
  const name = document.createElement("strong");
  caption.append(status, name);
  const missing = document.createElement("span");
  missing.className = "live-grid-missing";
  missing.textContent = "Waiting for image…";
  figure.append(image, missing, caption);
  figure.addEventListener("dblclick", () => {
    cameraSelect.value = camera.id;
    setViewMode("single");
  });
  figure.title = "Double-click to open this camera on its own";

  let timer = 0;
  let stopped = false;
  // Poll one snapshot at a time: the next request starts only after the previous one finishes,
  // so slow links and the server's small thread pool are never flooded.
  const scheduleNext = delay => {
    if (stopped) return;
    timer = window.setTimeout(load, document.hidden ? GRID_RETRY_MS : delay);
  };
  function load() {
    if (stopped) return;
    if (document.hidden) { scheduleNext(GRID_RETRY_MS); return; }
    image.src = `${appBase}/api/cameras/${encodeURIComponent(camera.id)}/snapshot?t=${Date.now()}`;
  }
  image.addEventListener("load", () => {
    figure.classList.remove("no-image");
    scheduleNext(GRID_REFRESH_MS);
  });
  image.addEventListener("error", () => {
    figure.classList.add("no-image");
    missing.textContent = "No image available";
    scheduleNext(GRID_RETRY_MS);
  });
  const update = current => {
    name.textContent = current.name;
    status.className = `camera-status ${current.state === "connected" ? "online" : ""}`;
    status.title = cameraConnectionText(current);
  };
  update(camera);
  figure.classList.add("no-image");
  load();
  return {
    element: figure,
    update,
    stop() {
      stopped = true;
      window.clearTimeout(timer);
      image.removeAttribute("src");
    },
  };
}

function startGrid(viewCameras) {
  stopGrid();
  const columns = Math.ceil(Math.sqrt(viewCameras.length));
  liveGrid.style.setProperty("--grid-columns", String(columns));
  liveGrid.style.setProperty("--grid-columns-narrow", String(Math.min(columns, 2)));
  viewCameras.forEach(camera => {
    const tile = createGridTile(camera);
    gridTiles.set(camera.id, tile);
    liveGrid.append(tile.element);
  });
  liveGrid.classList.remove("hidden");
}

liveImage.addEventListener("error", () => {
  if (!liveImage.getAttribute("src")) return;
  liveViewKey = "";
  window.setTimeout(() => { if (!liveViewKey) renderLiveView(); }, GRID_RETRY_MS);
});

viewModeButtons.forEach(button => button.addEventListener("click", () => setViewMode(button.dataset.viewMode)));
stitchLayoutSelect.addEventListener("change", () => { saveLivePreferences(); renderLiveView(); });
cameraPickerAll.addEventListener("click", () => {
  multiCameraSelection = null;
  saveLivePreferences();
  renderCameraPicker();
  renderLiveView();
});
cameraSelect.addEventListener("change", () => renderLiveView());
liveToggle.addEventListener("click", () => {
  liveStreamRunning = !liveStreamRunning;
  renderLiveView();
});

const RECENT_DAY_COUNT = 7;
const dateNavigator = document.querySelector("#date-navigator");
const recentDaysLabel = document.querySelector("#recent-days-label");
const dateOlderButton = document.querySelector("#date-older");
const dateNewerButton = document.querySelector("#date-newer");
const datePickerToggle = document.querySelector("#date-picker-toggle");
const datePickerLabel = document.querySelector("#date-picker-label");
const datePickerMeta = document.querySelector("#date-picker-meta");
const dateRangeNote = document.querySelector("#date-range-note");
const dateCalendar = document.querySelector("#date-calendar");
const calendarTitle = document.querySelector("#calendar-title");
const calendarGrid = document.querySelector("#calendar-grid");
const calendarPrev = document.querySelector("#calendar-prev");
const calendarNext = document.querySelector("#calendar-next");
let recordingDates = [];
let recordingDateIndex = new Map();
let activeRecordingDate = "";
let calendarMonth = "";

function dateFromKey(key) {
  return new Date(`${key}T12:00:00`);
}

function formatDateKey(key, options) {
  return dateFromKey(key).toLocaleDateString([], options);
}

function videoCountText(count) {
  return `${count} ${count === 1 ? "video" : "videos"}`;
}

function dateKeyOf(date) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

function monthKey(dateKey) {
  return dateKey.slice(0, 7);
}

function shiftMonth(key, delta) {
  const [year, month] = key.split("-").map(Number);
  const shifted = new Date(year, month - 1 + delta, 1);
  return `${shifted.getFullYear()}-${String(shifted.getMonth() + 1).padStart(2, "0")}`;
}

function dateStatsMarkup(date) {
  return `<span class="date-stats"><span title="Videos with people"><i class="person-key"></i>P ${date.persons || 0}</span><span title="Videos with vehicles"><i class="vehicle-key"></i>V ${date.vehicles || 0}</span><span title="Videos with animals (other)"><i class="animal-key"></i>O ${date.other || 0}</span></span>`;
}

function selectRecordingDate(dateKey, { focusCalendar = false } = {}) {
  if (!recordingDateIndex.has(dateKey)) return;
  activeRecordingDate = dateKey;
  calendarMonth = monthKey(dateKey);
  renderDateNavigator();
  if (focusCalendar) {
    calendarGrid.querySelector(`[data-date="${dateKey}"]`)?.focus();
  } else {
    closeCalendar();
  }
  loadEvents(dateKey, { rolling: false }).catch(error => {
    document.querySelector("#system-status").textContent = error.message;
  });
}

function stepRecordingDate(direction) {
  // recordingDates is newest first: "older" moves to a higher index.
  const index = recordingDateIndex.get(activeRecordingDate);
  if (index === undefined) return;
  const next = recordingDates[index + (direction === "older" ? 1 : -1)];
  if (next) selectRecordingDate(next.date, { focusCalendar: !dateCalendar.classList.contains("hidden") });
}

function renderRecentDays() {
  const recent = recordingDates.slice(0, RECENT_DAY_COUNT);
  const cards = recent.map(date => {
    const card = document.createElement("button");
    card.type = "button";
    card.className = `date-card${date.date === activeRecordingDate ? " selected" : ""}`;
    card.setAttribute("aria-pressed", String(date.date === activeRecordingDate));
    card.innerHTML = `<span class="date-icon">▦</span><span class="date-main"><strong>${formatDateKey(date.date, { weekday: "short", month: "short", day: "numeric" })}</strong><small>${videoCountText(date.videos)}</small></span>${dateStatsMarkup(date)}`;
    card.addEventListener("click", () => selectRecordingDate(date.date));
    return card;
  });
  dateList.replaceChildren(...cards);
}

function renderCalendar() {
  if (!calendarMonth) return;
  const [year, month] = calendarMonth.split("-").map(Number);
  calendarTitle.textContent = new Date(year, month - 1, 1).toLocaleDateString([], { month: "long", year: "numeric" });
  const newestMonth = monthKey(recordingDates[0].date);
  const oldestMonth = monthKey(recordingDates.at(-1).date);
  calendarPrev.disabled = calendarMonth <= oldestMonth;
  calendarNext.disabled = calendarMonth >= newestMonth;

  const monthDates = recordingDates.filter(date => monthKey(date.date) === calendarMonth);
  const busiest = Math.max(1, ...monthDates.map(date => date.videos));
  const today = localDateKey();
  const leadingBlanks = new Date(year, month - 1, 1).getDay();
  const daysInMonth = new Date(year, month, 0).getDate();
  const cells = [];
  for (let blank = 0; blank < leadingBlanks; blank += 1) {
    cells.push(Object.assign(document.createElement("span"), { className: "calendar-blank" }));
  }
  for (let day = 1; day <= daysInMonth; day += 1) {
    const key = `${calendarMonth}-${String(day).padStart(2, "0")}`;
    const index = recordingDateIndex.get(key);
    const date = index === undefined ? null : recordingDates[index];
    const cell = document.createElement("button");
    cell.type = "button";
    cell.dataset.date = key;
    const classes = ["calendar-day"];
    if (key === today) classes.push("today");
    if (date) {
      classes.push(`heat-${Math.max(1, Math.ceil((date.videos / busiest) * 4))}`);
      if (key === activeRecordingDate) classes.push("selected");
      cell.innerHTML = `<span>${day}</span><small>${date.videos}</small>`;
      cell.title = `${formatDateKey(key, { weekday: "long", month: "long", day: "numeric" })}: ${videoCountText(date.videos)} · people ${date.persons || 0} · vehicles ${date.vehicles || 0} · other ${date.other || 0}`;
      cell.setAttribute("aria-label", cell.title);
      cell.setAttribute("aria-pressed", String(key === activeRecordingDate));
      cell.tabIndex = key === activeRecordingDate || (!monthDates.some(item => item.date === activeRecordingDate) && date === monthDates[0]) ? 0 : -1;
      cell.addEventListener("click", () => selectRecordingDate(key));
    } else {
      classes.push("empty");
      cell.disabled = true;
      cell.innerHTML = `<span>${day}</span>`;
      cell.setAttribute("aria-label", `${formatDateKey(key, { month: "long", day: "numeric" })}: no recordings`);
    }
    cell.className = classes.join(" ");
    cells.push(cell);
  }
  calendarGrid.replaceChildren(...cells);
}

function renderDateNavigator() {
  const hasDates = recordingDates.length > 0;
  dateNavigator.classList.toggle("hidden", !hasDates);
  recentDaysLabel.classList.toggle("hidden", !hasDates);
  if (!hasDates) {
    dateList.replaceChildren();
    return;
  }
  const index = recordingDateIndex.get(activeRecordingDate);
  const active = index === undefined ? null : recordingDates[index];
  datePickerLabel.textContent = active
    ? formatDateKey(active.date, { weekday: "short", month: "short", day: "numeric", year: "numeric" })
    : "Choose a day";
  datePickerMeta.textContent = active ? videoCountText(active.videos) : "";
  dateOlderButton.disabled = index === undefined || index >= recordingDates.length - 1;
  dateNewerButton.disabled = index === undefined || index <= 0;
  const oldest = recordingDates.at(-1).date;
  const newest = recordingDates[0].date;
  dateRangeNote.textContent = `${recordingDates.length} ${recordingDates.length === 1 ? "day" : "days"} with recordings · ${formatDateKey(oldest, { month: "short", day: "numeric", year: "numeric" })} – ${formatDateKey(newest, { month: "short", day: "numeric", year: "numeric" })}`;
  renderRecentDays();
  if (!dateCalendar.classList.contains("hidden")) renderCalendar();
}

function openCalendar() {
  calendarMonth = monthKey(activeRecordingDate || recordingDates[0].date);
  dateCalendar.classList.remove("hidden");
  datePickerToggle.setAttribute("aria-expanded", "true");
  renderCalendar();
  (calendarGrid.querySelector(".calendar-day[tabindex='0']") || calendarGrid.querySelector(".calendar-day:not(.empty)"))?.focus();
}

function closeCalendar({ restoreFocus = false } = {}) {
  if (dateCalendar.classList.contains("hidden")) return;
  dateCalendar.classList.add("hidden");
  datePickerToggle.setAttribute("aria-expanded", "false");
  if (restoreFocus) datePickerToggle.focus();
}

document.querySelector("#calendar-weekdays").replaceChildren(...Array.from({ length: 7 }, (_, day) => {
  // 2023-01-01 was a Sunday, matching the grid's Sunday-first columns.
  const label = document.createElement("span");
  label.textContent = new Date(2023, 0, 1 + day).toLocaleDateString([], { weekday: "narrow" });
  return label;
}));

datePickerToggle.addEventListener("click", () => {
  if (dateCalendar.classList.contains("hidden")) openCalendar();
  else closeCalendar();
});
dateOlderButton.addEventListener("click", () => stepRecordingDate("older"));
dateNewerButton.addEventListener("click", () => stepRecordingDate("newer"));
calendarPrev.addEventListener("click", () => { calendarMonth = shiftMonth(calendarMonth, -1); renderCalendar(); });
calendarNext.addEventListener("click", () => { calendarMonth = shiftMonth(calendarMonth, 1); renderCalendar(); });
document.querySelector("#calendar-latest").addEventListener("click", () => {
  if (recordingDates.length) selectRecordingDate(recordingDates[0].date);
});
calendarGrid.addEventListener("keydown", event => {
  const offsets = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 };
  const current = event.target.closest?.(".calendar-day");
  if (!(event.key in offsets) || !current) return;
  event.preventDefault();
  // Move to the nearest day with recordings in the pressed direction.
  const step = offsets[event.key];
  const target = dateFromKey(current.dataset.date);
  for (let attempt = 0; attempt < 62; attempt += 1) {
    target.setDate(target.getDate() + step);
    const key = dateKeyOf(target);
    if (key < recordingDates.at(-1).date || key > recordingDates[0].date) return;
    if (recordingDateIndex.has(key)) {
      if (monthKey(key) !== calendarMonth) {
        calendarMonth = monthKey(key);
        renderCalendar();
      }
      calendarGrid.querySelectorAll(".calendar-day").forEach(day => { day.tabIndex = day.dataset.date === key ? 0 : -1; });
      calendarGrid.querySelector(`[data-date="${key}"]`)?.focus();
      return;
    }
  }
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !dateCalendar.classList.contains("hidden")) {
    closeCalendar({ restoreFocus: true });
    return;
  }
  // ← / → step between recording days when focus is on the date controls.
  if (!dateNavigator.contains(event.target) || dateCalendar.contains(event.target)) return;
  if (event.key === "ArrowLeft") { event.preventDefault(); stepRecordingDate("older"); }
  if (event.key === "ArrowRight") { event.preventDefault(); stepRecordingDate("newer"); }
});
document.addEventListener("click", event => {
  if (!dateCalendar.classList.contains("hidden") && !event.target.closest(".date-picker")) closeCalendar();
});

async function loadDates(preferredDate = selectedDate) {
  const response = await fetch(`${appBase}/api/dates`);
  if (!response.ok) throw new Error("Unable to load event dates.");
  const dates = await response.json();
  recordingDates = dates;
  recordingDateIndex = new Map(dates.map((date, index) => [date.date, index]));
  emptyState.classList.toggle("hidden", dates.length > 0);
  const activeDate = recordingDateIndex.has(preferredDate) ? preferredDate : dates[0]?.date;
  activeRecordingDate = activeDate || "";
  renderDateNavigator();
  if (activeDate && activeDate !== selectedDate) {
    await loadEvents(activeDate, { rolling: !selectedDate });
  } else if (!activeDate && !selectedDate) {
    await loadEvents(localDateKey(), { rolling: true });
  } else if (!activeDate) {
    eventSection.classList.add("hidden");
  }
}

async function loadEvents(
  date,
  { refresh = false, append = false, rolling } = {},
) {
  if (!refresh && !append) {
    if (rolling !== undefined) configureTimeline(date, rolling);
    else if (date !== selectedDate) configureTimeline(date, rollingTimeline);
    selectedDate = date;
    if (date !== activeRecordingDate && (recordingDateIndex.has(date) || !recordingDates.length)) {
      activeRecordingDate = date;
      renderDateNavigator();
    }
    loadedEvents = [];
    totalEvents = 0;
    eventGrid.replaceChildren();
  }
  const cursor = append ? loadedEvents.at(-1) : null;
  const parameters = new URLSearchParams({ limit: String(EVENT_PAGE_SIZE) });
  let start;
  let end;
  if (rollingTimeline) {
    start = new Date(timelineAnchor + Number(timelineFrom.value) * MINUTE_MS).toISOString();
    end = new Date(timelineAnchor + Number(timelineTo.value) * MINUTE_MS).toISOString();
    parameters.set("from_time", start);
    parameters.set("to_time", end);
  } else {
    parameters.set("date", date);
    parameters.set("from_minute", timelineFrom.value);
    parameters.set("to_minute", timelineTo.value);
  }
  for (const category of selectedFilters) {
    parameters.append("category", category);
  }
  if (cursor) {
    parameters.set("before_time", cursor.detected_at);
    parameters.set("before_id", String(cursor.id));
  }
  const response = await fetch(`${appBase}/api/events?${parameters}`);
  if (!response.ok) throw new Error("Unable to load recordings.");
  const result = await response.json();
  if (!append) await loadTimeline(date);
  if (append) {
    loadedEvents.push(...result.events);
  } else if (refresh) {
    const refreshedIds = new Set(result.events.map(event => event.id));
    const withinWindow = event => {
      const inTimeWindow = rollingTimeline
        ? new Date(event.detected_at).getTime() >= Date.parse(start)
          && new Date(event.detected_at).getTime() < Date.parse(end)
        : (() => {
          const parts = new Intl.DateTimeFormat("en-US", {
            timeZone: serverTimezone, hour: "2-digit", minute: "2-digit",
            hourCycle: "h23",
          }).formatToParts(new Date(event.detected_at));
          const fields = Object.fromEntries(parts.map(part => [part.type, part.value]));
          const minute = Number(fields.hour) * 60 + Number(fields.minute);
          return minute >= Number(timelineFrom.value) && minute < Number(timelineTo.value);
        })();
      return inTimeWindow && [...selectedFilters].every(category => event[category] > 0);
    };
    loadedEvents = [
      ...result.events,
      ...loadedEvents.filter(
        event => !refreshedIds.has(event.id) && withinWindow(event),
      ),
    ];
  } else {
    loadedEvents = result.events;
  }
  totalEvents = result.total;
  loadMoreButton.dataset.hasMore = String(
    result.has_more && (!refresh || loadedEvents.length < result.total),
  );
  document.querySelector("#selected-date").textContent = rollingTimeline
    ? `Rolling 48-hour history · ${formatTimelineMinute(Number(timelineFrom.value))} – ${formatTimelineMinute(Number(timelineTo.value))}`
    : new Date(`${date}T12:00:00`).toLocaleDateString([], {
      weekday: "long", year: "numeric", month: "long", day: "numeric",
    });
  document.querySelector("#selected-period").textContent = rollingTimeline
    ? "SELECTED TIME RANGE"
    : "SELECTED DAY";
  eventSection.classList.remove("hidden");
  renderEvents();
}

function renderEvents() {
  const events = selectedFilters.size === 0
    ? loadedEvents
    : loadedEvents.filter(event => [...selectedFilters].some(category => event[category] > 0));
  document.querySelector("#event-count").textContent =
    `Showing ${events.length} of ${totalEvents} ${totalEvents === 1 ? "video" : "videos"}`;
  loadMoreButton.classList.toggle(
    "hidden",
    loadMoreButton.dataset.hasMore !== "true",
  );
  eventGrid.replaceChildren();
  filterEmptyState.classList.toggle("hidden", events.length > 0 || loadedEvents.length === 0);
  eventGrid.classList.toggle("hidden", events.length === 0);
  events.forEach(event => {
    const card = document.createElement("button");
    const hasPerson = event.persons > 0;
    const alertChannels = Array.isArray(event.alert_channels)
      ? event.alert_channels
          .map(channel => ({ email: "Email", whatsapp: "WhatsApp" })[channel])
          .filter(Boolean)
      : [];
    card.className = `event-card${hasPerson ? " has-person" : ""}`;
    const accessibleLabels = [];
    if (hasPerson) accessibleLabels.push("person detected");
    if (alertChannels.length) accessibleLabels.push(`alert sent by ${alertChannels.join(" and ")}`);
    accessibleLabels.push(
      alertChannels.length ? "notification sent" : "notification not sent",
    );
    card.setAttribute(
      "aria-label",
      `${accessibleLabels.join("; ")} in ${event.camera_name} recording`,
    );
    const labels = categoryText(event);
    const alertBadge = alertChannels.length
      ? `<span class="alert-badge" title="Notification successfully sent">Alert sent · ${escapeHtml(alertChannels.join(" + "))}</span>`
      : "";
    const notificationStatus = alertChannels.length
      ? `<span class="notification-status-icon notification-sent" role="img" aria-label="Notification sent" title="Notification sent"><span aria-hidden="true">✓</span></span>`
      : `<span class="notification-status-icon notification-not-sent" role="img" aria-label="Notification not sent" title="Notification not sent"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 9a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4M4 4l16 16"/></svg></span>`;
    // The clip is saved before its detection boxes are drawn in; the page refresh clears this.
    const processing = event.overlay_state === "pending";
    const mediaState = processing
      ? `<span class="processing-overlay" title="Detection boxes are being added to this video. It plays now without them."><span class="processing-spinner" aria-hidden="true"></span>Processing video…</span>`
      : `<span class="play-icon">▶</span>`;
    if (processing) card.classList.add("is-processing");
    card.innerHTML = `<div class="thumbnail-wrap"><img src="${event.thumbnail_url}" alt="" loading="lazy">${alertBadge}${notificationStatus}${mediaState}<span class="duration">${Math.round(event.duration)} sec</span></div><div class="event-card-body"><div class="event-card-top"><strong>${escapeHtml(event.camera_name)}</strong><time>${formatTime(event.detected_at)}</time></div><div class="event-card-tags">${labels.length ? labels.map(label => `<span>${escapeHtml(label)}</span>`).join("") : "<span>Motion event</span>"}</div></div>`;
    card.addEventListener("click", () => openEvent(event));
    eventGrid.append(card);
  });
}

loadMoreButton.addEventListener("click", async () => {
  loadMoreButton.disabled = true;
  try {
    await loadEvents(selectedDate, { append: true });
  } catch (error) {
    document.querySelector("#system-status").textContent = error.message;
  } finally {
    loadMoreButton.disabled = false;
  }
});

function updateFilterControls() {
  for (const button of filterButtons) {
    const selected = selectedFilters.has(button.dataset.filter);
    button.setAttribute("aria-pressed", String(selected));
    button.classList.toggle("selected", selected);
  }
  const showAll = selectedFilters.size === 0;
  clearFiltersButton.setAttribute("aria-pressed", String(showAll));
  clearFiltersButton.classList.toggle("selected", showAll);
}

for (const slider of [timelineFrom, timelineTo]) {
  slider.addEventListener("input", () => {
    const from = Number(timelineFrom.value);
    const to = Number(timelineTo.value);
    if (to - from < TIMELINE_MIN_GAP) {
      if (slider === timelineFrom) {
        timelineTo.value = String(Math.min(timelineDomainMinutes, from + TIMELINE_MIN_GAP));
      } else {
        timelineFrom.value = String(Math.max(0, to - TIMELINE_MIN_GAP));
      }
    }
    const adjustedFrom = Number(timelineFrom.value);
    const adjustedTo = Number(timelineTo.value);
    if (adjustedTo - adjustedFrom > TIMELINE_MAX_SPAN) {
      if (slider === timelineFrom) {
        timelineTo.value = String(adjustedFrom + TIMELINE_MAX_SPAN);
      } else {
        timelineFrom.value = String(adjustedTo - TIMELINE_MAX_SPAN);
      }
    }
    updateTimelineSelection();
  });
}

document.querySelector("[data-close-drilldown]").addEventListener("click", () => {
  timelineDrilldown.classList.add("hidden");
});

document.querySelector("#timeline-apply").addEventListener("click", async () => {
  if (!selectedDate) return;
  const button = document.querySelector("#timeline-apply");
  button.disabled = true;
  try {
    await loadEvents(selectedDate);
  } catch (error) {
    document.querySelector("#system-status").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

document.querySelector("#timeline-reset").addEventListener("click", async () => {
  if (!selectedDate) return;
  try {
    if (!rollingTimeline) {
      configureTimeline(localDateKey(), true);
    } else {
      timelineFrom.value = "0";
      timelineTo.value = String(timelineDomainMinutes);
      updateTimelineSelection();
    }
    await loadEvents(localDateKey());
    eventSection.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (error) {
    document.querySelector("#system-status").textContent = error.message;
  }
});

document.querySelector("#timeline-refresh").addEventListener("click", async event => {
  const button = event.currentTarget;
  const from = Number(timelineFrom.value);
  const to = Number(timelineTo.value);
  const today = localDateKey();
  button.disabled = true;
  try {
    configureTimeline(today, true);
    timelineFrom.value = String(Math.min(from, timelineDomainMinutes - TIMELINE_MIN_GAP));
    timelineTo.value = String(Math.min(
      Math.max(to, Number(timelineFrom.value) + TIMELINE_MIN_GAP),
      timelineDomainMinutes,
      Number(timelineFrom.value) + TIMELINE_MAX_SPAN,
    ));
    updateTimelineSelection();
    await loadEvents(today);
  } catch (error) {
    document.querySelector("#system-status").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

for (const button of filterButtons) {
  button.addEventListener("click", () => {
    const category = button.dataset.filter;
    if (selectedFilters.has(category)) selectedFilters.delete(category);
    else selectedFilters.add(category);
    updateFilterControls();
    if (selectedDate) loadEvents(selectedDate);
  });
}

clearFiltersButton.addEventListener("click", () => {
  selectedFilters.clear();
  updateFilterControls();
  if (selectedDate) loadEvents(selectedDate);
});

updateFilterControls();

function openEvent(event) {
  document.querySelector("#dialog-title").textContent = `${event.camera_name} · ${formatTime(event.detected_at)}`;
  document.querySelector("#event-tags").innerHTML = categoryText(event).map(label => `<span class="tag">${escapeHtml(label)}</span>`).join("");
  video.src = event.video_url;
  // Detection time always falls inside the clip, so Playback opens on this recording.
  const detectedAt = Date.parse(event.detected_at);
  document.querySelector("#dialog-playback").href =
    `${appBase}/playback?${new URLSearchParams({ camera: event.camera_id, t: String(Math.floor(detectedAt / 1000)) })}`;
  dialog.showModal();
  video.play().catch(() => {});
}

document.querySelector("#dialog-close").addEventListener("click", () => {
  video.pause();
  video.removeAttribute("src");
  video.load();
  dialog.close();
});
dialog.addEventListener("click", event => {
  if (event.target === dialog) document.querySelector("#dialog-close").click();
});

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
}

async function refresh() {
  try {
    await loadStitchLayouts();
    await loadCameras();
    await loadDates();
  } catch (error) {
    document.querySelector("#system-status").textContent = error.message;
  }
}

async function refreshMemoryUsage() {
  const memoryLabel = document.querySelector("#memory-usage");
  try {
    const response = await fetch(`${appBase}/api/system/memory`);
    if (!response.ok) throw new Error("Memory usage unavailable");
    const memory = await response.json();
    memoryLabel.textContent = `App RSS: ${memory.rss_megabytes.toLocaleString()} MB`;
    memoryLabel.title = `Current resident memory for this web process: ${memory.rss_bytes.toLocaleString()} bytes`;
  } catch {
    memoryLabel.textContent = "App RSS unavailable";
  }
}

async function refreshHealthSummary() {
  const chip = document.querySelector("#health-chip");
  const notice = document.querySelector("#cpu-detection-notice");
  try {
    const response = await fetch(`${appBase}/api/health`, { cache: "no-store" });
    if (!response.ok) throw new Error("Health unavailable");
    const report = await response.json();
    const labels = { ok: "OK", warning: "Warning", error: "Problem" };
    chip.textContent = `Health: ${labels[report.status] || report.status}`;
    chip.className = `health-chip status-${report.status}`;
    const problems = report.checks.filter((check) => check.status === "error" || check.status === "warning");
    chip.title = problems.length ? problems.map((check) => `${check.title}: ${check.summary}`).join("\n") : "All health checks passed.";
    const detection = report.detection;
    const onCpu = Boolean(detection && !detection.using_gpu);
    notice.classList.toggle("hidden", !onCpu);
    if (onCpu && detection.cpu_reason) {
      document.querySelector("#cpu-detection-reason").textContent = detection.cpu_reason;
    }
  } catch {
    chip.textContent = "Health: unavailable";
    chip.className = "health-chip status-warning";
  }
}

refresh();
refreshMemoryUsage();
refreshHealthSummary();
window.setInterval(refreshMemoryUsage, 30000);
window.setInterval(refreshHealthSummary, 30000);
window.setInterval(async () => {
  try {
    const previousCamera = cameraSelect.value;
    await loadStitchLayouts();
    await loadCameras(previousCamera);
    await loadDates(selectedDate);
    if (selectedDate) await loadEvents(selectedDate, { refresh: true });
  } catch (error) {
    document.querySelector("#system-status").textContent = error.message;
  }
}, 30000);
