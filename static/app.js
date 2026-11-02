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
    link.innerHTML = `<span class="camera-status ${camera.state === "connected" ? "online" : ""}"></span><span>${escapeHtml(camera.name)}</span>`;
    link.addEventListener("click", () => { cameraSelect.value = camera.id; showLive(camera.id); });
    cameraList.append(link);
  });
  if (cameras.length) {
    const cameraId = cameras.some(camera => camera.id === preferredCamera)
      ? preferredCamera : cameras[0].id;
    cameraSelect.value = cameraId;
    if (cameraId !== preferredCamera || !liveImage.dataset.cameraId) {
      showLive(cameraId);
    } else {
      const camera = cameras.find(item => item.id === cameraId);
      document.querySelector("#camera-connection").textContent = camera.state === "connected"
        ? "Connected" : camera.last_error || camera.state;
    }
  } else {
    cameraSelect.replaceChildren(new Option("No cameras configured", ""));
    liveImage.removeAttribute("src");
    liveImage.dataset.cameraId = "";
    liveToggle.disabled = true;
    liveImage.classList.add("hidden");
    liveCaption.classList.add("hidden");
    placeholder.classList.remove("hidden");
  }
}

function showLive(cameraId) {
  const camera = cameras.find(item => item.id === cameraId);
  if (!camera) return;
  document.querySelector("#live-title").textContent = camera.name;
  document.querySelector("#live-camera-name").textContent = camera.name;
  document.querySelector("#camera-connection").textContent = camera.state === "connected" ? "Connected" : camera.last_error || camera.state;
  liveImage.dataset.cameraId = camera.id;
  liveToggle.disabled = false;
  liveToggle.textContent = liveStreamRunning ? "Stop stream" : "Start stream";
  liveToggle.setAttribute("aria-pressed", String(liveStreamRunning));
  if (liveStreamRunning) {
    liveImage.removeAttribute("src");
    liveImage.src = `${appBase}/live/${encodeURIComponent(camera.id)}?t=${Date.now()}`;
    liveImage.classList.remove("hidden");
    placeholder.classList.add("hidden");
    liveCaption.classList.remove("hidden");
  } else {
    liveImage.removeAttribute("src");
    liveImage.classList.add("hidden");
    placeholder.classList.remove("hidden");
    document.querySelector("#placeholder-title").textContent = "Live stream stopped";
    document.querySelector("#placeholder-description").textContent = "Select Start stream to resume viewing. Camera detection and recording continue.";
    liveCaption.classList.add("hidden");
  }
}

cameraSelect.addEventListener("change", () => showLive(cameraSelect.value));
liveToggle.addEventListener("click", () => {
  liveStreamRunning = !liveStreamRunning;
  showLive(cameraSelect.value);
});

async function loadDates(preferredDate = selectedDate) {
  const response = await fetch(`${appBase}/api/dates`);
  if (!response.ok) throw new Error("Unable to load event dates.");
  const dates = await response.json();
  dateList.replaceChildren();
  emptyState.classList.toggle("hidden", dates.length > 0);
  const activeDate = dates.some(date => date.date === preferredDate)
    ? preferredDate : dates[0]?.date;
  dates.forEach((date, index) => {
    const card = document.createElement("button");
    card.className = `date-card${date.date === activeDate ? " selected" : ""}`;
    card.innerHTML = `<span class="date-icon">▦</span><span class="date-main"><strong>${new Date(`${date.date}T12:00:00`).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" })}</strong><small>${date.videos} ${date.videos === 1 ? "video" : "videos"}</small></span><span class="date-stats"><span title="Videos with people"><i class="person-key"></i>P ${date.persons || 0}</span><span title="Videos with vehicles"><i class="vehicle-key"></i>V ${date.vehicles || 0}</span><span title="Videos with animals (other)"><i class="animal-key"></i>O ${date.other || 0}</span></span>`;
    card.addEventListener("click", () => {
      document.querySelectorAll(".date-card").forEach(item => item.classList.remove("selected"));
      card.classList.add("selected");
      loadEvents(date.date, { rolling: false });
    });
    dateList.append(card);
  });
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
    card.innerHTML = `<div class="thumbnail-wrap"><img src="${event.thumbnail_url}" alt="" loading="lazy">${alertBadge}${notificationStatus}<span class="play-icon">▶</span><span class="duration">${Math.round(event.duration)} sec</span></div><div class="event-card-body"><div class="event-card-top"><strong>${escapeHtml(event.camera_name)}</strong><time>${formatTime(event.detected_at)}</time></div><div class="event-card-tags">${labels.length ? labels.map(label => `<span>${escapeHtml(label)}</span>`).join("") : "<span>Motion event</span>"}</div></div>`;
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

refresh();
refreshMemoryUsage();
window.setInterval(refreshMemoryUsage, 30000);
window.setInterval(async () => {
  try {
    const previousCamera = cameraSelect.value;
    await loadCameras(previousCamera);
    await loadDates(selectedDate);
    if (selectedDate) await loadEvents(selectedDate, { refresh: true });
  } catch (error) {
    document.querySelector("#system-status").textContent = error.message;
  }
}, 30000);
