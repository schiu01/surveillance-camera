const appBase = document.body.dataset.appBase;
const periodSelect = document.querySelector("#analytics-period");
const cameraSelect = document.querySelector("#analytics-camera");
const metricSelect = document.querySelector("#analytics-metric");
const refreshButton = document.querySelector("#analytics-refresh");
const errorMessage = document.querySelector("#analytics-error");
const serverTimezone = document.body.dataset.timezone || "UTC";
let latestReport = null;
let selectedDay = null;

function metricName(metric) {
  return {
    videos: "recorded clips",
    person_detections: "people detected",
    vehicle_detections: "vehicles detected",
    other_detections: "other objects detected",
  }[metric];
}

function formatNumber(value) {
  return Number(value || 0).toLocaleString();
}

function renderKpis(report) {
  const peakHour = report.busiest_hours
    .map(item => `${String(item.hour).padStart(2, "0")}:00`)
    .join(", ") || "No activity";
  const peakWeekday = report.busiest_weekdays
    .map(item => item.weekday)
    .join(", ") || "No activity";
  const values = [
    ["Recorded clips", formatNumber(report.total_videos)],
    ["Average per observed day", report.observed_days
      ? formatNumber(report.average_daily_videos) : "No data"],
    ["Busiest hour", peakHour],
    ["Busiest weekday", peakWeekday],
  ];
  const container = document.querySelector("#analytics-kpis");
  container.replaceChildren(...values.map(([label, value]) => {
    const card = document.createElement("article");
    card.className = "analytics-kpi panel";
    const caption = document.createElement("span");
    caption.textContent = label;
    const number = document.createElement("strong");
    number.textContent = value;
    card.append(caption, number);
    return card;
  }));
}

function makeBarChart(element, rows, {
  label, value, dateLabel = false, singularUnit = "clip", pluralUnit = "clips",
  onSelect = null,
}) {
  const observedValues = rows.map(value).filter(count => count !== null);
  const maximum = Math.max(1, ...observedValues);
  element.replaceChildren(...rows.map((row, index) => {
    const column = document.createElement("div");
    column.className = "bar-column";
    const barArea = document.createElement("div");
    barArea.className = "bar-area";
    const bar = document.createElement("span");
    bar.className = "activity-bar";
    const count = value(row);
    if (count === null) column.classList.add("no-data");
    bar.style.setProperty("--bar-height", `${count ? Math.max(4, count / maximum * 100) : 0}%`);
    const title = count === null
      ? `${label(row)}: no recorded data`
      : `${label(row)}: ${formatNumber(count)} ${count === 1 ? singularUnit : pluralUnit}`;
    column.title = title;
    bar.setAttribute("aria-label", title);
    if (onSelect) {
      column.setAttribute("role", "button");
      column.tabIndex = 0;
      column.setAttribute("aria-label", `${title}. Select to show recordings.`);
      column.addEventListener("click", () => onSelect(row));
      column.addEventListener("keydown", event => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onSelect(row);
        }
      });
    }
    if (count > 0) {
      const countLabel = document.createElement("span");
      countLabel.className = "bar-count";
      countLabel.textContent = formatNumber(count);
      bar.append(countLabel);
    }
    barArea.append(bar);
    const xLabel = document.createElement("span");
    xLabel.className = "bar-label";
    if (!dateLabel || index === 0 || index === rows.length - 1 || index % Math.ceil(rows.length / 8) === 0) {
      xLabel.textContent = label(row);
    }
    column.append(barArea, xLabel);
    return column;
  }));
}

function renderDailyChart(report) {
  const metric = metricSelect.value;
  makeBarChart(document.querySelector("#daily-chart"), report.daily, {
    label: row => row.date.slice(5),
    value: row => row.data_available ? row[metric] : null,
    dateLabel: true,
    singularUnit: metric === "videos" ? "clip" : "detection",
    pluralUnit: metric === "videos" ? "clips" : "detections",
    onSelect: row => {
      if (row.data_available) {
        selectedDay = row.date;
        loadDayActivity(selectedDay);
      }
    },
  });
  document.querySelector("#daily-chart-caption").textContent =
    `${formatNumber(report.daily.reduce((sum, item) => sum + item[metric], 0))} `
    + `${metricName(metric)} across ${report.observed_days} observed days `
    + `from ${report.from_date} through ${report.to_date}.`;
}

function renderDetectionSummary(report) {
  const categories = [
    ["People", report.detection_totals.person_detections, "people", "person_detections"],
    ["Vehicles", report.detection_totals.vehicle_detections, "vehicles", "vehicle_detections"],
    ["Other objects", report.detection_totals.other_detections, "other", "other_detections"],
  ];
  const container = document.querySelector("#detection-summary");
  container.replaceChildren(...categories.map(([label, count, category, metric]) => {
    const card = document.createElement("button");
    card.type = "button";
    card.className = `detection-total detection-${category}`;
    card.setAttribute("aria-pressed", String(metricSelect.value === metric));
    card.addEventListener("click", () => {
      metricSelect.value = metricSelect.value === metric ? "videos" : metric;
      renderDailyChart(latestReport);
      renderDetectionSummary(latestReport);
      renderTimePatternCharts(latestReport);
      renderTrend(latestReport);
      if (selectedDay) loadDayActivity(selectedDay);
    });
    const name = document.createElement("span");
    name.textContent = label;
    const value = document.createElement("strong");
    value.textContent = formatNumber(count);
    const unit = document.createElement("small");
    unit.textContent = "detections";
    card.append(name, value, unit);
    return card;
  }));
}

function renderTimePatternCharts(report) {
  const hourlyChart = document.querySelector("#hourly-chart");
  hourlyChart.dataset.metric = metricSelect.value;
  makeBarChart(document.querySelector("#hourly-chart"),
    report.hourly.map((videos, hour) => ({ hour, videos })), {
      label: row => `${String(row.hour).padStart(2, "0")}`,
      singularUnit: metricSelect.value === "videos" ? "clip" : "detection",
      pluralUnit: metricSelect.value === "videos" ? "clips" : "detections",
      value: row => {
        if (!report.observed_days) return null;
        return metricSelect.value === "videos"
          ? row.videos
          : report.hourly_detections[metricSelect.value][row.hour];
      },
      onSelect: row => loadHourRecordings(report, row.hour),
    });
  document.querySelector("#hourly-chart + .chart-caption").textContent =
    metricSelect.value === "videos"
      ? "Select a bar to list its recordings across the selected period in server local time."
      : `Highlighted bars show ${metricName(metricSelect.value)} by server-local hour. Select one to list matching recordings across the period.`;
  makeBarChart(document.querySelector("#weekday-chart"), report.weekday_videos, {
    label: row => row.weekday.slice(0, 3),
    singularUnit: metricSelect.value === "videos" ? "clip per day" : "detection per day",
    pluralUnit: metricSelect.value === "videos" ? "clips per day" : "detections per day",
    value: row => row.observed_days
      ? row[`average_${metricSelect.value}`]
      : null,
  });
}

function selectedCategory() {
  return {
    person_detections: "persons",
    vehicle_detections: "vehicles",
    other_detections: "animals",
  }[metricSelect.value];
}

function renderDayTimeline(activity) {
  const chart = document.querySelector("#day-timeline");
  chart.dataset.metric = metricSelect.value;
  document.querySelector("#analytics-day-title").textContent =
    `Activity on ${new Date(`${activity.date}T12:00:00`).toLocaleDateString([], {
      weekday: "long", year: "numeric", month: "long", day: "numeric",
    })}`;
  const categoryBins = {
    person_detections: activity.person_bins,
    vehicle_detections: activity.vehicle_bins,
    other_detections: activity.other_bins,
  }[metricSelect.value];
  const maximum = Math.max(1, ...activity.bins);
  chart.replaceChildren(...activity.bins.map((count, index) => {
    const hour = Math.floor(index / 2);
    const minute = index % 2 ? 30 : 0;
    const timeLabel = `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`;
    const categoryCount = categoryBins ? categoryBins[index] : 0;
    const categoryName = {
      person_detections: "clips with people",
      vehicle_detections: "clips with vehicles",
      other_detections: "clips with other objects",
    }[metricSelect.value];
    const title = `${timeLabel}: ${count} ${count === 1 ? "clip" : "clips"}`
      + (categoryName ? `, ${categoryCount} ${categoryName}` : "");
    const bin = document.createElement("button");
    bin.type = "button";
    bin.className = "day-bin";
    bin.setAttribute("aria-label", `${title}. Select to show recordings.`);
    bin.title = title;
    const barArea = document.createElement("span");
    barArea.className = "day-bin-area";
    const bar = document.createElement("span");
    bar.className = "day-bin-bar";
    bar.style.setProperty("--bar-height", `${count ? Math.max(4, count / maximum * 100) : 0}%`);
    if (categoryCount > 0) {
      bar.classList.add("category-hit");
      const marker = document.createElement("span");
      marker.className = "day-bin-marker";
      bar.append(marker);
    }
    if (count > 0) {
      const countLabel = document.createElement("span");
      countLabel.className = "day-bin-count";
      countLabel.textContent = formatNumber(count);
      bar.append(countLabel);
    }
    barArea.append(bar);
    const label = document.createElement("span");
    label.className = "day-bin-label";
    if (index % 6 === 0) label.textContent = timeLabel;
    bin.append(barArea, label);
    bin.addEventListener("click", () => loadDayBinRecordings(activity.date, index));
    return bin;
  }));
  document.querySelector("#day-timeline-caption").textContent =
    `${formatNumber(activity.bins.reduce((sum, count) => sum + count, 0))} clips across `
    + `48 half-hour server-local bins. Select a bar to list the recordings behind it.`;
  const legend = document.querySelector("#day-marker-legend");
  document.querySelector(".day-timeline-legend").dataset.metric = metricSelect.value;
  legend.textContent = {
    person_detections: "Clips with people detected",
    vehicle_detections: "Clips with vehicles detected",
    other_detections: "Clips with other objects detected",
  }[metricSelect.value] || "Select a detection category to highlight matching bins";
  chart.classList.toggle("no-category", metricSelect.value === "videos");
}

async function loadDayActivity(date) {
  const caption = document.querySelector("#day-timeline-caption");
  caption.textContent = "Loading selected-day activity…";
  try {
    const parameters = new URLSearchParams({ date });
    if (cameraSelect.value) parameters.set("camera_id", cameraSelect.value);
    const response = await fetch(`${appBase}/api/analytics/day?${parameters}`);
    const result = await response.json();
    if (!response.ok) throw new Error(result.description || "Unable to load daily activity.");
    renderDayTimeline(result);
  } catch (error) {
    caption.textContent = error.message;
  }
}

function renderRecordings(container, recordings) {
  container.replaceChildren();
  if (!recordings.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No recordings were captured in this histogram period.";
    container.append(empty);
    return;
  }
  recordings.forEach(recording => {
    const item = document.createElement("article");
    item.className = "drilldown-item";
    const details = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = recording.camera_name;
    const metadata = document.createElement("p");
    metadata.textContent = `${new Date(recording.detected_at).toLocaleString([], {
      timeZone: serverTimezone,
    })} · `
      + `${Math.round(recording.duration)} sec`
      + (recording.persons ? ` · ${recording.persons} people` : "")
      + (recording.vehicles ? ` · ${recording.vehicles} vehicles` : "")
      + (recording.animals ? ` · ${recording.animals} other` : "");
    details.append(heading, metadata);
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
    container.append(item);
  });
}

async function showDrilldownRecordings(parameters, titleText, description) {
  const panel = document.querySelector("#analytics-recording-drilldown");
  const title = document.querySelector("#analytics-recording-title");
  const status = document.querySelector("#analytics-recording-status");
  const list = document.querySelector("#analytics-recording-list");
  panel.classList.remove("hidden");
  title.textContent = titleText;
  status.textContent = "Loading recordings…";
  list.replaceChildren();
  panel.scrollIntoView({ behavior: "smooth", block: "start" });
  try {
    const response = await fetch(`${appBase}/api/analytics/recordings?${parameters}`);
    const result = await response.json();
    if (!response.ok) throw new Error(result.description || "Unable to load recordings.");
    renderRecordings(list, result.recordings);
    status.textContent = `${result.total} ${result.total === 1 ? "recording" : "recordings"} `
      + description;
  } catch (error) {
    status.textContent = error.message;
  }
}

async function loadHourRecordings(report, hour) {
  const parameters = new URLSearchParams({
    from_date: report.from_date,
    to_date: report.to_date,
    hour: String(hour),
  });
  if (cameraSelect.value) parameters.set("camera_id", cameraSelect.value);
  const category = selectedCategory();
  if (category) parameters.set("category", category);
  const hourLabel = `${String(hour).padStart(2, "0")}:00–${String(hour).padStart(2, "0")}:59`;
  showDrilldownRecordings(
    parameters,
    `Recordings at ${hourLabel}`,
    `from ${report.from_date} through ${report.to_date}.`,
  );
}

function loadDayBinRecordings(date, binIndex) {
  const parameters = new URLSearchParams({
    local_date: date,
    bin_index: String(binIndex),
  });
  if (cameraSelect.value) parameters.set("camera_id", cameraSelect.value);
  const category = selectedCategory();
  if (category) parameters.set("category", category);
  const hour = Math.floor(binIndex / 2);
  const minute = binIndex % 2 ? 30 : 0;
  const label = `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`;
  const endLabel = `${String(hour + (minute ? 1 : 0)).padStart(2, "0")}:${minute ? "00" : "30"}`;
  showDrilldownRecordings(
    parameters,
    `Recordings · ${date} ${label}–${endLabel}`,
    `in this 30-minute bin on ${date}.`,
  );
}

function renderTrend(report) {
  const trend = metricSelect.value === "videos"
    ? report.trend
    : report.detection_trends[metricSelect.value];
  const trendCard = document.querySelector("#trend-card");
  trendCard.dataset.direction = trend.direction;
  document.querySelector("#trend-commentary").textContent = trend.commentary;
  const badge = document.querySelector("#trend-badge");
  badge.textContent = trend.change_percent === null || trend.change_percent === undefined
    ? (trend.available ? trend.direction : "Building baseline")
    : `${trend.change_percent > 0 ? "+" : ""}${trend.change_percent}%`;
}

function renderReport(report) {
  latestReport = report;
  const knownCamera = cameraSelect.value;
  cameraSelect.replaceChildren(new Option("All cameras", ""));
  report.cameras.forEach(camera => cameraSelect.add(
    new Option(camera.camera_name, camera.camera_id),
  ));
  cameraSelect.value = report.cameras.some(camera => camera.camera_id === knownCamera)
    ? knownCamera : (report.camera_id || "");

  const availableDays = report.daily.filter(day => day.data_available);
  if (!availableDays.some(day => day.date === selectedDay)) {
    selectedDay = availableDays.length
      ? availableDays[availableDays.length - 1].date
      : report.to_date;
  }
  renderKpis(report);
  renderDailyChart(report);
  renderDetectionSummary(report);
  renderTimePatternCharts(report);
  loadDayActivity(selectedDay);
  renderTrend(report);
  document.querySelector("#analytics-footnote").textContent =
    `${report.metric_note} Detection totals count detected objects; video totals count `
    + `recorded clips that contain at least one detection. `
    + `Daily averages use ${report.observed_days} observed days; days without a snapshot `
    + `or retained event data are marked as unavailable.`;
  document.querySelector("#analytics-updated").textContent =
    `Report refreshed ${new Date().toLocaleString([], {
      timeZone: serverTimezone,
    })}. Period dates use server local time.`;
  errorMessage.classList.add("hidden");
}

async function loadReport() {
  refreshButton.disabled = true;
  errorMessage.classList.add("hidden");
  try {
    const parameters = new URLSearchParams({ days: periodSelect.value });
    if (cameraSelect.value) parameters.set("camera_id", cameraSelect.value);
    const response = await fetch(`${appBase}/api/analytics?${parameters}`);
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(detail.description || "Unable to load analytics report.");
    }
    renderReport(await response.json());
  } catch (error) {
    errorMessage.textContent = error.message;
    errorMessage.classList.remove("hidden");
  } finally {
    refreshButton.disabled = false;
  }
}

periodSelect.addEventListener("change", loadReport);
cameraSelect.addEventListener("change", loadReport);
refreshButton.addEventListener("click", loadReport);
metricSelect.addEventListener("change", () => {
  if (latestReport) {
    renderDailyChart(latestReport);
    renderDetectionSummary(latestReport);
    renderTimePatternCharts(latestReport);
    renderTrend(latestReport);
    if (selectedDay) loadDayActivity(selectedDay);
  }
});

document.querySelector("[data-close-drilldown]").addEventListener("click", () => {
  document.querySelector("#analytics-recording-drilldown").classList.add("hidden");
});

loadReport();
