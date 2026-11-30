// Timeline snapshot settings on the Configuration page.
(() => {
  const appBase = document.body.dataset.appBase;
  const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
  const panel = document.querySelector("#timeline-snapshots");
  const $ = selector => panel.querySelector(selector);
  const fields = {
    enabled: $("#snapshot-enabled"),
    interval_seconds: $("#snapshot-interval"),
    width: $("#snapshot-width"),
    quality: $("#snapshot-quality"),
    retention_days: $("#snapshot-retention"),
  };
  const status = $("#snapshot-status");
  let averageBytes = null;
  let cameras = 0;

  // Keep these controls out of the main configuration form and its validation.
  const ownForm = document.createElement("form");
  ownForm.id = "snapshot-form";
  ownForm.addEventListener("submit", event => event.preventDefault());
  document.body.append(ownForm);
  panel.querySelectorAll("input, select, button").forEach(control => control.setAttribute("form", ownForm.id));

  const setStatus = (text, error = false) => {
    status.textContent = text;
    status.classList.toggle("configuration-error", error);
  };

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes)) return "–";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let value = bytes;
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
    return `${value.toFixed(unit === 0 ? 0 : value < 10 ? 2 : 1)} ${units[unit]}`;
  }

  function read() {
    return {
      enabled: fields.enabled.checked,
      interval_seconds: Number(fields.interval_seconds.value),
      width: Number(fields.width.value),
      quality: Number(fields.quality.value),
      retention_days: Number(fields.retention_days.value),
    };
  }

  // The estimate uses the average size of stored snapshots, so it updates as you change the interval.
  function updateEstimate() {
    const settings = read();
    if (!settings.enabled) {
      $("#snapshot-per-day").textContent = "Off";
      $("#snapshot-per-day-detail").textContent = "No new snapshots are saved.";
      $("#snapshot-retained").textContent = "–";
      return;
    }
    const perCameraPerDay = 86400 / Math.max(5, settings.interval_seconds || 5);
    $("#snapshot-per-day-detail").textContent =
      `${Math.round(perCameraPerDay).toLocaleString()} snapshots per camera per day × ${cameras} camera${cameras === 1 ? "" : "s"}`;
    if (!averageBytes) {
      $("#snapshot-per-day").textContent = "Measuring…";
      $("#snapshot-retained").textContent = "–";
      return;
    }
    const perDay = averageBytes * perCameraPerDay * cameras;
    $("#snapshot-per-day").textContent = formatBytes(perDay);
    $("#snapshot-retained").textContent = formatBytes(perDay * (settings.retention_days || 1));
  }

  async function load() {
    const response = await fetch(`${appBase}/api/snapshots`, { cache: "no-store" });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.description || "Unable to load snapshot settings.");
    fields.enabled.checked = data.settings.enabled;
    fields.interval_seconds.value = data.settings.interval_seconds;
    fields.width.value = String(data.settings.width);
    fields.quality.value = data.settings.quality;
    fields.retention_days.value = data.settings.retention_days;
    averageBytes = data.storage.average_bytes;
    cameras = data.cameras;
    $("#snapshot-stored").textContent = formatBytes(data.storage.bytes);
    $("#snapshot-files").textContent = `${data.storage.files.toLocaleString()} snapshot files`;
    updateEstimate();
  }

  Object.values(fields).forEach(field => field.addEventListener("input", updateEstimate));
  $("#snapshot-save").addEventListener("click", async () => {
    if (!ownForm.reportValidity()) return;
    setStatus("Saving…");
    try {
      const response = await fetch(`${appBase}/api/snapshots`, {
        method: "PUT",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken },
        body: JSON.stringify(read()),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.description || "Unable to save snapshot settings.");
      setStatus("Snapshot settings saved and applied.");
    } catch (error) {
      setStatus(error.message, true);
    }
  });

  load().catch(error => setStatus(error.message, true));
})();
