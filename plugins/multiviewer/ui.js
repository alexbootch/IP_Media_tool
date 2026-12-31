import { appendField, selectField } from "/assets/node-fields.js";

/** Create an integer setting with the bounds declared in the node schema. */
function numberInput(min, max, step = 1) {
  const input = document.createElement("input");
  Object.assign(input, { type: "number", min: String(min), max: String(max), step: String(step), required: true });
  return input;
}

/** Show only the canvas and stream settings for this node. */
export function mount(container, { readOnly, manifest }) {
  const group = manifest.input_port_groups[0];
  const form = document.createElement("div");
  form.className = "node-multiviewer__fields";
  const inputs = appendField(form, "Кількість входів", numberInput(1, group.count), { readOnly });
  const size = appendField(form, "Розмір кадру", selectField([["720p", "720p"], ["1080p", "1080p"]], "1080p"), { readOnly });
  const fps = appendField(form, "Кадрів за секунду", selectField([["25", "25"], ["30", "30"], ["50", "50"], ["60", "60"]], "50"), { readOnly });
  const bitrate = appendField(form, "Бітрейт, кбіт/с", numberInput(250, 50000), { readOnly });
  const gpu = appendField(form, "Відеокарта NVIDIA", selectField([["", "Автоматично"]], ""), { readOnly });
  let adapters = [];
  let tileNames;

  /** Preserve the selected UUID across device discovery and configuration reloads. */
  function updateGpu(selected = gpu.value) {
    const choices = adapters.map((adapter) =>
      new Option(`${adapter.display_name} · ${adapter.pci_bus_id}`, adapter.adapter_id));
    if (selected && !adapters.some((adapter) => adapter.adapter_id === selected)) {
      choices.push(new Option("Збережена відеокарта недоступна", selected));
    }
    gpu.replaceChildren(new Option("Автоматично", ""), ...choices);
    gpu.value = selected;
  }
  container.append(form);
  return {
    /** Return the canvas settings after checking the numeric fields. */
    readSettings() {
      if (!readOnly && (!inputs.validity.valid || !bitrate.validity.valid)) {
        throw new Error(`Вкажіть від 1 до ${group.count} входів і бітрейт від 250 до 50 000 кбіт/с.`);
      }
      return { input_count: inputs.valueAsNumber, video_size: size.value, fps: Number(fps.value), bitrate_kbps: bitrate.valueAsNumber,
        ...(gpu.value ? { gpu_id: gpu.value } : {}),
        ...(tileNames === undefined ? {} : { tile_names: tileNames }) };
    },
    /** Restore saved values or initialize a new multiviewer. */
    updateConfig(config) {
      const settings = config?.settings ?? {};
      tileNames = settings.tile_names;
      inputs.value = settings.input_count ?? group.default_count;
      size.value = settings.video_size ?? "1080p";
      fps.value = settings.fps ?? 50;
      bitrate.value = settings.bitrate_kbps ?? 4000;
      updateGpu(settings.gpu_id ?? "");
    },
    /** Show adapters that support the CUDA canvas and its fixed NVENC settings. */
    updateCapabilities(result) {
      adapters = result?.stale ? [] : (result?.adapters ?? []).filter((adapter) =>
        adapter.codecs?.some((codec) => codec.codec === "h264" &&
          codec.format_modes?.some((mode) => mode.features === "memory:CUDAMemory" && mode.formats.includes("NV12")) &&
          codec.encoder_modes?.some((mode) => mode.profile === "constrained-baseline" &&
            mode.formats.some(({ format }) => format === "NV12")) &&
          codec.encoder_options?.preset?.includes("p1") &&
          codec.encoder_options?.tune?.includes("ultra-low-latency") &&
          codec.encoder_options?.rate_control?.includes("cbr")));
      updateGpu();
    },
    /** Remove the form owned by this module. */
    unmount() { form.remove(); },
  };
}

/** Provide the browser link and active tile count on the graph card. */
export function mountCard(container, { config, request, canEdit, saveSettings }) {
  const row = document.createElement("div");
  row.className = "node-multiviewer__playback";
  const link = document.createElement("a");
  link.href = `/watch/${encodeURIComponent(config.id)}`;
  link.target = "_blank";
  link.rel = "noopener";
  link.textContent = "Відкрити WebRTC";
  const address = document.createElement("input");
  address.type = "url";
  address.readOnly = true;
  address.value = link.href;
  address.setAttribute("aria-label", "Посилання на мультив’ювер");
  /** Select the link for copying with mouse or keyboard. */
  function selectAddress() { address.select(); }
  address.addEventListener("focus", selectAddress);
  const active = document.createElement("span");
  active.hidden = true;
  const audio = selectField([], "1");
  const audioField = document.createElement("label");
  audioField.className = "node-multiviewer__audio";
  audioField.append("Звук виходів", audio);
  audioField.hidden = true;
  const error = document.createElement("small");
  error.setAttribute("role", "alert");
  error.hidden = true;
  const nameError = document.createElement("small");
  nameError.setAttribute("role", "alert");
  nameError.hidden = true;
  const tileCount = config.settings.input_count ?? 4;
  const nameFields = new Map();
  const nameDrafts = new Map();
  let savingName = false;
  let instance = null;
  let revision = -1;
  let selected = 1;
  let labels = [];
  let pending = false;

  /** Save one alias by port ID. An empty field removes the override. */
  async function saveTileName(port, input) {
    const name = input.value.trim();
    const names = { ...config.settings.tile_names };
    if (savingName) return;
    if (name === (names[port] ?? "")) {
      input.value = name;
      nameDrafts.delete(port);
      return;
    }
    if (name) names[port] = name;
    else delete names[port];
    savingName = true;
    nameError.hidden = true;
    for (const field of nameFields.values()) field.readOnly = true;
    try {
      await saveSettings({ tile_names: names });
      nameDrafts.delete(port);
    } catch (failure) {
      // A failed save can rebuild the port rows. Keep the typed name available for retry.
      nameError.textContent = failure.message;
      nameError.hidden = false;
    } finally {
      savingName = false;
      for (const field of nameFields.values()) field.readOnly = !canEdit;
    }
  }

  /** Switch the shared audio at the worker's next PCM block boundary. */
  async function changeAudio() {
    const target = instance;
    pending = audio.disabled = true;
    error.hidden = true;
    try {
      const applied = await request(`/api/nodes/${encodeURIComponent(config.id)}/webrtc/audio-pair`, {
        method: "POST", body: { pair: Number(audio.value) },
      });
      if (target === instance && applied.instance_id === target && applied.revision >= revision) {
        selected = applied.pair;
        revision = applied.revision;
      }
    } catch (failure) {
      if (target === instance) {
        error.textContent = failure.message;
        error.hidden = false;
      }
    } finally {
      pending = false;
      audio.value = String(selected);
      audio.disabled = !canEdit || !instance || tileCount < 2;
    }
  }

  audio.addEventListener("change", changeAudio);
  row.append(link, address, active, audioField, error, nameError);
  container.append(row);
  return {
    /** Add the matching tile name input beside its graph port. */
    mountInput(portRow, { port, sourceName }) {
      if (!Number.isInteger(port.index) || port.index > tileCount) return;
      const input = document.createElement("input");
      input.type = "text";
      input.className = "node-multiviewer__tile-name";
      input.maxLength = 100;
      input.value = nameDrafts.get(port.id) ?? config.settings.tile_names?.[port.id] ?? "";
      input.placeholder = sourceName || "Назва плитки";
      input.title = "Порожнє поле використовує назву підключеної ноди";
      input.setAttribute("aria-label", `Назва плитки · ${port.name}`);
      input.readOnly = !canEdit || savingName;
      /** Keep the draft across graph redraws until the operator saves it. */
      input.addEventListener("input", () => nameDrafts.set(port.id, input.value));
      /** Save a name when leaving its field. */
      input.addEventListener("change", () => { void saveTileName(port.id, input); });
      /** Commit the inline name with Enter without activating graph shortcuts. */
      input.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" || event.isComposing || input.readOnly) return;
        event.preventDefault();
        event.stopPropagation();
        void saveTileName(port.id, input);
      });
      nameFields.set(port.id, input);
      portRow.classList.add("node-multiviewer__input-row");
      portRow.append(input);
    },
    /** Reconcile tile labels and the selected audio route with the active worker. */
    updateStatus(worker) {
      const metrics = worker?.metrics ?? {};
      const count = metrics.live_tiles;
      active.hidden = !Number.isInteger(count);
      if (!active.hidden) active.textContent = `Джерела ${count}/${tileCount}`;
      if (instance !== (worker?.instance_id ?? null)) {
        instance = worker?.instance_id ?? null;
        revision = -1;
        error.hidden = true;
      }
      audioField.hidden = !Number.isInteger(metrics.audio_tile);
      audio.disabled = pending || !canEdit || !instance || tileCount < 2;
      if (audioField.hidden) return;
      const nextLabels = Array.from({ length: tileCount }, (_, index) => metrics[`tile_name_${index + 1}`] ?? `Джерело ${index + 1}`);
      if (nextLabels.some((label, index) => label !== labels[index])) {
        labels = nextLabels;
        audio.replaceChildren(...labels.map((label, index) => new Option(`${index + 1} · ${label}`, String(index + 1))));
      }
      if (metrics.audio_tile_revision >= revision) {
        revision = metrics.audio_tile_revision;
        selected = metrics.audio_tile;
      }
      if (!pending) audio.value = String(selected);
    },
    /** Remove the link and release its listener. */
    unmount() {
      address.removeEventListener("focus", selectAddress);
      audio.removeEventListener("change", changeAudio);
      instance = null;
      nameFields.clear();
      nameDrafts.clear();
      row.remove();
    },
  };
}

/** Display viewer and input statistics in the session dialog. */
export function sessionRows(detail, { formatNumber }) {
  const metrics = detail.status?.metrics ?? {};
  return [["Активні джерела", metrics.live_tiles], ["Глядачі WebRTC", metrics.webrtc_viewers],
    ["Помилки входів", metrics.input_errors]]
    .filter(([, value]) => Number.isInteger(value))
    .map(([label, value]) => [label, formatNumber(value)]);
}
