import { appendField, selectField } from "/assets/node-fields.js";

const VIDEO_MODES = [
  ["source", "Як у джерела"], ["720p50", "720p50"], ["720p5994", "720p59.94"], ["720p60", "720p60"],
  ["1080i50", "1080i50"], ["1080i5994", "1080i59.94"], ["1080i60", "1080i60"],
  ["1080p2398", "1080p23.98"], ["1080p24", "1080p24"], ["1080p25", "1080p25"],
  ["1080p2997", "1080p29.97"], ["1080p30", "1080p30"], ["1080p50", "1080p50"],
  ["1080p5994", "1080p59.94"], ["1080p60", "1080p60"], ["2160p25", "2160p25"],
  ["2160p50", "2160p50"], ["2160p5994", "2160p59.94"], ["2160p60", "2160p60"],
];

/** Create a bounded integer input for a saved setting. */
function numberInput(min, max) {
  const input = document.createElement("input");
  Object.assign(input, { type: "number", min: String(min), max: String(max), step: "1", required: true });
  return input;
}

/** Add custom arrows while accepting manually typed values across the full range. */
function steppedNumberField(container, { label, min, max, initial, nextValue, readOnly, helpText }) {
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
  let help;
  if (helpText) {
    help = document.createElement("small");
    help.className = "field-help";
    help.textContent = helpText;
    row.append(help);
  }
  container.append(row);
  return { input, help };
}

/** Provide whole-second arrows while accepting an exact fractional GOP interval. */
function gopField(container, readOnly) {
  return steppedNumberField(container, {
    label: "Інтервал ключових кадрів, с", min: 0.02, max: 60, initial: 1, readOnly,
    helpText: "Максимальний інтервал. Кількість кадрів розраховується за частотою виходу.",
    /** Step to the next whole second in the requested direction. */
    nextValue(value, direction) { return direction > 0 ? Math.floor(value) + 1 : Math.ceil(value) - 1; },
  });
}
/** 
const FORMATS = {
  NV12: "4:2:0 · 8 біт (NV12)", P010_10LE: "4:2:0 · 10 біт (P010)",
  NV16: "4:2:2 · 8 біт (NV16)", P210_10LE: "4:2:2 · 10 біт (P210)", Y444: "4:4:4 · 8 біт (Y444)",
  Y444_16LE: "4:4:4 · Y444_16LE",
};*/
const TUNING = {
  preset: ["Пресет NVENC", {}, "p4"],
  tune: ["Оптимізація", { "high-quality": "Якість", "low-latency": "Низька затримка",
    "ultra-low-latency": "Мінімальна затримка" }, "high-quality"],
  multi_pass: ["Багатопрохідний аналіз", { disabled: "Вимкнено", "two-pass-quarter": "Два проходи · ¼ роздільності",
    "two-pass": "Два проходи · повна роздільність" }, "disabled"],
};
const RATES = { cbr: "Постійний бітрейт (CBR)", vbr: "Змінний бітрейт (VBR)", cqp: "Постійний квантизатор (CQP)" };
const LIMITS = { b_frames: ["B-кадри, максимум", 16], lookahead_frames: ["Аналіз наперед, кадрів", 64],
  vbv_kbits: ["Буфер VBV, кбіт", 1000000] };
const FLAGS = { spatial_aq: "Просторове адаптивне квантування", temporal_aq: "Часове адаптивне квантування" };

/** Draw the per-device controls using only verified combinations reported by the GPU probe. */
function mountNvencSettings(container, {
  codec, readOnly, modeChoices, numberInput, gopField, defaults = {}, filterModes,
}) {
  const status = document.createElement("small");
  status.className = "field-help";
  status.setAttribute("aria-live", "polite");
  const gpu = appendField(container, "Відеокарта NVIDIA", selectField([], ""), { readOnly });
  gpu.required = true;
  container.append(status);
  const profile = appendField(container, "Профіль енкодера", selectField([], ""), { readOnly });
  /**const format = appendField(container, "Піксельний формат", selectField([], ""), { readOnly });*/
  const mode = appendField(container, "Режим відео", selectField([], ""), { readOnly });
  const rate = appendField(container, "Керування бітрейтом", selectField([], ""), { readOnly });
  const bitrate = appendField(container, "Бітрейт відео, кбіт/с", numberInput(100, 1000000), { readOnly });
  const peak = appendField(container, "Максимальний бітрейт VBR, кбіт/с", numberInput(100, 1000000), { readOnly });
  peak.required = false;
  const quantizer = appendField(container, "QP", numberInput(0, 51), { readOnly });
  const { input: gop } = gopField(container, readOnly);
  const enums = Object.fromEntries(Object.entries(TUNING).map(([key, [label]]) =>
    [key, appendField(container, label, selectField([], ""), { readOnly })]));
  const integers = Object.fromEntries(Object.entries(LIMITS).map(([key, [label, max]]) =>
    [key, appendField(container, label, numberInput(0, max), { readOnly })]));
  const flags = Object.fromEntries(Object.entries(FLAGS).map(([key, label]) => {
    const check = Object.assign(document.createElement("input"), { type: "checkbox" });
    return [key, appendField(container, label, check, { readOnly })];
  }));
  const linked = [profile, /**format,*/ mode, rate, ...Object.values(enums)];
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

  /** Keep rate, profile and optional tuning controls consistent with the current device. */
  function refresh() {
    const available = choices.get(gpu.value);
    const profiles = available?.codec.encoder_modes ?? [];
    const options = available?.codec.encoder_options ?? {};
    showChoices(profile, profiles.map(({ profile: name }) => [name, name]), draft.video_profile,
      defaults.video_profile ?? (codec === "h264" ? "high" : "main"));
    const formats = profiles.find((item) => item.profile === profile.value)?.formats ?? [];
    showChoices(format, formats.map(({ format: name }) => [name, FORMATS[name] ?? name]), draft.pixel_format, "NV12");
    const modes = formats.find((item) => item.format === format.value)?.modes ?? [];
    showChoices(mode, modeChoices.filter(([key]) => modes.includes(key)).map(([key, label]) =>
      [key, key === "source" ? "Як у джерела · з деінтерлейсом за потреби" : label]), draft.video_mode, "source");
    showChoices(rate, (options.rate_control ?? []).map((key) => [key, RATES[key]]), draft.rate_control, "cbr");
    for (const [key, field] of Object.entries(enums)) {
      const [, labels, preferred] = TUNING[key];
      const values = options[key] ?? [];
      showChoices(field, values.map((value) => [value, labels[value] ?? value]), draft[key], defaults[key] ?? preferred);
      field.parentElement.hidden = !values.length;
    }
    const ultraLow = enums.tune.value === "ultra-low-latency";
    for (const [key, field] of Object.entries(integers)) {
      const max = Math.min(options[key] ?? 0, LIMITS[key][1]);
      const restricted = (ultraLow && key !== "vbv_kbits") ||
        (key === "b_frames" && ["baseline", "constrained-baseline"].includes(profile.value));
      field.max = max;
      field.disabled = readOnly || !max || restricted;
      field.parentElement.hidden = !max || restricted;
    }
    for (const [key, field] of Object.entries(flags)) {
      field.disabled = readOnly || !options[key];
      field.parentElement.hidden = !options[key];
    }
    for (const [field, visible] of [[bitrate, Boolean(available) && rate.value !== "cqp"],
      [peak, rate.value === "vbr"], [quantizer, rate.value === "cqp"]]) {
      field.disabled = readOnly || !visible;
      field.parentElement.hidden = !visible;
    }
    peak.setCustomValidity(peak.value && peak.valueAsNumber < bitrate.valueAsNumber
      ? "Максимальний бітрейт має бути не меншим за цільовий." : "");
    status.textContent = available ? available.codec.element
      : snapshot?.query_running || !snapshot ? "Перевірка можливостей NVIDIA…"
        : "Підтверджені режими NVENC для вибраної карти недоступні.";
  }

  /** Keep drafts across capability updates and reset dependent selections after an explicit change. */
  function updateField(target) {
    if (target === gpu) {
      draft.gpu_id = gpu.value;
      for (const key of ["video_profile", /**"pixel_format",*/ "video_mode", "rate_control", ...Object.keys(TUNING)]) delete draft[key];
      for (const field of Object.values(integers)) field.value = 0;
      for (const field of Object.values(flags)) field.checked = false;
    } else if (target === profile) {
      draft.video_profile = profile.value;
      const next = choices.get(gpu.value)?.codec.encoder_modes.find((item) => item.profile === profile.value);
      /*const sameFormat = next?.formats.find((item) => item.format === format.value);
      draft.pixel_format = sameFormat?.format;*/
      draft.video_mode = sameFormat?.modes.includes(mode.value) ? mode.value : undefined;
    } else if (target === format) {
     /**  draft.pixel_format = format.value;*/
      const selected = choices.get(gpu.value)?.codec.encoder_modes.find((item) => item.profile === profile.value);
      const current = selected?.formats.find((item) => item.format === format.value);
      draft.video_mode = current?.modes.includes(mode.value) ? mode.value : undefined;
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
      bitrate.value = settings.bitrate_kbps ?? defaults.bitrate_kbps ?? 6000;
      peak.value = settings.max_bitrate_kbps ?? "";
      quantizer.value = settings.quantizer ?? 23;
      gop.value = settings.gop_seconds ?? defaults.gop_seconds ?? 1;
      for (const [key, field] of Object.entries(integers)) field.value = settings[key] ?? 0;
      for (const [key, field] of Object.entries(flags)) field.checked = settings[key] ?? false;
      this.updateCapabilities(snapshot);
    },
    /** Ignore unverified GPU inventory and retain the current operator selection. */
    updateCapabilities(result) {
      snapshot = result;
      choices = new Map();
      for (const adapter of result?.stale ? [] : result?.adapters ?? []) {
        const entry = adapter.codecs?.find((item) => item.codec === codec && item.encoder_modes?.length &&
          item.encoder_options?.rate_control?.length);
        if (!entry) continue;
        const modes = filterModes ? filterModes(entry.encoder_modes) : entry.encoder_modes;
        if (modes.length) choices.set(adapter.adapter_id, { adapter, codec: { ...entry, encoder_modes: modes } });
      }
      const saved = draft.gpu_id ?? (choices.size === 1 ? choices.keys().next().value : undefined);
      showChoices(gpu, [...choices].map(([key, { adapter }]) => [key, `${adapter.display_name} · ${adapter.pci_bus_id}`]),
        saved, null, true);
      refresh();
    },
    /** Update dependent controls after an operator edit within the hardware section. */
    onEdit(target) {
      if (container.contains(target)) updateField(target);
    },
    /** Return the effective video rate used for the mux budget. */
    muxRate() {
      if (rate.value === "cqp") return null;
      return rate.value === "vbr" && peak.value ? peak.valueAsNumber : bitrate.valueAsNumber;
    },
    /** Serialize only supported and applicable NVENC controls. */
    readSettings() {
      if (!choices.has(gpu.value) || linked.some((field) => !field.parentElement.hidden && !field.checkValidity())) {
        throw new Error("Оберіть NVIDIA GPU та доступні для неї параметри відео.");
      }
      const settings = { gpu_id: gpu.value, video_profile: profile.value, /**pixel_format: format.value,*/
        video_mode: mode.value, rate_control: rate.value, gop_seconds: gop.valueAsNumber };
      if (rate.value === "cqp") settings.quantizer = quantizer.valueAsNumber;
      else settings.bitrate_kbps = bitrate.valueAsNumber;
      if (rate.value === "vbr" && peak.value) settings.max_bitrate_kbps = peak.valueAsNumber;
      for (const [key, field] of Object.entries({ ...enums, ...integers, ...flags })) {
        if (field.disabled) continue;
        settings[key] = field.type === "checkbox" ? field.checked : field.type === "number" ? field.valueAsNumber : field.value;
      }
      return settings;
    },
  };
}

/** Limit choices to progressive browser-compatible 8-bit 4:2:0 AVC. */
function browserModes(modes) {
  const profiles = ["constrained-baseline", "baseline", "main", "high"];
  return modes.filter(({ profile }) => profiles.includes(profile))
    .map(({ profile, formats }) => ({ profile, formats: formats.filter(({ format }) => format === "NV12") }))
    .filter(({ formats }) => formats.length);
}

/** Mount the common NVENC editor with defaults for low-latency playback. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-webrtc-output__fields";
  container.append(fields);
  const nvenc = mountNvencSettings(fields, {
    codec: "h264", readOnly, modeChoices: VIDEO_MODES, numberInput, gopField, filterModes: browserModes,
    defaults: { video_profile: "constrained-baseline", bitrate_kbps: 4000, preset: "p1",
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
      const settings = config?.settings ?? {};
      nvenc.updateConfig({ ...settings, bitrate_kbps: settings.bitrate_kbps ?? settings.video_bitrate_kbps });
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

/** Expose the stable browser player URL directly on the node card. */
export function mountCard(container, { config }) {
  const row = document.createElement("div");
  row.className = "node-webrtc-output__watch";
  const link = document.createElement("a");
  link.href = `/watch/${encodeURIComponent(config.id)}`;
  link.target = "_blank";
  link.rel = "noopener";
  link.textContent = "Відкрити трансляцію";
  const address = document.createElement("input");
  address.type = "url";
  address.value = link.href;
  address.readOnly = true;
  address.setAttribute("aria-label", "Посилання на трансляцію");

  /** Select the full address for copying, including on HTTP deployments. */
  const selectAddress = () => address.select();
  address.addEventListener("focus", selectAddress);
  row.append(link, address);
  container.append(row);
  return {
    /** Release the card's link and input. */
    unmount() {
      address.removeEventListener("focus", selectAddress);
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
