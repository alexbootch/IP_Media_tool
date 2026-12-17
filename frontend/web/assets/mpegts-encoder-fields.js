import { appendField, selectField, srtAddressField } from "/assets/node-fields.js";
import { mountNvencSettings } from "/assets/nvenc-encoder-fields.js";

const VIDEO_CODECS = [["h264", "H.264 · x264 (програмний)"], ["jpegxs", "JPEG XS · SVT (програмний)"]];
export const VIDEO_MODES = [
  ["source", "Як у джерела"], ["720p50", "720p50"], ["720p5994", "720p59.94"], ["720p60", "720p60"],
  ["1080i50", "1080i50"], ["1080i5994", "1080i59.94"], ["1080i60", "1080i60"],
  ["1080p2398", "1080p23.98"], ["1080p24", "1080p24"], ["1080p25", "1080p25"],
  ["1080p2997", "1080p29.97"], ["1080p30", "1080p30"], ["1080p50", "1080p50"],
  ["1080p5994", "1080p59.94"], ["1080p60", "1080p60"], ["2160p25", "2160p25"],
  ["2160p50", "2160p50"], ["2160p5994", "2160p59.94"], ["2160p60", "2160p60"],
];
const PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow", "placebo"];
const PIXEL_FORMATS = [
  ["auto", "Автоматично"], ["I420", "4:2:0 · 8 біт (I420)"], ["I420_10LE", "4:2:0 · 10 біт"],
  ["Y42B", "4:2:2 · 8 біт"], ["I422_10LE", "4:2:2 · 10 біт"],
  ["Y444", "4:4:4 · 8 біт"], ["Y444_10LE", "4:4:4 · 10 біт"],
];
const JPEGXS_PIXEL_FORMATS = [
  ["auto", "Автоматично"], ["Y42B", "4:2:2 · 8 біт"], ["I422_10LE", "4:2:2 · 10 біт"], ["I422_12LE", "4:2:2 · 12 біт"],
  ["Y444", "4:4:4 · 8 біт"], ["Y444_10LE", "4:4:4 · 10 біт"], ["Y444_12LE", "4:4:4 · 12 біт"],
];
const JPEGXS_PARAMETERS = [
  { key: "bits_per_pixel", label: "Біт на піксель", min: 0.001, max: 100, step: 0.1, initial: 3 },
  { key: "rate_control_mode", label: "Керування бітрейтом", initial: "cbr-precinct", choices: [
    ["cbr-precinct", "CBR · бюджет на прецинкт"], ["cbr-precinct-move-padding", "CBR · перерозподіл заповнення між прецинктами"],
    ["cbr-slice", "CBR · бюджет на слайс"],
  ] },
  { key: "quant_mode", label: "Квантування", initial: "deadzone", choices: [["deadzone", "З мертвою зоною"], ["uniform", "Рівномірне"]] },
  { key: "coding_signs", label: "Кодування знаків", initial: "disable", choices: [["disable", "Вимкнено"], ["fast", "Швидке"], ["full", "Повне"]] },
  { key: "decomp_h", label: "Горизонтальна декомпозиція", min: 1, max: 5, initial: 5 },
  { key: "decomp_v", label: "Вертикальна декомпозиція", min: 0, max: 2, initial: 2 },
  { key: "slice_height", label: "Висота слайса, рядків", min: 1, max: 16, initial: 16 },
  { key: "threads", label: "Потоки енкодера", min: 0, max: 2147483647, initial: 0, help: "0 — автоматично." },
];
const BASELINE = new Set(["constrained-baseline", "baseline"]);
const PROFILES = [
  ["constrained-baseline", "Constrained Baseline", ["I420"]], ["baseline", "Baseline", ["I420"]],
  ["main", "Main", ["I420"]], ["high", "High", ["I420"]], ["high-10", "High 10", ["I420_10LE"]],
  ["high-4:2:2", "High 4:2:2", ["Y42B", "I422_10LE"]], ["high-4:4:4", "High 4:4:4", ["Y444", "Y444_10LE"]],
];
const RATE_MODES = [["bitrate", "Цільовий бітрейт (ABR)"], ["cbr", "Постійний бітрейт (CBR)"],
  ["cqp", "Постійний квантизатор (CQP)"],
  ["crf", "Постійна якість (CRF)"]];
const MUX_MODES = [["variable", "Змінний"], ["auto", "Постійний · автоматично"], ["manual", "Постійний · вручну"]];
const DEFAULT_MUX_RESERVE_PERCENT = 10;
const MIN_MUX_RESERVE_KBPS = 250;
const PCM_PAIR_KBPS = 2700;
const formatNumber = new Intl.NumberFormat("uk-UA");
const AUDIO_CODECS = [["aac-mpeg4", "AAC-LC · MPEG-4"], ["aac-mpeg2", "AAC-LC · MPEG-2"],
  ["mp2", "MPEG-1 Layer II"], ["pcm", "PCM · SMPTE 302M"]];
const MP2_BITRATES = [64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384];
const MAX_PAIRS = 32;

/** Create a bounded integer input for a saved setting. */
export function numberInput(min, max) {
  const input = document.createElement("input");
  Object.assign(input, { type: "number", min: String(min), max: String(max), step: "1", required: true });
  return input;
}

/** Add custom arrows while accepting manually typed values across the full range. */
function steppedNumberField(container, { label, min, max, initial, nextValue, readOnly, helpText }) {
  const row = document.createElement("div");
  row.className = "node-mpegts-encoder__stepper";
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
export function gopField(container, readOnly) {
  return steppedNumberField(container, {
    label: "Інтервал ключових кадрів, с", min: 0.02, max: 60, initial: 1, readOnly,
    helpText: "Максимальний інтервал. Кількість кадрів розраховується за частотою виходу.",
    /** Step to the next whole second in the requested direction. */
    nextValue(value, direction) { return direction > 0 ? Math.floor(value) + 1 : Math.ceil(value) - 1; },
  });
}

/** Build a default row with a matching source pair and only the first PID enabled. */
function defaultPair(index) {
  return { enabled: index === 0, source_pair: index + 1, codec: "aac-mpeg4", mode: "stereo", bitrate_kbps: 192 };
}

/** Select valid channel routing or encoding modes for each audio codec. */
function audioModes(codec) {
  return codec.startsWith("aac-")
    ? [["stereo", "L+R"], ["left_both", "Left to Both"], ["right_both", "Right to Both"]]
    : [["stereo", "Stereo"], ["dual_mono", "Dual Mono"]];
}

/** Preserve the saved bitrate unless an inactive row contains an incomplete edit. */
function serializePair(pair) {
  const bitrate = pair.bitrate_kbps;
  const valid = Number.isInteger(bitrate) && bitrate >= 64 && bitrate <= 384 &&
    (pair.codec !== "mp2" || MP2_BITRATES.includes(bitrate));
  return { ...pair, bitrate_kbps: pair.codec === "pcm" || (!pair.enabled && !valid) ? 192 : bitrate };
}

/** Estimate the same MPEG-TS budget that the worker validates before starting. */
function minimumMuxRate(video, reservePercent, pairs) {
  const audio = pairs.filter((pair) => pair.enabled).reduce((sum, pair) =>
    sum + (pair.codec === "pcm" ? PCM_PAIR_KBPS : pair.bitrate_kbps), 0);
  const payload = video + audio;
  const reserve = Math.max(MIN_MUX_RESERVE_KBPS, Math.ceil(payload * reservePercent / 100));
  return Math.ceil((payload + reserve) / 100) * 100;
}

/** Estimate JPEG XS payload for a fixed standard mode using its exact frame rate. */
function jpegxsRate(mode, bpp) {
  const [, lines, scan, nominal] = /^(720|1080|2160)([pi])(\d+)$/.exec(mode);
  const width = { 720: 1280, 1080: 1920, 2160: 3840 }[lines];
  const fraction = { 2398: 24000, 2997: 30000, 5994: 60000 }[nominal];
  const framesPerSecond = (fraction ? fraction / 1001 : Number(nominal)) / (scan === "i" ? 2 : 1);
  return Math.ceil(width * Number(lines) * framesPerSecond * bpp / 1000);
}

/** Add an independently expandable settings section. */
function settingsSection(container, title, open = false) {
  const section = document.createElement("details");
  section.className = "node-mpegts-encoder__section";
  section.open = open;
  const summary = document.createElement("summary");
  summary.textContent = title;
  const content = document.createElement("div");
  content.className = "node-mpegts-encoder__section-content";
  section.append(summary, content);
  container.append(section);
  return content;
}

/** Mount a self-contained SRT sender form and preserve edits across status updates. */
export function mountEncoderSettings(container, { readOnly, request }, fixedCodec = null, hardware = false) {
  const fields = document.createElement("div");
  fields.className = "node-mpegts-encoder__fields";
  container.append(fields);
  const transport = fixedCodec ? null : settingsSection(fields, "SRT", true);
  const videoSettings = settingsSection(fields, "Відеоенкодер", Boolean(fixedCodec));
  const audio = settingsSection(fields, "Звук");
  const mode = transport && appendField(transport, "Режим SRT", selectField([["caller", "Caller"], ["listener", "Listener"]], "caller"), { readOnly });
  const address = transport && srtAddressField(transport, { readOnly, request, callerLabel: "Адреса приймача" });
  const port = transport && appendField(transport, "UDP-порт", numberInput(1, 65535), { readOnly });
  const latency = transport && appendField(transport, "Затримка SRT, мс", numberInput(20, 5000), { readOnly });
  const streamId = transport && appendField(transport, "Stream ID", document.createElement("input"), { readOnly });
  if (streamId) streamId.maxLength = 512;
  const codec = selectField(VIDEO_CODECS, fixedCodec ?? "h264");
  if (transport) appendField(videoSettings, "Кодек відео", codec, { readOnly });
  codec.required = true;
  const videoMode = appendField(videoSettings, "Режим відео", selectField(VIDEO_MODES, "source"), { readOnly });
  videoMode.parentElement.hidden = hardware;
  videoMode.disabled = hardware || readOnly;
  const nvenc = hardware ? mountNvencSettings(videoSettings, {
    codec: fixedCodec, readOnly, modeChoices: VIDEO_MODES, numberInput, gopField,
  }) : null;
  const x264 = document.createElement("fieldset");
  x264.className = "node-mpegts-encoder__encoder";
  const x264Title = document.createElement("legend");
  x264Title.textContent = "Параметри x264";
  x264.append(x264Title);
  videoSettings.append(x264);
  const pixelFormat = appendField(x264, "Піксельний формат", selectField(PIXEL_FORMATS, "auto"), { readOnly,
    help: "Для приймачів з обмеженнями декодера можна явно задати 4:2:0 · 8 біт." });
  const profile = appendField(x264, "Профіль енкодера", document.createElement("select"), { readOnly });
  const rateControl = appendField(x264, "Керування бітрейтом", selectField(RATE_MODES, "bitrate"), { readOnly });
  const bitrate = appendField(x264, "Бітрейт відео, кбіт/с", numberInput(100, 100000), { readOnly });
  const quantizer = appendField(x264, "QP / CRF", numberInput(1, 50), { readOnly,
    help: "Менше значення дає вищу якість і зазвичай більший бітрейт." });
  const vbv = appendField(x264, "Буфер VBV, мс", numberInput(0, 10000), { readOnly });
  const { input: gop, help: gopHelp } = gopField(x264, readOnly);
  const defaultGopHelp = gopHelp.textContent;
  const preset = appendField(x264, "Швидкість енкодера", selectField(PRESETS.map((value) => [value, value]), "veryfast"), { readOnly });
  const frames = appendField(x264, "B-кадри, максимум", numberInput(0, 16), { readOnly,
    help: "Доступні без оптимізації для низької затримки та з профілями, які підтримують B-кадри." });
  const lowLatency = document.createElement("input");
  lowLatency.type = "checkbox";
  appendField(x264, "Оптимізація енкодера для низької затримки", lowLatency, { readOnly });
  const jpegxs = document.createElement("fieldset");
  jpegxs.className = "node-mpegts-encoder__encoder";
  const jpegxsTitle = document.createElement("legend");
  jpegxsTitle.textContent = "Параметри JPEG XS";
  jpegxs.append(jpegxsTitle);
  videoSettings.append(jpegxs);
  const jpegxsFormat = appendField(jpegxs, "Піксельний формат", selectField(JPEGXS_PIXEL_FORMATS, "auto"), { readOnly });
  const jpegxsFields = {};
  for (const { key, label, min, max, step, initial, choices, help } of JPEGXS_PARAMETERS) {
    if (step) {
      jpegxsFields[key] = steppedNumberField(jpegxs, {
        label, min, max, initial, readOnly, helpText: help,
        /** Keep the exact decimal increment without accumulating floating-point artifacts. */
        nextValue(value, direction) { return Number((value + direction * step).toFixed(12)); },
      }).input;
      continue;
    }
    const control = choices ? selectField(choices, initial) : numberInput(min, max);
    jpegxsFields[key] = appendField(jpegxs, label, control, { readOnly, help });
  }
  const mux = document.createElement("fieldset");
  mux.className = "node-mpegts-encoder__mux";
  const muxTitle = document.createElement("legend");
  muxTitle.textContent = "Мультиплекс MPEG-TS";
  mux.append(muxTitle);
  const muxMode = appendField(mux, "Режим бітрейту мультиплексу", selectField(MUX_MODES, "variable"), { readOnly });
  const muxTarget = appendField(mux, "Бітрейт MPEG-TS, кбіт/с", numberInput(100, 1000000), { readOnly });
  const muxReserve = appendField(mux, "Запас MPEG-TS, %", numberInput(5, 100), { readOnly,
    help: "Запас над сумою бітрейтів відео й увімкнених аудіопар. Мінімальний запас — 250 кбіт/с." });
  const muxHint = document.createElement("small");
  muxHint.className = "field-help";
  muxHint.setAttribute("aria-live", "polite");
  mux.append(muxHint);
  (transport ?? settingsSection(fields, "Мультиплекс MPEG-TS")).append(mux);
  const hint = document.createElement("small");
  hint.className = "field-help";
  const pairRows = document.createElement("div");
  pairRows.className = "node-mpegts-encoder__audio";
  audio.append(hint, pairRows);
  let drafts = [defaultPair(0)];
  let channelCount = null;
  let dirty = false;
  let legacyGopFrames;

  /** Show the encoder options for the selected codec. */
  function refreshEncoder() {
    x264.hidden = hardware || codec.value !== "h264";
    x264.disabled = readOnly || x264.hidden;
    jpegxs.hidden = codec.value !== "jpegxs";
    jpegxs.disabled = readOnly || jpegxs.hidden;
    refreshJpegxs();
  }

  /** Validate the relationships between JPEG XS decomposition and slice settings. */
  function refreshJpegxs() {
    const horizontal = jpegxsFields.decomp_h;
    const vertical = jpegxsFields.decomp_v.valueAsNumber;
    const slice = jpegxsFields.slice_height;
    horizontal.setCustomValidity(horizontal.valueAsNumber < vertical
      ? "Горизонтальна декомпозиція має бути не меншою за вертикальну." : "");
    const multiple = 2 ** vertical;
    slice.setCustomValidity(slice.valueAsNumber % multiple
      ? `Висота слайса має бути кратною ${multiple}.` : "");
  }

  /** Explain the preserved frame count until the operator selects a time interval. */
  function refreshGopHelp() {
    const usesLegacy = legacyGopFrames !== undefined && gop.value === "";
    gop.required = !usesLegacy;
    gopHelp.textContent = usesLegacy
      ? `Збережений інтервал — ${legacyGopFrames} кадрів. Введіть значення в секундах, щоб перейти на автоматичний розрахунок.`
      : defaultGopHelp;
  }

  /** Refresh profiles that can encode the selected video format and scan mode. */
  function refreshProfiles(savedProfile = profile.value) {
    const interlaced = videoMode.value.includes("i");
    const profiles = [["auto", "Автоматично"], ...PROFILES.filter(([key, , formats]) =>
      (!interlaced || !BASELINE.has(key)) && (pixelFormat.value === "auto" || formats.includes(pixelFormat.value)))];
    profile.replaceChildren(...profiles.map(([key, label]) => new Option(label, key)));
    profile.value = profiles.some(([key]) => key === savedProfile) ? savedProfile : "auto";
    refreshRateFields();
  }

  /** Show only settings that affect the active rate control and profile. */
  function refreshRateFields() {
    bitrate.parentElement.hidden = rateControl.value === "cqp";
    bitrate.parentElement.firstElementChild.textContent = rateControl.value === "crf"
      ? "Максимальний бітрейт відео, кбіт/с" : "Бітрейт відео, кбіт/с";
    quantizer.parentElement.hidden = !["cqp", "crf"].includes(rateControl.value);
    vbv.parentElement.hidden = !["bitrate", "crf"].includes(rateControl.value);
    for (const field of [bitrate, quantizer, vbv]) field.disabled = readOnly || field.parentElement.hidden;
    const noBFrames = lowLatency.checked || BASELINE.has(profile.value);
    frames.disabled = readOnly || noBFrames;
    if (noBFrames) frames.value = 0;
  }

  /** Show the TS budget and prevent saving a manual rate without room for the streams. */
  function refreshMux() {
    const manual = muxMode.value === "manual";
    const fixed = muxMode.value !== "variable";
    muxTarget.parentElement.hidden = !manual;
    muxReserve.parentElement.hidden = !fixed;
    muxTarget.disabled = readOnly || !manual;
    muxReserve.disabled = readOnly || !fixed;
    muxMode.setCustomValidity("");
    muxTarget.setCustomValidity("");
    muxHint.textContent = "";
    if (!fixed) return;
    const usingJpegxs = codec.value === "jpegxs";
    const hardwareRate = nvenc?.muxRate();
    if (!usingJpegxs && (hardware ? hardwareRate === null : rateControl.value === "cqp")) {
      muxHint.textContent = "Для постійного MPEG-TS виберіть відеорежим з обмеженням бітрейту.";
      muxMode.setCustomValidity(muxHint.textContent);
      return;
    }
    const rate = usingJpegxs ? jpegxsFields.bits_per_pixel : bitrate;
    if ((hardware ? !Number.isFinite(hardwareRate) : !rate.validity.valid || !rate.value)
        || !muxReserve.validity.valid || !muxReserve.value) return;
    if (usingJpegxs && videoMode.value === "source") {
      muxHint.textContent = "Бітрейт JPEG XS та мінімум MPEG-TS розрахуються після отримання формату джерела.";
      return;
    }
    const pairs = drafts.slice(0, pairRows.childElementCount).map(serializePair);
    if (pairs.some((pair) => pair.enabled && (!Number.isInteger(pair.bitrate_kbps)
      || pair.bitrate_kbps < 64 || pair.bitrate_kbps > 384))) return;
    const videoKbps = hardware ? hardwareRate : usingJpegxs ? jpegxsRate(videoMode.value, rate.valueAsNumber) : rate.valueAsNumber;
    const minimum = minimumMuxRate(videoKbps, Number(muxReserve.value), pairs);
    muxHint.textContent = manual ? `Мінімальний бітрейт із запасом — ${formatNumber.format(minimum)} кбіт/с.`
      : `Розрахований бітрейт MPEG-TS — ${formatNumber.format(minimum)} кбіт/с.`;
    if (manual && muxTarget.valueAsNumber < minimum) muxTarget.setCustomValidity(muxHint.textContent);
  }

  /** Keep separate drafts for the advertised rows, including temporarily hidden ones. */
  function renderPairs() {
    const count = channelCount === null ? drafts.length : Math.max(1, Math.min(MAX_PAIRS, Math.ceil(channelCount / 2)));
    hint.textContent = channelCount === null ? "Кількість каналів з’явиться після запуску джерела."
      : channelCount === 0 ? "Джерело не має аудіо. Перша пара передаватиме тишу."
        : `Каналів у джерелі: ${channelCount}${channelCount > MAX_PAIRS * 2 ? ` · доступні перші ${MAX_PAIRS * 2}` : ""}`;
    while (drafts.length < count) drafts.push(defaultPair(drafts.length));
    pairRows.replaceChildren(...drafts.slice(0, count).map(mountPair));
    refreshMux();
  }

  /** Render one PID row with a persistent draft and codec-specific controls. */
  function mountPair(pair, index) {
    const row = document.createElement("fieldset");
    row.className = "node-mpegts-encoder__pair";
    const title = document.createElement("legend");
    title.textContent = `Пара ${index + 1}`;
    row.append(title);
    const route = document.createElement("div");
    route.className = "node-mpegts-encoder__route";
    row.append(route);
    const enabled = document.createElement("input");
    Object.assign(enabled, { type: "checkbox", checked: pair.enabled });
    appendField(route, "Увімкнено", enabled, { readOnly: readOnly || index === 0 });
    const count = channelCount === null ? Math.max(drafts.length, ...drafts.map(({ source_pair }) => source_pair))
      : Math.max(1, Math.min(MAX_PAIRS, Math.ceil(channelCount / 2)));
    const options = [];
    for (let slot = 1; slot <= count; slot += 1) {
      const left = slot * 2 - 1;
      const label = channelCount === 0 ? "Тиша" : channelCount === left ? `${left} + тиша` : `${left}–${left + 1}`;
      options.push([slot, label]);
    }
    if (pair.source_pair > count) options.push([pair.source_pair, `Пара ${pair.source_pair} · недоступна`]);
    const source = appendField(route, "Пара джерела", selectField(options, pair.source_pair), { readOnly });
    const audioCodec = appendField(row, "Кодек", selectField(AUDIO_CODECS, pair.codec), { readOnly });
    const audioMode = appendField(row, "Режим каналів", selectField(audioModes(pair.codec), pair.mode), { readOnly });
    const rate = appendField(row, "Бітрейт аудіо, кбіт/с", numberInput(64, 384), { readOnly });
    rate.value = pair.bitrate_kbps;

    /** Read current row edits without losing them while the source contract changes. */
    function savePair() {
      Object.assign(pair, { enabled: enabled.checked, source_pair: Number(source.value), codec: audioCodec.value,
        mode: audioMode.value, bitrate_kbps: rate.value === "" ? "" : Number(rate.value) });
    }

    /** Refresh choices and keep disabled rows out of browser validation. */
    function refreshPair() {
      const modes = audioModes(audioCodec.value);
      if (!modes.some(([key]) => key === pair.mode)) pair.mode = modes[0][0];
      audioMode.replaceChildren(...modes.map(([key, label]) => new Option(label, key)));
      audioMode.value = pair.mode;
      rate.parentElement.hidden = audioCodec.value === "pcm";
      const disabled = readOnly || !enabled.checked;
      source.disabled = audioCodec.disabled = audioMode.disabled = disabled;
      rate.disabled = disabled || audioCodec.value === "pcm";
      savePair();
    }

    /** Store row changes as they happen so a runtime poll can safely redraw the form. */
    function onRowEdit(event) {
      if (event.target === audioCodec || event.target === enabled) refreshPair();
      else savePair();
    }

    row.addEventListener("input", onRowEdit);
    row.addEventListener("change", onRowEdit);
    refreshPair();
    return row;
  }

  /** Preserve settings edits and update the video choices and mux budget. */
  function onEdit(event) {
    dirty = true;
    nvenc?.onEdit(event.target);
    if (event.target === mode) address.setMode(mode.value);
    if (event.target === codec) refreshEncoder();
    if (event.target === videoMode && legacyGopFrames !== undefined) {
      legacyGopFrames = undefined;
      if (gop.value === "") gop.value = 1;
    }
    if (event.target === gop || event.target === videoMode) refreshGopHelp();
    if ([videoMode, pixelFormat].includes(event.target)) refreshProfiles();
    if ([profile, rateControl, lowLatency].includes(event.target)) refreshRateFields();
    if (jpegxs.contains(event.target)) refreshJpegxs();
    refreshMux();
  }

  /** Reveal the invalid field before the browser tries to focus it. */
  function revealInvalidField(event) {
    const section = event.target.closest(".node-mpegts-encoder__section");
    if (section) section.open = true;
  }

  fields.addEventListener("input", onEdit);
  fields.addEventListener("change", onEdit);
  fields.addEventListener("invalid", revealInvalidField, true);
  return {
    /** Serialize the current node form using the node's versioned settings schema. */
    readSettings() {
      if (!hardware && !codec.value) {
        videoSettings.parentElement.open = true;
        throw new Error("Оберіть доступний відеокодек.");
      }
      const pairs = drafts.slice(0, pairRows.childElementCount).map(serializePair);
      if (pairs.some((pair) => pair.enabled && pair.codec === "mp2" && !MP2_BITRATES.includes(pair.bitrate_kbps))) {
        audio.parentElement.open = true;
        throw new Error(`Доступні бітрейти MPEG-1 Layer II: ${MP2_BITRATES.join(", ")} кбіт/с.`);
      }
      refreshMux();
      if (!muxMode.checkValidity() || !muxTarget.checkValidity()) {
        throw new Error(muxMode.validationMessage || muxTarget.validationMessage);
      }
      const settings = { video_mode: videoMode.value, audio_pairs: pairs, mux_rate_mode: muxMode.value };
      if (transport) Object.assign(settings, { mode: mode.value, address: address.read(), port: Number(port.value),
        latency_ms: Number(latency.value), stream_id: streamId.value, video_codec: codec.value });
      if (nvenc) {
        Object.assign(settings, nvenc.readSettings());
      } else if (codec.value === "jpegxs") {
        settings.pixel_format = jpegxsFormat.value;
        settings.jpegxs = Object.fromEntries(Object.entries(jpegxsFields).map(([key, control]) =>
          [key, control.type === "number" ? control.valueAsNumber : control.value]));
      } else {
        Object.assign(settings, { pixel_format: pixelFormat.value, video_profile: profile.value,
          rate_control: rateControl.value, speed_preset: preset.value, b_frames: Number(frames.value), low_latency: lowLatency.checked });
        if (!gop.checkValidity()) throw new Error(gop.validationMessage);
        if (legacyGopFrames !== undefined && gop.value === "") settings.gop_frames = legacyGopFrames;
        else settings.gop_seconds = gop.valueAsNumber;
        if (rateControl.value !== "cqp") settings.bitrate_kbps = Number(bitrate.value);
        if (!quantizer.parentElement.hidden) settings.quantizer = Number(quantizer.value);
        if (!vbv.parentElement.hidden) settings.vbv_buffer_ms = Number(vbv.value);
      }
      if (muxMode.value !== "variable") settings.mux_reserve_percent = Number(muxReserve.value);
      if (muxMode.value === "manual") settings.mux_bitrate_kbps = Number(muxTarget.value);
      return settings;
    },
    /** Load the persisted configuration before the operator starts editing it. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      nvenc?.updateConfig(settings);
      if (transport) {
        mode.value = settings.mode ?? "caller";
        address.update(mode.value, settings.address ?? "");
        port.value = settings.port ?? 9000;
        latency.value = settings.latency_ms ?? 125;
        streamId.value = settings.stream_id ?? "";
      }
      const savedCodec = fixedCodec ?? settings.video_codec ?? "h264";
      codec.querySelector('option[value=""]')?.remove();
      codec.value = savedCodec;
      if (codec.selectedIndex === -1) {
        const unavailable = new Option(`Недоступний кодек (${savedCodec})`, "");
        unavailable.disabled = true;
        codec.prepend(unavailable);
        codec.value = "";
      }
      videoMode.value = settings.video_mode ?? "source";
      pixelFormat.value = savedCodec === "h264" ? settings.pixel_format ?? "auto" : "auto";
      jpegxsFormat.value = savedCodec === "jpegxs" ? settings.pixel_format ?? "auto" : "auto";
      for (const { key, initial } of JPEGXS_PARAMETERS) jpegxsFields[key].value = settings.jpegxs?.[key] ?? initial;
      refreshEncoder();
      rateControl.value = settings.rate_control ?? "bitrate";
      refreshProfiles(settings.video_profile ?? "auto");
      bitrate.value = settings.bitrate_kbps ?? 6000;
      muxMode.value = settings.mux_rate_mode ?? "variable";
      muxTarget.value = settings.mux_bitrate_kbps ?? 7000;
      muxReserve.value = settings.mux_reserve_percent ?? DEFAULT_MUX_RESERVE_PERCENT;
      quantizer.value = settings.quantizer ?? 23;
      vbv.value = settings.vbv_buffer_ms ?? 600;
      frames.value = settings.b_frames ?? 0;
      lowLatency.checked = settings.low_latency ?? true;
      refreshRateFields();
      legacyGopFrames = settings.gop_frames;
      gop.value = settings.gop_seconds ?? (legacyGopFrames === undefined ? 1 : "");
      refreshGopHelp();
      preset.value = settings.speed_preset ?? "veryfast";
      drafts = (settings.audio_pairs ?? [defaultPair(0)]).map((pair, index) => ({ ...defaultPair(index), ...pair }));
      renderPairs();
    },
    /** Adapt the audio pair bank to the live producer's sanitized channel count. */
    updateSource(channels) {
      if (channels === channelCount) return;
      channelCount = channels;
      renderPairs();
    },
    /** Refresh the selection of device-specific encoding options. */
    updateCapabilities(snapshot) {
      nvenc?.updateCapabilities(snapshot);
      if (nvenc) refreshMux();
    },
    /** Remove the form and its instance-owned controls. */
    unmount() {
      if (address) address.unmount();
      fields.remove();
    },
  };
}
