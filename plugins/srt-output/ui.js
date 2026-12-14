import { appendField, selectField, srtAddressField } from "/assets/node-fields.js";

const VIDEO_CODECS = [["h264", "H.264 · x264 (програмний)"]];
const VIDEO_MODES = [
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
function numberInput(min, max) {
  const input = document.createElement("input");
  Object.assign(input, { type: "number", min: String(min), max: String(max), step: "1", required: true });
  return input;
}

/** Provide whole-second arrows while accepting an exact fractional interval typed by the operator. */
function gopField(container, readOnly) {
  const row = document.createElement("div");
  row.className = "node-srt-output__gop";
  const input = appendField(row, "Інтервал ключових кадрів, с", numberInput(0.02, 60), { readOnly });
  input.step = "any";
  const buttons = document.createElement("div");
  const help = document.createElement("small");
  help.className = "field-help";
  help.textContent = "Максимальний інтервал. Кількість кадрів розраховується за частотою виходу.";

  /** Move to the next whole second in the requested direction, within the saved setting's bounds. */
  function adjust(direction) {
    const value = input.valueAsNumber;
    const next = Number.isNaN(value) ? 1 : direction > 0 ? Math.floor(value) + 1 : Math.ceil(value) - 1;
    const clamped = Math.min(Number(input.max), Math.max(Number(input.min), next));
    if (value === clamped) return;
    input.valueAsNumber = clamped;
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }

  for (const [direction, icon, label] of [[1, "▴", "Збільшити інтервал"], [-1, "▾", "Зменшити інтервал"]]) {
    const button = document.createElement("button");
    Object.assign(button, { type: "button", textContent: icon, disabled: readOnly });
    button.setAttribute("aria-label", label);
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
  row.append(buttons, help);
  container.append(row);
  return { input, help };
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

/** Add an independently expandable settings section. */
function settingsSection(container, title, open = false) {
  const section = document.createElement("details");
  section.className = "node-srt-output__section";
  section.open = open;
  const summary = document.createElement("summary");
  summary.textContent = title;
  const content = document.createElement("div");
  content.className = "node-srt-output__section-content";
  section.append(summary, content);
  container.append(section);
  return content;
}

/** Mount a self-contained SRT sender form and preserve edits across status updates. */
export function mount(container, { readOnly, request }) {
  const fields = document.createElement("div");
  fields.className = "node-srt-output__fields";
  container.append(fields);
  const transport = settingsSection(fields, "SRT", true);
  const videoSettings = settingsSection(fields, "Відеоенкодер");
  const audio = settingsSection(fields, "Звук");
  const mode = appendField(transport, "Режим SRT", selectField([["caller", "Caller"], ["listener", "Listener"]], "caller"), { readOnly });
  const address = srtAddressField(transport, { readOnly, request, callerLabel: "Адреса приймача" });
  const port = appendField(transport, "UDP-порт", numberInput(1, 65535), { readOnly });
  const latency = appendField(transport, "Затримка SRT, мс", numberInput(20, 5000), { readOnly });
  const streamId = appendField(transport, "Stream ID", document.createElement("input"), { readOnly });
  streamId.maxLength = 512;
  const codec = appendField(videoSettings, "Кодек відео", selectField(VIDEO_CODECS, "h264"), { readOnly });
  codec.required = true;
  const videoMode = appendField(videoSettings, "Режим відео", selectField(VIDEO_MODES, "source"), { readOnly });
  const x264 = document.createElement("fieldset");
  x264.className = "node-srt-output__encoder";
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
  const mux = document.createElement("fieldset");
  mux.className = "node-srt-output__mux";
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
  transport.append(mux);
  const hint = document.createElement("small");
  hint.className = "field-help";
  const pairRows = document.createElement("div");
  pairRows.className = "node-srt-output__audio";
  audio.append(hint, pairRows);
  let drafts = [defaultPair(0)];
  let channelCount = null;
  let dirty = false;
  let legacyGopFrames;

  /** Show the encoder options for the selected codec. */
  function refreshEncoder() {
    x264.hidden = codec.value !== "h264";
    x264.disabled = readOnly || x264.hidden;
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
    if (rateControl.value === "cqp") {
      muxHint.textContent = "Для постійного MPEG-TS виберіть відеорежим з обмеженням бітрейту.";
      muxMode.setCustomValidity(muxHint.textContent);
      return;
    }
    if (!bitrate.validity.valid || !muxReserve.validity.valid || !bitrate.value || !muxReserve.value) return;
    const pairs = drafts.slice(0, pairRows.childElementCount).map(serializePair);
    if (pairs.some((pair) => pair.enabled && (!Number.isInteger(pair.bitrate_kbps)
      || pair.bitrate_kbps < 64 || pair.bitrate_kbps > 384))) return;
    const minimum = minimumMuxRate(Number(bitrate.value), Number(muxReserve.value), pairs);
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
    row.className = "node-srt-output__pair";
    const title = document.createElement("legend");
    title.textContent = `Пара ${index + 1}`;
    row.append(title);
    const route = document.createElement("div");
    route.className = "node-srt-output__route";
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
    if (event.target === mode) address.setMode(mode.value);
    if (event.target === codec) refreshEncoder();
    if (event.target === videoMode && legacyGopFrames !== undefined) {
      legacyGopFrames = undefined;
      if (gop.value === "") gop.value = 1;
    }
    if (event.target === gop || event.target === videoMode) refreshGopHelp();
    if ([videoMode, pixelFormat].includes(event.target)) refreshProfiles();
    if ([profile, rateControl, lowLatency].includes(event.target)) refreshRateFields();
    refreshMux();
  }

  /** Reveal the invalid field before the browser tries to focus it. */
  function revealInvalidField(event) {
    const section = event.target.closest(".node-srt-output__section");
    if (section) section.open = true;
  }

  fields.addEventListener("input", onEdit);
  fields.addEventListener("change", onEdit);
  fields.addEventListener("invalid", revealInvalidField, true);
  return {
    /** Serialize the current node form using the node's versioned settings schema. */
    readSettings() {
      if (!codec.value) {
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
      const settings = { mode: mode.value, address: address.read(), port: Number(port.value),
        latency_ms: Number(latency.value), stream_id: streamId.value, video_codec: codec.value,
        video_mode: videoMode.value, pixel_format: pixelFormat.value, video_profile: profile.value,
        rate_control: rateControl.value, speed_preset: preset.value,
        b_frames: Number(frames.value),
        low_latency: lowLatency.checked, audio_pairs: pairs, mux_rate_mode: muxMode.value };
      if (!gop.checkValidity()) throw new Error(gop.validationMessage);
      if (legacyGopFrames !== undefined && gop.value === "") settings.gop_frames = legacyGopFrames;
      else settings.gop_seconds = gop.valueAsNumber;
      if (rateControl.value !== "cqp") settings.bitrate_kbps = Number(bitrate.value);
      if (!quantizer.parentElement.hidden) settings.quantizer = Number(quantizer.value);
      if (!vbv.parentElement.hidden) settings.vbv_buffer_ms = Number(vbv.value);
      if (muxMode.value !== "variable") settings.mux_reserve_percent = Number(muxReserve.value);
      if (muxMode.value === "manual") settings.mux_bitrate_kbps = Number(muxTarget.value);
      return settings;
    },
    /** Load the persisted configuration before the operator starts editing it. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      mode.value = settings.mode ?? "caller";
      address.update(mode.value, settings.address ?? "");
      port.value = settings.port ?? 9000;
      latency.value = settings.latency_ms ?? 125;
      streamId.value = settings.stream_id ?? "";
      const savedCodec = settings.video_codec ?? "h264";
      codec.querySelector('option[value=""]')?.remove();
      codec.value = savedCodec;
      if (codec.selectedIndex === -1) {
        const unavailable = new Option(`Недоступний кодек (${savedCodec})`, "");
        unavailable.disabled = true;
        codec.prepend(unavailable);
        codec.value = "";
      }
      refreshEncoder();
      videoMode.value = settings.video_mode ?? "source";
      pixelFormat.value = settings.pixel_format ?? "auto";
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
    /** Keep this software phase independent of hardware inventory updates. */
    updateCapabilities() {},
    /** Remove the form and its instance-owned controls. */
    unmount() {
      address.unmount();
      fields.remove();
    },
  };
}
