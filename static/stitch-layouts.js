// Stitched layout editor: arrange, resize and crop camera tiles on a canvas.
(() => {
  const appBase = document.body.dataset.appBase;
  const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
  const panel = document.querySelector("#stitch-layouts");
  const $ = selector => panel.querySelector(selector);
  const layoutSelect = $("#stitch-layout-select");
  const editor = $("#stitch-editor");
  const emptyState = $("#stitch-empty");
  const nameInput = $("#stitch-name");
  const sizePreset = $("#stitch-size-preset");
  const widthInput = $("#stitch-width");
  const heightInput = $("#stitch-height");
  const labelsInput = $("#stitch-labels");
  const addCameraSelect = $("#stitch-add-camera");
  const stage = $("#stitch-stage");
  const preview = $("#stitch-preview");
  const previewStatus = $("#stitch-preview-status");
  const tilePanel = $("#stitch-tile-panel");
  const tileCamera = $("#stitch-tile-camera");
  const tileFit = $("#stitch-tile-fit");
  const tileFields = [...panel.querySelectorAll("[data-tile-field]")];
  const cropFields = [...panel.querySelectorAll("[data-crop-index]")];
  const saveStatus = $("#stitch-save-status");
  const SNAP = 0.01;
  const MIN_SIZE = 0.02;
  const PREVIEW_REFRESH_MS = 4000;

  let cameras = [];
  let layouts = [];
  let current = null;
  let selectedIndex = -1;
  let dirty = false;
  let previewUrl = "";
  let previewTimer = 0;
  let previewBusy = false;
  let previewQueued = false;

  // Keep these controls out of the main configuration form, so its Save/validation ignore them.
  const ownForm = document.createElement("form");
  ownForm.id = "stitch-layout-form";
  ownForm.addEventListener("submit", event => event.preventDefault());
  document.body.append(ownForm);
  panel.querySelectorAll("input, select, button").forEach(control => control.setAttribute("form", ownForm.id));

  const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
  const round = value => Math.round(value * 10000) / 10000;
  const cameraName = id => cameras.find(camera => camera.id === id)?.name ?? id;
  const setStatus = (text, error = false) => {
    saveStatus.textContent = text;
    saveStatus.classList.toggle("configuration-error", error);
  };
  const markDirty = () => {
    dirty = true;
    setStatus("Unsaved changes");
  };

  function newId() {
    return `layout-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
  }

  function gridTiles(cameraIds) {
    const columns = Math.ceil(Math.sqrt(cameraIds.length)) || 1;
    const rows = Math.ceil(cameraIds.length / columns) || 1;
    return cameraIds.map((cameraId, index) => ({
      camera_id: cameraId,
      x: round((index % columns) / columns),
      y: round(Math.floor(index / columns) / rows),
      width: round(1 / columns),
      height: round(1 / rows),
      crop: [0, 0, 1, 1],
      fit: "cover",
    }));
  }

  function renderLayoutSelect() {
    layoutSelect.replaceChildren(...layouts.map(layout => new Option(layout.name, layout.id)));
    if (current) layoutSelect.value = current.id;
    const empty = layouts.length === 0;
    emptyState.classList.toggle("hidden", !empty);
    editor.classList.toggle("hidden", empty);
    layoutSelect.disabled = empty;
    $("#stitch-layout-duplicate").disabled = empty;
    $("#stitch-layout-delete").disabled = empty;
  }

  function renderCameraOptions() {
    const options = () => cameras.map(camera => new Option(camera.name, camera.id));
    addCameraSelect.replaceChildren(...options());
    tileCamera.replaceChildren(...options());
    $("#stitch-add-tile").disabled = cameras.length === 0;
  }

  function selectLayout(id) {
    current = layouts.find(layout => layout.id === id) ?? layouts[0] ?? null;
    selectedIndex = -1;
    renderLayoutSelect();
    if (!current) return;
    nameInput.value = current.name;
    widthInput.value = current.width;
    heightInput.value = current.height;
    labelsInput.checked = current.show_labels;
    const preset = `${current.width}x${current.height}`;
    sizePreset.value = [...sizePreset.options].some(option => option.value === preset) ? preset : "custom";
    renderStage();
    schedulePreview(0);
  }

  function renderStage() {
    if (!current) return;
    stage.style.aspectRatio = `${current.width} / ${current.height}`;
    stage.style.setProperty("--stage-ratio", String(current.width / current.height));
    stage.querySelectorAll(".stitch-tile").forEach(element => element.remove());
    current.tiles.forEach((tile, index) => {
      const element = document.createElement("div");
      element.className = `stitch-tile${index === selectedIndex ? " selected" : ""}`;
      element.style.left = `${tile.x * 100}%`;
      element.style.top = `${tile.y * 100}%`;
      element.style.width = `${tile.width * 100}%`;
      element.style.height = `${tile.height * 100}%`;
      element.style.zIndex = String(index + 1);
      element.tabIndex = 0;
      element.setAttribute("role", "button");
      element.setAttribute("aria-label", `${cameraName(tile.camera_id)} tile, position ${index + 1}. Use arrow keys to move, shift and arrow keys to resize.`);
      const label = document.createElement("span");
      label.className = "stitch-tile-label";
      label.textContent = `${index + 1} · ${cameraName(tile.camera_id)}`;
      const handle = document.createElement("span");
      handle.className = "stitch-tile-handle";
      handle.setAttribute("aria-hidden", "true");
      element.append(label, handle);
      element.addEventListener("pointerdown", event => startDrag(event, index, event.target === handle ? "resize" : "move"));
      element.addEventListener("keydown", event => nudge(event, index));
      element.addEventListener("focus", () => { if (selectedIndex !== index) selectTile(index, false); });
      stage.append(element);
    });
    renderTilePanel();
  }

  function selectTile(index, rerender = true) {
    selectedIndex = index;
    if (rerender) renderStage();
    else {
      stage.querySelectorAll(".stitch-tile").forEach((element, position) => {
        element.classList.toggle("selected", position === index);
      });
      renderTilePanel();
    }
  }

  function renderTilePanel() {
    const tile = current?.tiles[selectedIndex];
    tilePanel.classList.toggle("hidden", !tile);
    if (!tile) return;
    $("#stitch-tile-title").textContent = `Tile ${selectedIndex + 1} · ${cameraName(tile.camera_id)}`;
    tileCamera.value = tile.camera_id;
    tileFit.value = tile.fit;
    tileFields.forEach(input => { input.value = (tile[input.dataset.tileField] * 100).toFixed(1); });
    cropFields.forEach(input => {
      input.value = String(tile.crop[Number(input.dataset.cropIndex)] * 100);
      input.nextElementSibling.textContent = `${Number(input.value).toFixed(1)}%`;
    });
  }

  // Snap a moving edge to the canvas edges and to other tiles' edges.
  function snapValue(value, targets) {
    let best = value;
    let distance = SNAP;
    targets.forEach(target => {
      const gap = Math.abs(value - target);
      if (gap < distance) { distance = gap; best = target; }
    });
    return best;
  }

  function snapTargets(index, axis) {
    const targets = [0, 1];
    current.tiles.forEach((tile, position) => {
      if (position === index) return;
      const start = axis === "x" ? tile.x : tile.y;
      const size = axis === "x" ? tile.width : tile.height;
      targets.push(start, start + size);
    });
    return targets;
  }

  function startDrag(event, index, mode) {
    if (event.button !== 0) return;
    event.preventDefault();
    selectTile(index, false);
    const rect = stage.getBoundingClientRect();
    const tile = current.tiles[index];
    const origin = { ...tile };
    const startX = event.clientX;
    const startY = event.clientY;
    const element = event.currentTarget;
    element.setPointerCapture(event.pointerId);
    const targetsX = snapTargets(index, "x");
    const targetsY = snapTargets(index, "y");
    const onMove = moveEvent => {
      const dx = (moveEvent.clientX - startX) / rect.width;
      const dy = (moveEvent.clientY - startY) / rect.height;
      if (mode === "move") {
        let x = clamp(origin.x + dx, 0, 1 - origin.width);
        let y = clamp(origin.y + dy, 0, 1 - origin.height);
        const snappedLeft = snapValue(x, targetsX);
        const snappedRight = snapValue(x + origin.width, targetsX) - origin.width;
        x = snappedLeft !== x ? snappedLeft : snappedRight;
        const snappedTop = snapValue(y, targetsY);
        const snappedBottom = snapValue(y + origin.height, targetsY) - origin.height;
        y = snappedTop !== y ? snappedTop : snappedBottom;
        tile.x = round(clamp(x, 0, 1 - origin.width));
        tile.y = round(clamp(y, 0, 1 - origin.height));
      } else {
        const right = snapValue(clamp(origin.x + origin.width + dx, origin.x + MIN_SIZE, 1), targetsX);
        const bottom = snapValue(clamp(origin.y + origin.height + dy, origin.y + MIN_SIZE, 1), targetsY);
        tile.width = round(Math.max(MIN_SIZE, right - origin.x));
        tile.height = round(Math.max(MIN_SIZE, bottom - origin.y));
      }
      element.style.left = `${tile.x * 100}%`;
      element.style.top = `${tile.y * 100}%`;
      element.style.width = `${tile.width * 100}%`;
      element.style.height = `${tile.height * 100}%`;
      renderTilePanel();
    };
    const onUp = () => {
      element.removeEventListener("pointermove", onMove);
      element.removeEventListener("pointerup", onUp);
      element.removeEventListener("pointercancel", onUp);
      if (tile.x !== origin.x || tile.y !== origin.y || tile.width !== origin.width || tile.height !== origin.height) {
        markDirty();
        schedulePreview();
      }
    };
    element.addEventListener("pointermove", onMove);
    element.addEventListener("pointerup", onUp);
    element.addEventListener("pointercancel", onUp);
  }

  function nudge(event, index) {
    const steps = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
    if (event.key === "Delete" || event.key === "Backspace") {
      event.preventDefault();
      removeSelectedTile();
      return;
    }
    if (!steps[event.key]) return;
    event.preventDefault();
    const [sx, sy] = steps[event.key];
    const amount = event.altKey ? 0.001 : 0.005;
    const tile = current.tiles[index];
    if (event.shiftKey) {
      tile.width = round(clamp(tile.width + sx * amount, MIN_SIZE, 1 - tile.x));
      tile.height = round(clamp(tile.height + sy * amount, MIN_SIZE, 1 - tile.y));
    } else {
      tile.x = round(clamp(tile.x + sx * amount, 0, 1 - tile.width));
      tile.y = round(clamp(tile.y + sy * amount, 0, 1 - tile.height));
    }
    renderStage();
    stage.querySelectorAll(".stitch-tile")[index]?.focus();
    markDirty();
    schedulePreview();
  }

  function removeSelectedTile() {
    if (!current?.tiles[selectedIndex]) return;
    current.tiles.splice(selectedIndex, 1);
    selectedIndex = -1;
    renderStage();
    markDirty();
    schedulePreview();
  }

  function layoutPayload(layout) {
    return {
      id: layout.id,
      name: layout.name,
      width: layout.width,
      height: layout.height,
      show_labels: layout.show_labels,
      tiles: layout.tiles,
    };
  }

  function schedulePreview(delay = 350) {
    window.clearTimeout(previewTimer);
    previewTimer = window.setTimeout(renderPreview, delay);
  }

  async function renderPreview() {
    window.clearTimeout(previewTimer);
    if (!current) return;
    if (previewBusy) { previewQueued = true; return; }
    if (!current.tiles.length) {
      preview.classList.add("hidden");
      previewStatus.textContent = "Add a camera tile to see a preview.";
      return;
    }
    previewBusy = true;
    try {
      const response = await fetch(`${appBase}/api/stitch-layouts/preview`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken },
        body: JSON.stringify(layoutPayload(current)),
        cache: "no-store",
      });
      if (!response.ok) {
        const result = await response.json().catch(() => ({}));
        throw new Error(result.description || `Preview failed (HTTP ${response.status}).`);
      }
      const url = URL.createObjectURL(await response.blob());
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      previewUrl = url;
      preview.src = url;
      preview.classList.remove("hidden");
      previewStatus.textContent = "";
    } catch (error) {
      previewStatus.textContent = error.message;
    } finally {
      previewBusy = false;
      if (previewQueued) {
        previewQueued = false;
        schedulePreview(0);
      } else if (!document.hidden && panel.isConnected && !panel.classList.contains("collapsed")) {
        previewTimer = window.setTimeout(renderPreview, PREVIEW_REFRESH_MS);
      }
    }
  }

  function updateCanvasSize(width, height) {
    current.width = clamp(Math.round(width / 2) * 2, 160, 3840);
    current.height = clamp(Math.round(height / 2) * 2, 160, 3840);
    widthInput.value = current.width;
    heightInput.value = current.height;
    renderStage();
    markDirty();
    schedulePreview();
  }

  function createLayout(base) {
    const layout = base
      ? { ...structuredClone(base), id: newId(), name: `${base.name} copy`.slice(0, 60) }
      : {
        id: newId(),
        name: `Layout ${layouts.length + 1}`,
        width: 1920,
        height: 1080,
        show_labels: true,
        tiles: gridTiles(cameras.slice(0, 4).map(camera => camera.id)),
      };
    layouts.push(layout);
    selectLayout(layout.id);
    markDirty();
  }

  // ----- Event wiring -----
  layoutSelect.addEventListener("change", () => selectLayout(layoutSelect.value));
  $("#stitch-layout-new").addEventListener("click", () => createLayout());
  $("#stitch-layout-duplicate").addEventListener("click", () => current && createLayout(current));
  $("#stitch-layout-delete").addEventListener("click", () => {
    if (!current || !window.confirm(`Delete the stitched layout "${current.name}"? This takes effect when you save layouts.`)) return;
    layouts = layouts.filter(layout => layout !== current);
    current = null;
    selectLayout(layouts[0]?.id);
    markDirty();
  });
  nameInput.addEventListener("input", () => {
    current.name = nameInput.value;
    const option = [...layoutSelect.options].find(item => item.value === current.id);
    if (option) option.textContent = nameInput.value || "Untitled layout";
    markDirty();
  });
  sizePreset.addEventListener("change", () => {
    if (sizePreset.value === "custom") { widthInput.focus(); return; }
    const [width, height] = sizePreset.value.split("x").map(Number);
    updateCanvasSize(width, height);
  });
  [widthInput, heightInput].forEach(input => input.addEventListener("change", () => {
    sizePreset.value = "custom";
    updateCanvasSize(Number(widthInput.value) || current.width, Number(heightInput.value) || current.height);
  }));
  labelsInput.addEventListener("change", () => {
    current.show_labels = labelsInput.checked;
    markDirty();
    schedulePreview(0);
  });
  $("#stitch-add-tile").addEventListener("click", () => {
    if (!current || !addCameraSelect.value) return;
    if (current.tiles.length >= 16) { setStatus("A layout can hold up to 16 tiles.", true); return; }
    current.tiles.push({
      camera_id: addCameraSelect.value, x: 0.25, y: 0.25, width: 0.5, height: 0.5, crop: [0, 0, 1, 1], fit: "cover",
    });
    selectTile(current.tiles.length - 1);
    markDirty();
    schedulePreview(0);
  });
  $("#stitch-arrange").addEventListener("click", () => {
    if (!current?.tiles.length) return;
    const arranged = gridTiles(current.tiles.map(tile => tile.camera_id));
    current.tiles = current.tiles.map((tile, index) => ({ ...tile, ...arranged[index], crop: tile.crop, fit: tile.fit }));
    renderStage();
    markDirty();
    schedulePreview(0);
  });
  tileCamera.addEventListener("change", () => {
    current.tiles[selectedIndex].camera_id = tileCamera.value;
    renderStage();
    markDirty();
    schedulePreview(0);
  });
  tileFit.addEventListener("change", () => {
    current.tiles[selectedIndex].fit = tileFit.value;
    markDirty();
    schedulePreview(0);
  });
  tileFields.forEach(input => input.addEventListener("change", () => {
    const tile = current.tiles[selectedIndex];
    const key = input.dataset.tileField;
    let value = clamp(Number(input.value) / 100 || 0, 0, 1);
    if (key === "width") value = clamp(value, MIN_SIZE, 1 - tile.x);
    if (key === "height") value = clamp(value, MIN_SIZE, 1 - tile.y);
    if (key === "x") value = clamp(value, 0, 1 - tile.width);
    if (key === "y") value = clamp(value, 0, 1 - tile.height);
    tile[key] = round(value);
    renderStage();
    markDirty();
    schedulePreview(0);
  }));
  cropFields.forEach(input => input.addEventListener("input", () => {
    const tile = current.tiles[selectedIndex];
    const index = Number(input.dataset.cropIndex);
    const crop = [...tile.crop];
    crop[index] = Number(input.value) / 100;
    // Keep at least 2% between opposite crop edges.
    if (index === 0) crop[0] = Math.min(crop[0], crop[2] - MIN_SIZE);
    if (index === 1) crop[1] = Math.min(crop[1], crop[3] - MIN_SIZE);
    if (index === 2) crop[2] = Math.max(crop[2], crop[0] + MIN_SIZE);
    if (index === 3) crop[3] = Math.max(crop[3], crop[1] + MIN_SIZE);
    tile.crop = crop.map(round);
    renderTilePanel();
    markDirty();
    schedulePreview();
  }));
  $("#stitch-tile-front").addEventListener("click", () => {
    const [tile] = current.tiles.splice(selectedIndex, 1);
    current.tiles.push(tile);
    selectTile(current.tiles.length - 1);
    markDirty();
    schedulePreview(0);
  });
  $("#stitch-tile-back").addEventListener("click", () => {
    const [tile] = current.tiles.splice(selectedIndex, 1);
    current.tiles.unshift(tile);
    selectTile(0);
    markDirty();
    schedulePreview(0);
  });
  $("#stitch-tile-fill").addEventListener("click", () => {
    Object.assign(current.tiles[selectedIndex], { x: 0, y: 0, width: 1, height: 1 });
    renderStage();
    markDirty();
    schedulePreview(0);
  });
  $("#stitch-tile-remove").addEventListener("click", removeSelectedTile);
  stage.addEventListener("pointerdown", event => {
    if (event.target === stage || event.target === preview) selectTile(-1);
  });

  $("#stitch-save").addEventListener("click", async () => {
    const invalid = layouts.find(layout => !layout.name.trim() || !layout.tiles.length);
    if (invalid) {
      selectLayout(invalid.id);
      setStatus(`"${invalid.name || "Untitled layout"}" needs a name and at least one camera tile.`, true);
      return;
    }
    setStatus("Saving layouts…");
    try {
      const response = await fetch(`${appBase}/api/stitch-layouts`, {
        method: "PUT",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken },
        body: JSON.stringify({ layouts: layouts.map(layoutPayload) }),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.description || "Unable to save stitched layouts.");
      const selectedId = current?.id;
      layouts = result.layouts;
      dirty = false;
      selectLayout(selectedId);
      setStatus("Layouts saved. They are available now on the Overview page.");
    } catch (error) {
      setStatus(error.message, true);
    }
  });

  window.addEventListener("beforeunload", event => {
    if (dirty) event.preventDefault();
  });
  // Pause the auto-refreshing preview while the section is collapsed; refresh when reopened.
  panel.addEventListener("sectiontoggle", event => {
    if (event.detail.expanded && current) schedulePreview(0);
    else window.clearTimeout(previewTimer);
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && current) schedulePreview(0);
  });

  async function load() {
    try {
      const [cameraResponse, layoutResponse] = await Promise.all([
        fetch(`${appBase}/api/cameras`),
        fetch(`${appBase}/api/stitch-layouts`),
      ]);
      if (!cameraResponse.ok || !layoutResponse.ok) throw new Error("Unable to load stitched layouts.");
      cameras = await cameraResponse.json();
      layouts = (await layoutResponse.json()).layouts;
      renderCameraOptions();
      selectLayout(layouts[0]?.id);
      if (!cameras.length) previewStatus.textContent = "No running cameras. Save cameras and restart the application first.";
    } catch (error) {
      setStatus(error.message, true);
    }
  }

  load();
})();
