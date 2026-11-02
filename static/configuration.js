const appBase = document.body.dataset.appBase;
const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
const form = document.querySelector("#configuration-form");
const cameraList = document.querySelector("#camera-config-list");
const notificationSchedule = document.querySelector("#notification-schedule");
const message = document.querySelector("#configuration-message");
const whatsappStatus = document.querySelector("#whatsapp-bridge-status");
const whatsappQr = document.querySelector("#whatsapp-pairing-qr");
const whatsappTestButton = document.querySelector("#whatsapp-test-button");
const whatsappTestStatus = document.querySelector("#whatsapp-test-status");
const whatsappEnabled = form.elements.namedItem("whatsapp_enabled");
const whatsappPhone = form.elements.namedItem("whatsapp_phone_number");
const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

function field(labelText, name, value, type = "text", required = true) {
  const label = document.createElement("label");
  label.textContent = labelText;
  const input = document.createElement("input");
  input.name = name;
  input.type = type;
  input.value = value ?? "";
  input.required = required;
  label.append(input);
  return { label, input };
}

function checkbox(labelText, name, checked) {
  const label = document.createElement("label");
  label.className = "configuration-checkbox";
  const input = document.createElement("input");
  input.type = "checkbox";
  input.name = name;
  input.checked = Boolean(checked);
  label.append(input, document.createTextNode(labelText));
  return { label, input };
}

function addCamera(camera = {}, preferences = {}) {
  const card = document.createElement("fieldset");
  card.className = "camera-config-card";
  const heading = document.createElement("div");
  heading.className = "camera-config-heading";
  const title = document.createElement("strong");
  title.textContent = camera.id ? `Camera · ${camera.name || camera.id}` : "New camera";
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "camera-remove-button";
  remove.textContent = "Remove";
  remove.addEventListener("click", () => card.remove());
  heading.append(title, remove);

  const fields = document.createElement("div");
  fields.className = "configuration-fields camera-fields";
  const controls = [
    field("Camera ID", "id", camera.id),
    field("Display name", "name", camera.name),
    field("Host or IP address", "host", camera.host),
    field("RTSP port", "port", camera.port ?? 554, "number"),
    field("Username", "username", camera.username ?? "", "text", false),
    field("Password", "password", "", "password", false),
    field("RTSP path", "path", camera.path),
  ];
  controls.forEach(({ label, input }) => {
    if (input.name === "port") {
      input.min = "1";
      input.max = "65535";
      input.step = "1";
    }
    if (input.name === "password") {
      input.autocomplete = "new-password";
      input.placeholder = camera.password_set
        ? "Saved — blank keeps current password"
        : "Optional";
    }
    fields.append(label);
  });
  const alerts = document.createElement("div");
  alerts.className = "camera-notification-settings";
  const recordingHeading = document.createElement("strong");
  recordingHeading.textContent = "Recording categories";
  const recordingOptions = document.createElement("div");
  recordingOptions.className = "camera-notification-options";
  const recordAnimal = checkbox(
    "Record detected animal movement",
    "record_animal",
    preferences.record_animal ?? true,
  );
  recordingOptions.append(recordAnimal.label);
  const alertHeading = document.createElement("strong");
  alertHeading.textContent = "Motion alert rules";
  const options = document.createElement("div");
  options.className = "camera-notification-options";
  [
    checkbox("People", "notify_person", preferences.notify_person),
    checkbox("Vehicles", "notify_vehicle", preferences.notify_vehicle),
    checkbox("Bounding box intersects hot zone", "notify_towards_camera", preferences.notify_towards_camera),
    checkbox("Moving lower-right", "notify_lower_right", preferences.notify_lower_right),
  ].forEach(({ label }) => options.append(label));
  const coordinateInputs = [
    field("Hot-zone left (X1, %)", "hot_zone_x1", preferences.hot_zone_x1 ?? 0, "range"),
    field("Hot-zone top (Y1, %)", "hot_zone_y1", preferences.hot_zone_y1 ?? Math.round((preferences.towards_camera_y ?? 0.7) * 100), "range"),
    field("Hot-zone right (X2, %)", "hot_zone_x2", preferences.hot_zone_x2 ?? 100, "range"),
    field("Hot-zone bottom (Y2, %)", "hot_zone_y2", preferences.hot_zone_y2 ?? 100, "range"),
  ];
  coordinateInputs.forEach(({ input }) => {
    input.min = "0";
    input.max = "100";
    input.step = "1";
    const output = document.createElement("output");
    output.textContent = `${input.value}%`;
    input.parentElement.append(output);
  });
  const coordinateFields = document.createElement("div");
  coordinateFields.className = "camera-hot-zone-coordinates";
  coordinateInputs.forEach(({ label }) => coordinateFields.append(label));
  const boundaryPreview = document.createElement("figure");
  boundaryPreview.className = "centroid-boundary-preview";
  boundaryPreview.innerHTML = `
    <svg viewBox="0 0 360 205" role="img"
         aria-label="Sample camera image showing a configurable rectangular hot zone and a person bounding box overlapping it">
      <rect x="44" y="16" width="292" height="146" rx="3" fill="#263641"/>
      <path d="M44 94h292v68H44z" fill="#46514c"/>
      <path d="M44 110 190 96 336 110v52H44z" fill="#62645c"/>
      <rect x="78" y="39" width="57" height="57" fill="#344b55" stroke="#718591"/>
      <rect x="86" y="47" width="18" height="20" fill="#a5bdc1"/>
      <rect x="109" y="47" width="18" height="20" fill="#a5bdc1"/>
      <rect x="158" y="43" width="65" height="68" fill="#5c4236" stroke="#c09a75"/>
      <rect x="168" y="54" width="45" height="57" fill="#322e2e"/>
      <path d="M44 162h292" stroke="#87918a"/>
      <path d="M44 16v146M190 16v146M336 16v146" stroke="#d7e1e2" stroke-opacity=".16"/>
      <path d="M44 89h292" stroke="#d7e1e2" stroke-opacity=".16"/>
      <rect data-boundary-zone x="44" y="118" width="292" height="44"
            fill="#f97373" fill-opacity=".18" stroke="#ff7373" stroke-width="2"
            stroke-dasharray="6 4"/>
      <g data-sample-object transform="translate(0 0)">
        <rect x="176" y="99" width="44" height="52" rx="3" fill="none"
              stroke="#70d7a8" stroke-width="1.5" stroke-dasharray="4 3"/>
        <circle cx="198" cy="109" r="7" fill="#d7b79a"/>
        <path d="M188 119q10-8 20 0l4 24h-28z" fill="#6486a5"/>
      </g>
      <path d="M44 16h-5m0 146h5M44 162v5m146-5v5m146-5v5"
            stroke="#c7d1da"/>
      <g fill="#c7d1da" font-size="9" font-family="sans-serif">
        <text x="5" y="20">0%</text>
        <text x="5" y="164">100%</text>
        <text x="40" y="180">0%</text>
        <text x="181" y="180">50%</text>
        <text x="326" y="180">100%</text>
        <text x="145" y="197">X coordinate (%)</text>
        <text transform="translate(11 113) rotate(-90)">Y coordinate (%)</text>
      </g>
    </svg>
    <figcaption>Sample camera view · the red shaded rectangle is the hot zone.</figcaption>
    <output class="centroid-boundary-coordinate" aria-live="polite"></output>
    <p class="centroid-boundary-help">Coordinates run from 0% to 100%, with the origin at top-left.
      X increases right and Y increases down. A person or vehicle triggers an alert when its
      bounding box overlaps the hot zone; centroid movement is not required.</p>
  `;
  const liveBoundaryPreview = document.createElement("figure");
  liveBoundaryPreview.className = "centroid-boundary-preview camera-snapshot-preview";
  liveBoundaryPreview.innerHTML = `
    <button type="button" class="timeline-refresh camera-snapshot-button">Take snapshot</button>
    <div class="camera-snapshot-frame">
      <img class="camera-snapshot-image hidden" alt="Captured image from this camera">
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        <rect data-live-boundary-zone fill="#f97373" fill-opacity=".2"
              stroke="#ff7373" stroke-width=".6" stroke-dasharray="2 1"/>
      </svg>
      <p class="camera-snapshot-status" role="status"></p>
    </div>
    <figcaption>Captured camera image · the red outline is the hot zone.</figcaption>
  `;
  const snapshotImage = liveBoundaryPreview.querySelector(".camera-snapshot-image");
  const snapshotFrame = liveBoundaryPreview.querySelector(".camera-snapshot-frame");
  const snapshotStatus = liveBoundaryPreview.querySelector(".camera-snapshot-status");
  const snapshotButton = liveBoundaryPreview.querySelector(".camera-snapshot-button");
  const cameraIdInput = controls.find(({ input }) => input.name === "id").input;
  let snapshotUrl = "";
  const takeSnapshot = async () => {
    const cameraId = cameraIdInput.value.trim();
    if (!cameraId) {
      snapshotStatus.textContent = "Enter and save a camera ID before taking a snapshot.";
      return;
    }
    snapshotButton.disabled = true;
    snapshotStatus.textContent = "Capturing snapshot…";
    try {
      const response = await fetch(
        `${appBase}/api/cameras/${encodeURIComponent(cameraId)}/snapshot`,
        { cache: "no-store" },
      );
      if (!response.ok) {
        const detail = response.status === 404
          ? "Save this camera and make sure it is running."
          : response.status === 503
            ? "The camera is connected but no image is available yet."
            : `The camera returned HTTP ${response.status}.`;
        throw new Error(detail);
      }
      const imageBlob = await response.blob();
      if (!card.isConnected) return;
      const imageUrl = URL.createObjectURL(imageBlob);
      if (snapshotUrl) URL.revokeObjectURL(snapshotUrl);
      snapshotUrl = imageUrl;
      snapshotImage.src = snapshotUrl;
    } catch (error) {
      snapshotStatus.textContent = error instanceof Error
        ? `Snapshot unavailable. ${error.message}`
        : "Snapshot unavailable due to an unexpected error.";
      snapshotButton.disabled = false;
    }
  };
  snapshotButton.addEventListener("click", takeSnapshot);
  snapshotImage.addEventListener("load", () => {
    snapshotFrame.style.aspectRatio = `${snapshotImage.naturalWidth} / ${snapshotImage.naturalHeight}`;
    snapshotImage.classList.remove("hidden");
    snapshotStatus.textContent = "";
    snapshotButton.disabled = false;
  });
  snapshotImage.addEventListener("error", () => {
    snapshotImage.classList.add("hidden");
    snapshotStatus.textContent = "The captured image could not be displayed.";
    snapshotButton.disabled = false;
  });
  remove.addEventListener("click", () => {
    if (snapshotUrl) URL.revokeObjectURL(snapshotUrl);
  });
  const updateBoundaryPreview = () => {
    const [x1Input, y1Input, x2Input, y2Input] = coordinateInputs.map(({ input }) => input);
    x1Input.max = String(Number(x2Input.value) - 1);
    x2Input.min = String(Number(x1Input.value) + 1);
    y1Input.max = String(Number(y2Input.value) - 1);
    y2Input.min = String(Number(y1Input.value) + 1);
    coordinateInputs.forEach(({ input }) => {
      input.parentElement.querySelector("output").textContent = `${input.value}%`;
    });
    const coordinates = coordinateInputs.map(({ input }) => Number(input.value));
    const hasValues = coordinateInputs.every(
      ({ input }, index) => input.value !== "" && Number.isFinite(coordinates[index])
        && coordinates[index] >= 0 && coordinates[index] <= 100,
    );
    const [x1, y1, x2, y2] = coordinates;
    const isValid = hasValues && x1 < x2 && y1 < y2;
    const zone = boundaryPreview.querySelector("[data-boundary-zone]");
    const liveZone = liveBoundaryPreview.querySelector("[data-live-boundary-zone]");
    const coordinateOutput = boundaryPreview.querySelector(".centroid-boundary-coordinate");
    if (!isValid) {
      zone.setAttribute("visibility", "hidden");
      liveZone.setAttribute("visibility", "hidden");
      coordinateOutput.textContent = "Enter valid coordinates from 0% to 100%; X1 and Y1 must be less than X2 and Y2.";
      return;
    }

    zone.setAttribute("visibility", "visible");
    zone.setAttribute("x", String(44 + 2.92 * x1));
    zone.setAttribute("y", String(16 + 1.46 * y1));
    zone.setAttribute("width", String(2.92 * (x2 - x1)));
    zone.setAttribute("height", String(1.46 * (y2 - y1)));
    liveZone.setAttribute("x", String(x1));
    liveZone.setAttribute("y", String(y1));
    liveZone.setAttribute("width", String(x2 - x1));
    liveZone.setAttribute("height", String(y2 - y1));
    coordinateOutput.textContent =
      `Selected hot zone: X ${x1}%–${x2}%, Y ${y1}%–${y2}%`;
  };
  coordinateInputs.forEach(({ input }) => {
    input.addEventListener("input", updateBoundaryPreview);
  });
  updateBoundaryPreview();
  alerts.append(
    recordingHeading,
    recordingOptions,
    alertHeading,
    options,
    coordinateFields,
    (() => {
      const previews = document.createElement("div");
      previews.className = "camera-hot-zone-previews";
      previews.append(boundaryPreview, liveBoundaryPreview);
      return previews;
    })(),
  );
  card.append(heading, fields, alerts);
  cameraList.append(card);
}

function setEmailConfiguration(configuration) {
  const elements = {
    enabled: "email_enabled",
    smtp_host: "smtp_host",
    smtp_port: "smtp_port",
    security: "smtp_security",
    username: "smtp_username",
    from_email: "smtp_from",
    to_email: "smtp_to",
    cooldown_minutes: "notification_cooldown",
  };
  for (const [key, name] of Object.entries(elements)) {
    const input = form.elements.namedItem(name);
    const value = configuration[key];
    if (input.type === "checkbox") input.checked = Boolean(value);
    else input.value = String(value ?? "");
  }
  const password = form.elements.namedItem("smtp_password");
  password.value = "";
  password.placeholder = configuration.password_set
    ? "Saved — blank keeps current password"
    : "Optional";
}

function setWhatsAppConfiguration(configuration) {
  whatsappEnabled.checked = Boolean(configuration.enabled);
  whatsappPhone.value = configuration.phone_number ?? "";
  whatsappPhone.required = whatsappEnabled.checked;
  form.elements.namedItem("whatsapp_cooldown").value = String(
    configuration.cooldown_minutes ?? 60,
  );
}

function setNotificationSchedule(configuration) {
  const allowedHours = configuration?.hours_by_weekday ?? {};
  const tableHead = document.createElement("thead");
  const headerRow = document.createElement("tr");
  const dayHeading = document.createElement("th");
  dayHeading.scope = "col";
  dayHeading.textContent = "Weekday";
  headerRow.append(dayHeading);
  for (let hour = 0; hour < 24; hour += 1) {
    const heading = document.createElement("th");
    heading.scope = "col";
    heading.textContent = String(hour).padStart(2, "0");
    heading.title = `${String(hour).padStart(2, "0")}:00–${String(hour).padStart(2, "0")}:59`;
    headerRow.append(heading);
  }
  tableHead.append(headerRow);

  const tableBody = document.createElement("tbody");
  weekdays.forEach((weekday, day) => {
    const row = document.createElement("tr");
    const rowHeading = document.createElement("th");
    rowHeading.scope = "row";
    rowHeading.textContent = weekday;
    row.append(rowHeading);
    const hours = allowedHours[String(day)] ?? [];
    for (let hour = 0; hour < 24; hour += 1) {
      const cell = document.createElement("td");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.dataset.scheduleDay = String(day);
      input.dataset.scheduleHour = String(hour);
      input.checked = hours.includes(hour);
      input.setAttribute(
        "aria-label",
        `${weekday}, ${String(hour).padStart(2, "0")}:00 to ${String(hour).padStart(2, "0")}:59`,
      );
      cell.append(input);
      row.append(cell);
    }
    tableBody.append(row);
  });

  notificationSchedule.replaceChildren(tableHead, tableBody);
}

function readNotificationSchedule() {
  const hoursByWeekday = Object.fromEntries(
    weekdays.map((_, day) => [String(day), []]),
  );
  notificationSchedule.querySelectorAll("input[data-schedule-day]:checked").forEach(input => {
    hoursByWeekday[input.dataset.scheduleDay].push(Number(input.dataset.scheduleHour));
  });
  return { timezone: "local", hours_by_weekday: hoursByWeekday };
}

function setSettings(settings) {
  for (const [name, value] of Object.entries(settings)) {
    const input = form.elements.namedItem(name);
    if (input.type === "checkbox") input.checked = value;
    else input.value = String(value);
  }
}

function readSettings() {
  const numberSetting = name => Number(form.elements.namedItem(name).value);
  return {
    model_path: form.elements.namedItem("model_path").value,
    yolo_confidence: numberSetting("yolo_confidence"),
    capture_fps: numberSetting("capture_fps"),
    inference_interval: numberSetting("inference_interval"),
    motion_threshold: numberSetting("motion_threshold"),
    event_max_seconds: numberSetting("event_max_seconds"),
    event_absence_seconds: numberSetting("event_absence_seconds"),
    audio_enabled: form.elements.namedItem("audio_enabled").checked,
    ffmpeg_path: form.elements.namedItem("ffmpeg_path").value,
  };
}

function readCameras() {
  return [...cameraList.querySelectorAll(".camera-config-card")].map(card => {
    const value = name => card.querySelector(`[name="${name}"]`).value;
    return {
      id: value("id"),
      name: value("name"),
      host: value("host"),
      port: Number(value("port")),
      username: value("username"),
      password: value("password"),
      path: value("path"),
    };
  });
}

function readCameraNotificationPreferences() {
  return [...cameraList.querySelectorAll(".camera-config-card")].map(card => {
    const value = name => card.querySelector(`[name="${name}"]`);
    return {
      camera_id: value("id").value,
      notify_person: value("notify_person").checked,
      notify_vehicle: value("notify_vehicle").checked,
      record_animal: value("record_animal").checked,
      notify_towards_camera: value("notify_towards_camera").checked,
      notify_lower_right: value("notify_lower_right").checked,
      hot_zone_x1: Number(value("hot_zone_x1").value),
      hot_zone_y1: Number(value("hot_zone_y1").value),
      hot_zone_x2: Number(value("hot_zone_x2").value),
      hot_zone_y2: Number(value("hot_zone_y2").value),
    };
  });
}

function readEmailConfiguration() {
  const value = name => form.elements.namedItem(name);
  return {
    enabled: value("email_enabled").checked,
    smtp_host: value("smtp_host").value,
    smtp_port: Number(value("smtp_port").value),
    security: value("smtp_security").value,
    username: value("smtp_username").value,
    password: value("smtp_password").value,
    from_email: value("smtp_from").value,
    to_email: value("smtp_to").value,
    cooldown_minutes: Number(value("notification_cooldown").value),
  };
}

function readWhatsAppConfiguration() {
  return {
    enabled: whatsappEnabled.checked,
    phone_number: whatsappPhone.value.trim(),
    cooldown_minutes: Number(form.elements.namedItem("whatsapp_cooldown").value),
  };
}

async function responseJson(response) {
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(result.description || "The configuration request failed.");
  }
  return result;
}

async function refreshWhatsAppBridgeStatus() {
  try {
    const status = await responseJson(await fetch(
      `${appBase}/api/notifications/whatsapp/status`,
    ));
    if (status.ready) {
      whatsappStatus.textContent = "WhatsApp Web is connected and ready.";
      whatsappQr.classList.add("hidden");
      whatsappQr.removeAttribute("src");
    } else if (status.state === "qr" && typeof status.qr_data_url === "string") {
      whatsappStatus.textContent = "Scan this QR code from WhatsApp → Linked devices.";
      whatsappQr.src = status.qr_data_url;
      whatsappQr.classList.remove("hidden");
    } else {
      whatsappStatus.textContent = `WhatsApp bridge status: ${status.state}.`;
      whatsappQr.classList.add("hidden");
      whatsappQr.removeAttribute("src");
    }
  } catch (error) {
    whatsappStatus.textContent = error.message;
    whatsappQr.classList.add("hidden");
    whatsappQr.removeAttribute("src");
  }
}

async function sendWhatsAppTestMessage() {
  const phoneNumber = whatsappPhone.value.trim();
  if (!/^\+[1-9]\d{7,14}$/.test(phoneNumber)) {
    whatsappTestStatus.textContent = "Enter a valid international phone number first.";
    whatsappTestStatus.classList.add("configuration-error");
    return;
  }

  whatsappTestButton.disabled = true;
  whatsappTestStatus.textContent = "Sending test message…";
  whatsappTestStatus.classList.remove("configuration-error");
  try {
    const result = await responseJson(await fetch(
      `${appBase}/api/notifications/whatsapp/test`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken,
        },
        body: JSON.stringify({ phone_number: phoneNumber }),
      },
    ));
    whatsappTestStatus.textContent = result.description;
  } catch (error) {
    whatsappTestStatus.textContent = error.message;
    whatsappTestStatus.classList.add("configuration-error");
  } finally {
    whatsappTestButton.disabled = false;
  }
}

async function saveConfiguration(restart) {
  message.classList.add("hidden");
  const saveButton = form.querySelector('[type="submit"]');
  const restartButton = document.querySelector("#save-restart");
  saveButton.disabled = true;
  restartButton.disabled = true;
  try {
    await responseJson(await fetch(`${appBase}/api/configuration`, {
      method: "PUT",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken,
      },
      body: JSON.stringify({
        settings: readSettings(),
        cameras: readCameras(),
        email_notifications: readEmailConfiguration(),
        whatsapp_notifications: readWhatsAppConfiguration(),
        notification_schedule: readNotificationSchedule(),
        camera_notification_preferences: readCameraNotificationPreferences(),
      }),
    }));
    if (restart) {
      message.textContent = "Configuration saved. Requesting the systemd service restart…";
      message.classList.remove("hidden");
      await responseJson(await fetch(`${appBase}/api/system/restart`, {
        method: "POST",
        headers: { "X-CSRF-Token": csrfToken },
      }));
      message.textContent = "Restart requested. The application may be briefly unavailable while it starts with the new settings.";
    } else {
      message.textContent = "Configuration saved. Restart the application to apply these changes.";
    }
    message.classList.remove("hidden");
    message.classList.remove("configuration-error");
  } catch (error) {
    message.textContent = error.message;
    message.classList.remove("hidden");
    message.classList.add("configuration-error");
  } finally {
    saveButton.disabled = false;
    restartButton.disabled = false;
  }
}

async function loadConfiguration() {
  try {
    const response = await fetch(`${appBase}/api/configuration`);
    const configuration = await responseJson(response);
    setSettings(configuration.settings);
    setEmailConfiguration(configuration.email_notifications);
    setWhatsAppConfiguration(configuration.whatsapp_notifications);
    setNotificationSchedule(configuration.notification_schedule);
    cameraList.replaceChildren();
    const preferences = new Map(
      configuration.camera_notification_preferences.map(item => [item.camera_id, item]),
    );
    configuration.cameras.forEach(camera => addCamera(camera, preferences.get(camera.id)));
    refreshWhatsAppBridgeStatus();
  } catch (error) {
    message.textContent = error.message;
    message.classList.remove("hidden");
    message.classList.add("configuration-error");
  }
}

whatsappEnabled.addEventListener("change", () => {
  whatsappPhone.required = whatsappEnabled.checked;
});

document.querySelector("#notification-schedule-all").addEventListener("click", () => {
  notificationSchedule.querySelectorAll("input").forEach(input => {
    input.checked = true;
  });
});
function allowScheduleHours(hours) {
  const allowedHours = new Set(hours.map(String));
  notificationSchedule.querySelectorAll("input[data-schedule-hour]").forEach(input => {
    if (allowedHours.has(input.dataset.scheduleHour)) input.checked = true;
  });
}
document.querySelector("#notification-schedule-night").addEventListener("click", () => {
  allowScheduleHours([21, 22, 23, 0, 1, 2, 3, 4, 5]);
});
document.querySelector("#notification-schedule-morning").addEventListener("click", () => {
  allowScheduleHours([7, 8, 9, 10, 11]);
});
document.querySelector("#notification-schedule-none").addEventListener("click", () => {
  notificationSchedule.querySelectorAll("input").forEach(input => {
    input.checked = false;
  });
});
whatsappTestButton.addEventListener("click", sendWhatsAppTestMessage);

form.addEventListener("submit", event => {
  event.preventDefault();
  saveConfiguration(false);
});
document.querySelector("#save-restart").addEventListener("click", () => {
  if (form.reportValidity()) saveConfiguration(true);
});
document.querySelector("#add-camera").addEventListener("click", () => addCamera());

loadConfiguration();
window.setInterval(refreshWhatsAppBridgeStatus, 5000);
