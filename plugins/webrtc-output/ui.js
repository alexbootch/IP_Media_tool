import { appendField, selectField } from "/assets/node-fields.js";

const VIDEO_SIZES = ["720p", "1080p", "2160p"];

/** Create a bounded integer input for a saved setting. */
function numberInput(min, max) {
  const input = document.createElement("input");
  Object.assign(input, { type: "number", min: String(min), max: String(max), step: "1", required: true });
  return input;
}

/** Add custom arrows while accepting manually typed values across the full range. */
function steppedNumberField(container, { label, min, max, initial, nextValue, readOnly }) {
  const row = document.createElement("div");
  row.className = "node-webrtc-output__stepper";
  const input = appendField(row, label, numberInput(min, max), { readOnly });
  input.step = "any";
  const buttons = document.createElement("div");

  /** Apply the field's increment while clamping the result to the configured bounds. */
  function adjust(direction) {
    const value = input.valueAsNumber;
    const next = Number.isNaN(value) ? initial : nextValue(value, direction);
    const clamped = Math.min(max, Math.max(min, next));
    if (value === clamped) return;
    input.valueAsNumber = clamped;
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }

  for (const [direction, icon, action] of [[1, "▴", "Збільшити"], [-1, "▾", "Зменшити"]]) {
    const button = document.createElement("button");
    Object.assign(button, { type: "button", textContent: icon, disabled: readOnly });
    button.setAttribute("aria-label", `${action} ${label}`);
    /** Move by the same increment as the input's keyboard arrows. */
    button.onclick = () => adjust(direction);
    buttons.append(button);
  }
  /** Keep keyboard and pointer stepping consistent. */
  input.onkeydown = (event) => {
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    event.preventDefault();
    adjust(event.key === "ArrowUp" ? 1 : -1);
  };
  row.append(buttons);
  container.append(row);
  return input;
}

/** Provide whole-second arrows while accepting an exact fractional GOP interval. */
function gopField(container, readOnly) {
  return steppedNumberField(container, {
    label: "Макс. інтервал GOP, с", min: 0.02, max: 60, initial: 1, readOnly,
    /** Step to the next whole second in the requested direction. */
    nextValue(value, direction) { return direction > 0 ? Math.floor(value) + 1 : Math.ceil(value) - 1; },
  });
}
const TUNING = {
  preset: ["Пресет NVENC", {}, "p4"],
  tune: ["Оптимізація", { "high-quality": "Якість", "low-latency": "Низька затримка",
    "ultra-low-latency": "Мінімальна затримка" }, "high-quality"],
};
const RATES = { cbr: "CBR · постійний", vbr: "VBR · змінний" };
const MAX_VBV_KBITS = 1000000;

/** Add a row of related settings to the WebRTC form. */
function fieldRow(container) {
  const row = document.createElement("div");
  row.className = "node-webrtc-output__row";
  container.append(row);
  return row;
}

/** Draw the per-device controls using only verified combinations reported by the GPU probe. */
function mountNvencSettings(container, { readOnly, defaults }) {
  const status = document.createElement("small");
  status.className = "field-help";
  status.setAttribute("aria-live", "polite");
  const video = fieldRow(container);
  const gpu = appendField(video, "Відеокарта NVIDIA", selectField([], ""), { readOnly });
  gpu.required = true;
  const mode = appendField(video, "Розмір кадру", selectField([], ""), { readOnly });
  container.append(status);
  const encoder = fieldRow(container);
  const enums = Object.fromEntries(Object.entries(TUNING).map(([key, [label]]) =>
    [key, appendField(encoder, label, selectField([], ""), { readOnly })]));
  const rates = fieldRow(container);
  const rate = appendField(rates, "Керування бітрейтом", selectField([], ""), { readOnly });
  const bitrate = appendField(rates, "Бітрейт, кбіт/с", numberInput(100, 1000000), { readOnly });
  const limits = fieldRow(container);
  const peak = appendField(limits, "Макс. VBR, кбіт/с", numberInput(100, 1000000), { readOnly });
  peak.required = false;
  const vbv = appendField(limits, "Буфер VBV, кбіт", numberInput(0, MAX_VBV_KBITS), { readOnly });
  const frames = fieldRow(container);
  const gop = gopField(frames, readOnly);
  const linked = [mode, rate, ...Object.values(enums)];
  let choices = new Map();
  let snapshot;
  let draft = {};

  /** Replace options and mark a previously saved value unavailable until the user changes it. */
  function showChoices(field, items, saved, preferred, explicit = false) {
    const value = saved ?? (explicit ? "" : items.find(([key]) => key === preferred)?.[0] ?? items[0]?.[0]) ?? "";
    const usable = items.some(([key]) => key === value);
    field.replaceChildren(...items.map(([key, label]) => new Option(label, key)));
    if (!usable) {
      const invalid = new Option(value ? `${value} · недоступно` : "Оберіть значення", value);
      invalid.disabled = true;
      field.prepend(invalid);
    }
    field.value = value;
    field.disabled = readOnly || !items.length;
    field.setCustomValidity(usable ? "" : "Оберіть доступне значення.");
  }

  /** Keep the rate and optional tuning controls consistent with the current device. */
  function refresh() {
    const available = choices.get(gpu.value);
    const options = available?.codec.encoder_options ?? {};
    const sizes = available?.sizes ?? [];
    showChoices(mode, sizes.map((size) => [size, size]), draft.video_mode, "1080p");
    showChoices(rate, Object.entries(RATES).filter(([key]) => options.rate_control?.includes(key)), draft.rate_control, "cbr");
    for (const [key, field] of Object.entries(enums)) {
      const [, labels, preferred] = TUNING[key];
      const values = options[key] ?? [];
      showChoices(field, values.map((value) => [value, labels[value] ?? value]), draft[key], defaults[key] ?? preferred);
    }
    const maxVbv = Math.min(options.vbv_kbits ?? 0, MAX_VBV_KBITS);
    vbv.max = maxVbv;
    vbv.disabled = readOnly || !maxVbv;
    bitrate.disabled = readOnly || !available;
    peak.disabled = readOnly || rate.value !== "vbr";
    peak.setCustomValidity(peak.value && peak.valueAsNumber < bitrate.valueAsNumber
      ? "Максимальний бітрейт має бути не меншим за цільовий." : "");
    status.hidden = Boolean(available);
    status.textContent = available ? ""
      : snapshot?.query_running || !snapshot ? "Перевірка можливостей NVIDIA…"
        : "Підтверджені режими NVENC для вибраної карти недоступні.";
  }

  /** Keep drafts across capability updates and reset dependent selections after an explicit change. */
  function updateField(target) {
    if (target === gpu) {
      draft.gpu_id = gpu.value;
      for (const key of ["video_mode", "rate_control", ...Object.keys(TUNING)]) delete draft[key];
      vbv.value = 0;
    } else if (target === mode) draft.video_mode = mode.value;
    else if (target === rate) draft.rate_control = rate.value;
    else {
      for (const [key, field] of Object.entries(enums)) {
        if (field === target) draft[key] = field.value;
      }
    }
    refresh();
  }

  return {
    /** Apply a saved GPU and tuning draft before loading the capability snapshot. */
    updateConfig(settings) {
      draft = { ...settings };
      draft.video_mode = VIDEO_SIZES.find((size) => settings.video_mode?.startsWith(size));
      if (!Object.hasOwn(RATES, settings.rate_control)) delete draft.rate_control;
      bitrate.value = settings.bitrate_kbps ?? defaults.bitrate_kbps;
      peak.value = settings.max_bitrate_kbps ?? "";
      gop.value = settings.gop_seconds ?? defaults.gop_seconds;
      vbv.value = settings.vbv_kbits ?? 0;
      this.updateCapabilities(snapshot);
    },
    /** Ignore unverified GPU inventory and retain the current operator selection. */
    updateCapabilities(result) {
      snapshot = result;
      choices = new Map();
      for (const adapter of result?.stale ? [] : result?.adapters ?? []) {
        const entry = adapter.codecs?.find((item) => item.codec === "h264" && item.encoder_modes?.length &&
          item.encoder_options?.rate_control?.some((key) => Object.hasOwn(RATES, key)));
        if (!entry) continue;
        const sizes = browserSizes(entry.encoder_modes);
        if (sizes.length) choices.set(adapter.adapter_id, { adapter, codec: entry, sizes });
      }
      const saved = draft.gpu_id ?? (choices.size === 1 ? choices.keys().next().value : undefined);
      showChoices(gpu, [...choices].map(([key, { adapter }]) => [key, choices.size > 1
        ? `${adapter.display_name} · ${adapter.pci_bus_id}` : adapter.display_name]), saved, null, true);
      refresh();
    },
    /** Update dependent controls after an operator edit within the hardware section. */
    onEdit(target) {
      if (container.contains(target)) updateField(target);
    },
    /** Serialize only supported and applicable NVENC controls. */
    readSettings() {
      if (!choices.has(gpu.value) || !mode.value || !rate.value || linked.some((field) => !field.checkValidity())) {
        throw new Error("Оберіть NVIDIA GPU та доступні для неї параметри відео.");
      }
      const settings = { gpu_id: gpu.value,
        video_mode: mode.value, rate_control: rate.value, gop_seconds: gop.valueAsNumber, bitrate_kbps: bitrate.valueAsNumber };
      if (rate.value === "vbr" && peak.value) settings.max_bitrate_kbps = peak.valueAsNumber;
      if (!vbv.disabled) settings.vbv_kbits = vbv.valueAsNumber;
      for (const [key, field] of Object.entries(enums)) {
        if (!field.disabled) settings[key] = field.value;
      }
      return settings;
    },
  };
}

/** Return sizes verified at any sampled rate for Constrained Baseline with NV12. */
function browserSizes(profiles) {
  const profile = profiles.find(({ profile: name }) => name === "constrained-baseline");
  const modes = profile?.formats.find(({ format }) => format === "NV12")?.modes ?? [];
  return VIDEO_SIZES.filter((size) => modes.some((mode) => mode.startsWith(size)));
}

/** Mount the WebRTC NVENC editor with defaults for low-latency playback. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-webrtc-output__fields";
  container.append(fields);
  const nvenc = mountNvencSettings(fields, {
    readOnly,
    defaults: { bitrate_kbps: 4000, preset: "p1",
      tune: "ultra-low-latency", gop_seconds: 0.5 },
  });
  let dirty = false;

  /** Preserve settings edits while the graph receives updates. */
  function onEdit(event) {
    dirty = true;
    nvenc.onEdit(event.target);
  }
  fields.addEventListener("input", onEdit);
  fields.addEventListener("change", onEdit);

  return {
    /** Return only NVENC controls supported by the selected GPU. */
    readSettings() {
      return nvenc.readSettings();
    },
    /** Load the saved settings or the defaults for a new output. */
    updateConfig(config) {
      if (dirty) return;
      nvenc.updateConfig(config?.settings ?? {});
    },
    /** Populate device-supported modes when the graph receives GPU capabilities. */
    updateCapabilities(capabilities) {
      nvenc.updateCapabilities(capabilities);
    },
    /** Release this settings panel. */
    unmount() {
      fields.removeEventListener("input", onEdit);
      fields.removeEventListener("change", onEdit);
      fields.remove();
    },
  };
}

/** Expose the player URL and the live audio pair on the node card. */
export function mountCard(container, { config, request, canEdit }) {
  const row = document.createElement("div");
  row.className = "node-webrtc-output__watch";
  const link = document.createElement("a");
  link.href = `/watch/${encodeURIComponent(config.id)}`;
  link.target = "_blank";
  link.rel = "noopener";
  link.textContent = "Відкрити трансляцію";
  const resize = document.createElement("span");
  resize.className = "node-webrtc-output__resize";
  resize.title = "Масштабування кадру: вхід → вихід";
  const sourceSize = document.createElement("span");
  const targetSize = document.createElement("span");
  resize.append(sourceSize, " → ", targetSize);
  resize.hidden = true;
  const address = document.createElement("input");
  address.type = "url";
  address.value = link.href;
  address.readOnly = true;
  address.setAttribute("aria-label", "Посилання на трансляцію");

  /** Select the full address for copying, including on HTTP deployments. */
  const selectAddress = () => address.select();
  address.addEventListener("focus", selectAddress);
  const audioField = document.createElement("label");
  audioField.className = "node-webrtc-output__audio-pair";
  const pair = document.createElement("select");
  audioField.append("Аудіопара", pair);
  audioField.hidden = true;
  const error = document.createElement("small");
  error.className = "node-webrtc-output__audio-error";
  error.setAttribute("role", "alert");
  error.hidden = true;
  let currentPair = null;
  let instance = null;
  let revision = -1;
  let optionsKey = "";
  let pending = false;

  /** Change one live pair for all viewers while preserving the worker's acknowledged selection. */
  async function changePair() {
    const target = instance;
    pending = pair.disabled = true;
    error.hidden = true;
    try {
      const applied = await request(`/api/nodes/${encodeURIComponent(config.id)}/webrtc/audio-pair`, {
        method: "POST", body: { pair: Number(pair.value) },
      });
      if (instance === target && applied.instance_id === target && applied.revision >= revision) {
        currentPair = applied.pair;
        revision = applied.revision;
      }
    } catch (failure) {
      if (instance === target) {
        error.textContent = failure.message;
        error.hidden = false;
      }
    } finally {
      pending = false;
      pair.value = String(currentPair);
      pair.disabled = !canEdit || !instance || pair.options.length < 2;
    }
  }

  /** Reconcile the pair with worker status without undoing a newly acknowledged switch. */
  function showAudioPair(worker) {
    const { webrtc_audio_pairs: options, webrtc_audio_channels: channels, webrtc_audio_pair: selected,
      webrtc_audio_revision: workerRevision } = worker?.metrics ?? {};
    if (instance !== (worker?.instance_id ?? null)) {
      instance = worker?.instance_id ?? null;
      revision = -1;
      error.hidden = true;
    }
    audioField.hidden = !options;
    if (!options) return;
    const key = `${options}:${channels}`;
    if (optionsKey !== key) {
      optionsKey = key;
      pair.replaceChildren(...options.split(",").map((value) => {
        const left = Number(value) * 2 - 1;
        const label = left < channels ? `${left}–${left + 1}` : channels === 1 ? "1 · Моно" : `${left} · Тиша справа`;
        return new Option(label, value);
      }));
    }
    if (workerRevision >= revision) {
      currentPair = selected;
      revision = workerRevision;
    }
    if (!pending) pair.value = String(currentPair);
    pair.disabled = pending || !canEdit || pair.options.length < 2;
  }

  pair.addEventListener("change", changePair);
  row.append(link, resize, address, audioField, error);
  container.append(row);
  return {
    /** Show resize and the live audio route using the existing status poll. */
    updateStatus(worker) {
      showAudioPair(worker);
      const value = worker?.metrics?.video_resize;
      const sizes = typeof value === "string" && /^(\d+(?:×\d+)?)→(\d+)$/.exec(value);
      resize.hidden = !sizes;
      if (!sizes) return;
      const [, source, target] = sizes;
      if (sourceSize.textContent !== source || targetSize.textContent !== target) {
        sourceSize.textContent = source;
        targetSize.textContent = target;
      }
    },
    /** Release the card controls and their listeners. */
    unmount() {
      address.removeEventListener("focus", selectAddress);
      pair.removeEventListener("change", changePair);
      row.remove();
    },
  };
}

/** Format this stream's codec and connected viewer count. */
export function sessionRows(detail, { formatNumber }) {
  const { webrtc_viewers: viewers, video_codec: codec } = detail.status?.metrics ?? {};
  if (!Number.isInteger(viewers)) return [];
  const rows = [["Глядачі WebRTC", formatNumber(viewers)]];
  if (codec) rows.push(["Відеокодек", codec]);
  return rows;
}
