import { appendField, selectField } from "/assets/node-fields.js";

const VIDEO_MODES = [
  ["source", "Як у джерела"], ["720p50", "720p50"], ["720p5994", "720p59.94"], ["720p60", "720p60"],
  ["1080i50", "1080i50"], ["1080i5994", "1080i59.94"], ["1080i60", "1080i60"],
  ["1080p2398", "1080p23.98"], ["1080p24", "1080p24"], ["1080p25", "1080p25"],
  ["1080p2997", "1080p29.97"], ["1080p30", "1080p30"], ["1080p50", "1080p50"],
  ["1080p5994", "1080p59.94"], ["1080p60", "1080p60"], ["2160p25", "2160p25"],
  ["2160p50", "2160p50"], ["2160p5994", "2160p59.94"], ["2160p60", "2160p60"],
];
const PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow", "placebo"];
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

/** Mount a self-contained SRT sender form and preserve edits across status updates. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-srt-output__fields";
  container.append(fields);
  const mode = appendField(fields, "Режим SRT", selectField([["caller", "Caller"], ["listener", "Listener"]], "caller"), { readOnly });
  const address = appendField(fields, "Адреса", document.createElement("input"), { readOnly,
    help: "Caller використовує адресу приймача. Listener відкриває UDP-порт на локальній адресі." });
  Object.assign(address, { required: true, maxLength: 253 });
  const port = appendField(fields, "UDP-порт", numberInput(1, 65535), { readOnly });
  const latency = appendField(fields, "Затримка SRT, мс", numberInput(20, 5000), { readOnly });
  const streamId = appendField(fields, "Stream ID", document.createElement("input"), { readOnly });
  streamId.maxLength = 512;
  const codec = appendField(fields, "Відеокодек", selectField([["h264", "H.264 · x264"], ["h265", "H.265 · x265"]], "h264"), { readOnly });
  const videoMode = appendField(fields, "Режим відео", selectField(VIDEO_MODES, "source"), { readOnly,
    help: "Для H.265 з інтерлейсним джерелом виберіть прогресивний режим." });
  const bitrate = appendField(fields, "Бітрейт відео, кбіт/с", numberInput(100, 100000), { readOnly });
  const gop = appendField(fields, "Інтервал ключових кадрів", numberInput(1, 600), { readOnly });
  const preset = appendField(fields, "Швидкість енкодера", selectField(PRESETS.map((value) => [value, value]), "veryfast"), { readOnly });
  const audio = document.createElement("div");
  audio.className = "node-srt-output__audio";
  const audioTitle = document.createElement("strong");
  audioTitle.textContent = "Аудіопари";
  const hint = document.createElement("small");
  hint.className = "field-help";
  const pairRows = document.createElement("div");
  pairRows.className = "node-srt-output__audio";
  audio.append(audioTitle, hint, pairRows);
  fields.append(audio);
  let drafts = [defaultPair(0)];
  let channelCount = null;
  let dirty = false;

  /** Keep the mode selection valid for the chosen software encoder. */
  function refreshVideoModes(value = videoMode.value) {
    const modes = VIDEO_MODES.filter(([key]) => codec.value === "h264" || !key.includes("i"));
    videoMode.replaceChildren(...modes.map(([key, label]) => new Option(label, key)));
    videoMode.value = modes.some(([key]) => key === value) ? value : "source";
  }

  /** Keep separate drafts for the advertised rows, including temporarily hidden ones. */
  function renderPairs() {
    const count = channelCount === null ? drafts.length : Math.max(1, Math.min(MAX_PAIRS, Math.ceil(channelCount / 2)));
    hint.textContent = channelCount === null ? "Кількість каналів з’явиться після запуску джерела."
      : channelCount === 0 ? "Джерело не має аудіо. Перша пара передаватиме тишу."
        : `Каналів у джерелі: ${channelCount}${channelCount > MAX_PAIRS * 2 ? ` · доступні перші ${MAX_PAIRS * 2}` : ""}`;
    while (drafts.length < count) drafts.push(defaultPair(drafts.length));
    pairRows.replaceChildren(...drafts.slice(0, count).map(mountPair));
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

  /** Preserve settings edits and update the codec-dependent video choices. */
  function onEdit(event) {
    dirty = true;
    if (event.target === codec) refreshVideoModes();
  }

  fields.addEventListener("input", onEdit);
  fields.addEventListener("change", onEdit);
  return {
    /** Serialize the current node form using the node's versioned settings schema. */
    readSettings() {
      const pairs = drafts.slice(0, pairRows.childElementCount).map(serializePair);
      if (pairs.some((pair) => pair.enabled && pair.codec === "mp2" && !MP2_BITRATES.includes(pair.bitrate_kbps))) {
        throw new Error(`Доступні бітрейти MPEG-1 Layer II: ${MP2_BITRATES.join(", ")} кбіт/с.`);
      }
      return { mode: mode.value, address: address.value.trim(), port: Number(port.value),
        latency_ms: Number(latency.value), stream_id: streamId.value, video_codec: codec.value,
        video_mode: videoMode.value, bitrate_kbps: Number(bitrate.value), gop_frames: Number(gop.value),
        speed_preset: preset.value, audio_pairs: pairs };
    },
    /** Load the persisted configuration before the operator starts editing it. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      mode.value = settings.mode ?? "caller";
      address.value = settings.address ?? "";
      port.value = settings.port ?? 9000;
      latency.value = settings.latency_ms ?? 125;
      streamId.value = settings.stream_id ?? "";
      codec.value = settings.video_codec ?? "h264";
      refreshVideoModes(settings.video_mode ?? "source");
      bitrate.value = settings.bitrate_kbps ?? 6000;
      gop.value = settings.gop_frames ?? 50;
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
    unmount() { fields.remove(); },
  };
}
