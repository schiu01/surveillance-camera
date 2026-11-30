// Disk cleanup panel: settings, last-run summary, history, and manual runs.
(() => {
  const appBase = document.body.dataset.appBase;
  const serverTimezone = document.body.dataset.timezone || undefined;
  const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
  const panel = document.querySelector("#disk-cleanup");
  const $ = selector => panel.querySelector(selector);
  const enabledInput = $("#cleanup-enabled");
  const thresholdInput = $("#cleanup-threshold");
  const targetInput = $("#cleanup-target");
  const maxAgeInput = $("#cleanup-max-age");
  const status = $("#cleanup-status");
  const runButton = $("#cleanup-run");
  let pollTimer = 0;
  let settingsLoaded = false;
  let savedSettings = null;

  // Keep these controls out of the main configuration form and its validation.
  const ownForm = document.createElement("form");
  ownForm.id = "cleanup-form";
  ownForm.addEventListener("submit", event => event.preventDefault());
  document.body.append(ownForm);
  panel.querySelectorAll("input, button").forEach(control => control.setAttribute("form", ownForm.id));

  const setStatus = (text, error = false) => {
    status.textContent = text;
    status.classList.toggle("configuration-error", error);
  };

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes)) return "–";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let value = Math.abs(bytes);
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
    return `${bytes < 0 ? "-" : ""}${value.toFixed(unit === 0 ? 0 : value < 10 ? 2 : 1)} ${units[unit]}`;
  }

  function formatTime(iso) {
    try {
      return new Date(iso).toLocaleString([], {
        timeZone: serverTimezone, dateStyle: "medium", timeStyle: "short",
      });
    } catch {
      return new Date(iso).toLocaleString();
    }
  }

  function ago(iso) {
    const minutes = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
    if (minutes < 1) return "just now";
    if (minutes < 60) return `${minutes} min ago`;
    const hours = Math.round(minutes / 60);
    if (hours < 48) return `${hours} h ago`;
    return `${Math.round(hours / 24)} days ago`;
  }

  const outcome = run => {
    if (run.status === "failed") return `Failed: ${run.error || "unknown error"}`;
    if (run.status === "skipped") return run.reason || "Skipped";
    return run.events_removed
      ? `Removed ${run.events_removed} recording${run.events_removed === 1 ? "" : "s"}`
      : "Nothing to remove";
  };
  const usageChange = run =>
    `${run.used_percent_before.toFixed(1)}% (${formatBytes(run.used_bytes_before)}) → ` +
    `${run.used_percent_after.toFixed(1)}% (${formatBytes(run.used_bytes_after)})`;

  function render(data) {
    const { settings, disk, last_run: lastRun, last_removal: lastRemoval, runs } = data;
    savedSettings = settings;
    if (!settingsLoaded) {
      enabledInput.checked = settings.enabled;
      thresholdInput.value = settings.threshold_percent;
      targetInput.value = settings.target_percent;
      maxAgeInput.value = settings.max_age_days;
      settingsLoaded = true;
    }

    if (disk) {
      $("#cleanup-disk-percent").textContent = `${disk.used_percent.toFixed(1)}% used`;
      $("#cleanup-disk-detail").textContent =
        `${formatBytes(disk.used_bytes)} of ${formatBytes(disk.total_bytes)} · ${formatBytes(disk.free_bytes)} free`;
      const bar = $("#cleanup-disk-bar");
      bar.style.width = `${Math.min(100, disk.used_percent)}%`;
      bar.classList.toggle("over-threshold", disk.used_percent >= settings.threshold_percent);
    } else {
      $("#cleanup-disk-percent").textContent = "Unavailable";
    }
    $("#cleanup-threshold-mark").style.left = `${settings.threshold_percent}%`;
    $("#cleanup-target-mark").style.left = `${settings.target_percent}%`;

    if (lastRun) {
      $("#cleanup-last-time").textContent = `${formatTime(lastRun.started_at)} · ${ago(lastRun.started_at)}`;
      $("#cleanup-last-outcome").textContent = `${lastRun.trigger === "manual" ? "Manual" : "Scheduled"} · ${outcome(lastRun)}`;
      $("#cleanup-last-sizes").textContent = `Disk used ${usageChange(lastRun)}`;
    }
    if (lastRemoval) {
      $("#cleanup-removal-time").textContent = `${formatTime(lastRemoval.started_at)} · ${ago(lastRemoval.started_at)}`;
      $("#cleanup-removal-counts").textContent =
        `${lastRemoval.files_removed} files from ${lastRemoval.events_removed} recordings · ${formatBytes(lastRemoval.bytes_freed)} freed`;
      $("#cleanup-removal-sizes").textContent = `Disk used ${usageChange(lastRemoval)}`;
    }

    const rows = runs.map(run => {
      const row = document.createElement("tr");
      if (run.status === "failed") row.className = "cleanup-failed";
      [
        formatTime(run.started_at),
        run.trigger === "manual" ? "Manual" : "Scheduled",
        outcome(run),
        String(run.files_removed),
        formatBytes(run.bytes_freed),
        usageChange(run),
      ].forEach(text => {
        const cell = document.createElement("td");
        cell.textContent = text;
        row.append(cell);
      });
      return row;
    });
    if (!rows.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 6;
      cell.textContent = "No cleanup runs recorded yet. The next scheduled run happens at quarter past the hour.";
      row.append(cell);
      rows.push(row);
    }
    $("#cleanup-history-rows").replaceChildren(...rows);

    runButton.disabled = data.running;
    if (data.running) setStatus("Cleanup is running…");
  }

  async function load() {
    const response = await fetch(`${appBase}/api/cleanup`, { cache: "no-store" });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.description || "Unable to load disk cleanup status.");
    render(data);
    return data;
  }

  function readSettings() {
    return {
      enabled: enabledInput.checked,
      threshold_percent: Number(thresholdInput.value),
      target_percent: Number(targetInput.value),
      max_age_days: Number(maxAgeInput.value),
    };
  }

  $("#cleanup-save").addEventListener("click", async () => {
    if (!ownForm.reportValidity()) return;
    setStatus("Saving…");
    try {
      const response = await fetch(`${appBase}/api/cleanup/settings`, {
        method: "PUT",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken },
        body: JSON.stringify(readSettings()),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.description || "Unable to save cleanup settings.");
      setStatus("Cleanup settings saved. They apply from the next run.");
      await load();
    } catch (error) {
      setStatus(error.message, true);
    }
  });

  async function pollUntilFinished(previousRunId) {
    window.clearTimeout(pollTimer);
    try {
      const data = await load();
      const latest = data.last_run;
      if (!data.running && latest && latest.id !== previousRunId) {
        setStatus(`Cleanup finished: ${outcome(latest)}. Disk used ${usageChange(latest)}.`, latest.status === "failed");
        return;
      }
    } catch (error) {
      setStatus(error.message, true);
      return;
    }
    pollTimer = window.setTimeout(() => pollUntilFinished(previousRunId), 1500);
  }

  runButton.addEventListener("click", async () => {
    const settings = savedSettings ?? readSettings();
    const unsaved = JSON.stringify(readSettings()) !== JSON.stringify({
      enabled: settings.enabled, threshold_percent: settings.threshold_percent,
      target_percent: settings.target_percent, max_age_days: settings.max_age_days,
    });
    const message = (unsaved ? "You have unsaved changes; this run uses the saved settings.\n\n" : "") + (settings.max_age_days
      ? `Run cleanup now? Recordings older than ${settings.max_age_days} days will be deleted, and if disk usage is at or above ${settings.threshold_percent}%, the oldest recordings will be deleted until it reaches ${settings.target_percent}%. This uses the saved settings.`
      : `Run cleanup now? If disk usage is at or above ${settings.threshold_percent}%, the oldest recordings will be deleted until it reaches ${settings.target_percent}%. This uses the saved settings.`);
    if (!window.confirm(message)) return;
    runButton.disabled = true;
    setStatus("Starting cleanup…");
    try {
      const before = await load();
      const response = await fetch(`${appBase}/api/cleanup/run`, {
        method: "POST",
        headers: { "X-CSRF-Token": csrfToken },
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.description || "Unable to start cleanup.");
      setStatus("Cleanup is running…");
      pollUntilFinished(before.last_run?.id);
    } catch (error) {
      setStatus(error.message, true);
      runButton.disabled = false;
    }
  });

  load().catch(error => setStatus(error.message, true));
  window.setInterval(() => {
    if (!document.hidden) load().catch(() => {});
  }, 60000);
})();
