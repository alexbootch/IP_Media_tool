import { appendField, selectField } from "/assets/node-fields.js";

const profiles = [
  ["ebu-r128", "EBU R128 · −23 LUFS"], ["atsc-a85", "ATSC A/85 · −24 LKFS"],
  ["aes-streaming", "AES · потокова доставка · −18 LUFS"], ["custom", "Власні межі"],
];
const scenes = [["general", "Загальний"], ["talk", "Ток-шоу"], ["concert", "Концерт"], ["sports", "Спорт"]];
const measures = [
  ["momentary", "Поточна · 400 мс"], ["short", "Короткочасна · 3 с"], ["integrated", "Інтегральна"],
  ["range", "Діапазон LRA"], ["true_peak", "Максимум True Peak"],
];

/** Build a labelled native input with explicit numeric limits. */
function numberInput(min, max, step) {
  const input = document.createElement("input");
  Object.assign(input, { type: "number", min: String(min), max: String(max), step: String(step), required: true });
  return input;
}

/** Mount the technical reference, scene display and source-channel settings. */
export function mount(container, { readOnly }) {
  const form = document.createElement("div");
  form.className = "node-loudness-meter__fields";
  const profile = appendField(form, "Профіль гучності", selectField(profiles, "ebu-r128"), { readOnly });
  const scene = appendField(form, "Сцена", selectField(scenes, "general"), { readOnly,
    help: "Задає довжину історії та поріг попередження." });
  const pair = appendField(form, "Стереопара", selectField([], ""), { readOnly,
    help: "Під’єднай джерело з двома або більше аудіоканалами." });
  const pairHint = pair.parentElement.querySelector(".field-help");
  let sourceChannels = null;
  const target = appendField(form, "Ціль, LUFS", numberInput(-40, -8, 0.1), { readOnly });
  const limit = appendField(form, "Межа, dBTP", numberInput(-12, 0, 0.1), { readOnly });

  /** Enable manual thresholds for the custom reference profile. */
  function applyProfile() {
    const standard = { "ebu-r128": [-23, -1], "atsc-a85": [-24, -2], "aes-streaming": [-18, -1] }[profile.value];
    if (standard) [target.value, limit.value] = standard;
    target.disabled = limit.disabled = readOnly || Boolean(standard);
  }

  /** Show complete pairs from the connected contract and preserve a saved choice across disconnects. */
  function updatePairs(selected) {
    const confirmed = Number.isInteger(sourceChannels);
    const count = confirmed ? Math.min(32, Math.floor(sourceChannels / 2)) : 1;
    const options = Array.from({ length: count }, (_, index) =>
      new Option(`${index * 2 + 1}–${index * 2 + 2}`, String(index + 1)));
    if (selected > count) {
      options.push(new Option(`${selected * 2 - 1}–${selected * 2} · збережено`, String(selected)));
    }
    pair.replaceChildren(...options);
    pair.value = String(selected);
    pair.disabled = readOnly || options.length < 2;
    pairHint.textContent = !confirmed ? "Інші пари з’являться, коли джерело опублікує звук."
      : count === 0 ? "Джерело має містити щонайменше два аудіоканали."
      : selected > count ? "Збережена пара зараз відсутня в джерелі." : "";
    pairHint.hidden = !pairHint.textContent;
  }
  profile.addEventListener("change", applyProfile);
  /** Clear the saved-pair hint when the operator chooses an available pair. */
  function changePair() { updatePairs(Number(pair.value) || 1); }
  pair.addEventListener("change", changePair);
  container.append(form);
  return {
    /** Return only persistent configuration fields declared by this module. */
    readSettings() {
      if (![target, limit].every((input) => input.validity.valid)) throw new Error("Перевір межі вимірювання.");
      return { profile: profile.value, scene: scene.value, audio_pair: Number(pair.value) || 1,
        ...(profile.value === "custom" ? { target_lufs: target.valueAsNumber, true_peak_limit: limit.valueAsNumber } : {}) };
    },
    /** Restore saved values and refresh the control states for the selected profile. */
    updateConfig(config) {
      const settings = config?.settings ?? {};
      profile.value = settings.profile ?? "ebu-r128";
      scene.value = settings.scene ?? "general";
      updatePairs(settings.audio_pair ?? Math.ceil((settings.first_channel ?? 1) / 2));
      target.value = settings.target_lufs ?? -23;
      limit.value = settings.true_peak_limit ?? -1;
      applyProfile();
    },
    /** Refresh the list when the upstream worker publishes its channel count. */
    updateSource(channels) {
      if (sourceChannels === channels) return;
      sourceChannels = channels;
      updatePairs(Number(pair.value) || 1);
    },
    /** The analyzer uses software measurements regardless of hardware inventory. */
    updateCapabilities() {},
    /** Remove only the form owned by this node. */
    unmount() { form.remove(); },
  };
}

/** Build a DOM element with safe text content. */
function element(tag, label = "", className = "") {
  const item = document.createElement(tag);
  item.textContent = label;
  if (className) item.className = `node-loudness-meter__${className}`;
  return item;
}

/** Format a finite reading and leave missing measurements explicit. */
function number(value) {
  return Number.isFinite(value) ? value.toFixed(1).replace(".", ",") : "—";
}

/** Create a row of labelled native peak gauges with stable channel ordering. */
function peakMeters(host, showScale = false) {
  const row = element("div", "", "peaks");
  const scale = showScale ? element("div", "", "peak-scale") : null;
  if (scale) {
    scale.setAttribute("aria-hidden", "true");
    for (const tick of [0, -12, -24, -36, -48, -60]) scale.append(element("span", String(tick)));
  }
  let labels = "";
  let meters = [];
  host.append(row);
  return {
    /** Apply live sample peaks and mark channel-level true-peak limit violations. */
    update(data) {
      if (labels !== data.channels.join(" ")) {
        labels = data.channels.join(" ");
        meters = data.channels.map((name) => {
          const column = element("div", "", "peak");
          const gauge = element("div", "", "peak-gauge");
          const fill = element("span", "", "peak-fill");
          gauge.setAttribute("role", "meter");
          gauge.setAttribute("aria-valuemin", "-60");
          gauge.setAttribute("aria-valuemax", "0");
          gauge.setAttribute("aria-valuenow", "-60");
          gauge.setAttribute("aria-label", `Пік ${name}, dBFS`);
          gauge.append(fill);
          const reading = element("small", "—", "peak-value");
          column.append(gauge, element("span", name), reading);
          return { column, gauge, fill, reading, level: 0 };
        });
        row.replaceChildren(...(scale ? [scale] : []), ...meters.map(({ column }) => column));
      }
      meters.forEach((meter, index) => {
        const { column, gauge, fill, reading } = meter;
        const value = data.values.peaks?.[index];
        const db = Number.isFinite(value) ? Math.min(0, Math.max(-60, value)) : -60;
        const level = (db + 60) / 60;
        gauge.classList.toggle("is-rising", level >= meter.level);
        fill.style.setProperty("--level", level);
        meter.level = level;
        gauge.setAttribute("aria-valuenow", String(db));
        gauge.setAttribute("aria-valuetext", Number.isFinite(value) ? `${number(value)} dBFS` : "Немає піка");
        reading.textContent = number(value);
        column.classList.toggle("is-clip", (data.values.true_peaks?.[index] ?? -Infinity) > data.limit);
        gauge.title = `${number(value)} dBFS · TP max ${number(data.values.true_peaks?.[index])} dBTP`;
      });
    },
    /** Remove stale levels when the meter is unavailable. */
    clear() { labels = ""; meters = []; row.replaceChildren(); },
  };
}

/** Poll without overlapping replies, and cancel requests when a view closes. */
function polling(tick, interval) {
  let running = false;
  let timer;
  let request;
  /** Read one snapshot and plan the next only if this request is still current. */
  async function next() {
    const current = request = new AbortController();
    try {
      await tick(current.signal);
    } finally {
      if (running && request === current) timer = setTimeout(next, interval);
    }
  }
  return {
    /** Switch polling on only while the view needs live data. */
    setEnabled(enabled) {
      if (running === enabled) return;
      running = enabled;
      if (enabled) void next();
      else { clearTimeout(timer); request?.abort(); }
    },
  };
}

/** Show the selected group's readings on the graph without embedding video there. */
export function mountCard(container, { config, request }) {
  const root = element("div", "", "card");
  const current = element("strong", "—", "card-current");
  const integrated = element("span", "I —", "card-integrated");
  const link = element("a", "Відкрити радар", "card-link");
  link.href = `/node-view/${encodeURIComponent(config.id)}`;
  link.target = "_blank";
  link.rel = "noopener";
  const header = element("div", "", "card-head");
  header.append(current, integrated, link);
  root.append(header);
  const peaks = peakMeters(root);
  container.append(root);
  let active = false;
  let visible = true;

  /** Mark unavailable readings without hiding the link to the detail view. */
  function clear() { current.textContent = "—"; integrated.textContent = "I —"; peaks.clear(); }

  const poll = polling(async (signal) => {
    try {
      const data = await request(`/api/nodes/${encodeURIComponent(config.id)}/detail`, { signal });
      if (signal.aborted) return;
      current.textContent = `${number(data.values.momentary)} ${data.unit}`;
      integrated.textContent = `I ${number(data.values.integrated)}`;
      peaks.update(data);
    } catch {
      if (!signal.aborted) clear();
    }
  }, 150);
  return {
    /** Stop requests when this graph card has no running worker. */
    updateStatus(status) {
      active = Boolean(status);
      poll.setEnabled(active && visible);
      if (!active) clear();
    },
    /** Suspend graph monitoring when the workspace is hidden. */
    updateVisibility(value) { visible = value; poll.setEnabled(active && visible); },
    /** Release the timer and its in-flight request. */
    unmount() { poll.setEnabled(false); root.remove(); },
  };
}

/** Draw short-term history clockwise, with the reference level on its own ring. */
function paintRadar(canvas, data, history) {
  const ratio = window.devicePixelRatio || 1;
  const size = Math.round(Math.min(canvas.clientWidth, canvas.clientHeight) * ratio);
  if (size <= 0) return;
  if (canvas.width !== size || canvas.height !== size) canvas.width = canvas.height = size;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.clearRect(0, 0, size, size);
  const center = size / 2;
  const outer = size * 0.40;
  const inner = size * 0.13;
  const floor = -36;
  const ceiling = 12;
  const tau = Math.PI * 2;
  const target = data?.target ?? -23;
  const horizon = data?.horizon ?? 60;
  const radius = (delta) => inner + (outer - inner) * Math.max(0, Math.min(1, (delta - floor) / (ceiling - floor)));

  for (const mark of [-36, -24, -12, 0, 12]) {
    ctx.beginPath();
    ctx.arc(center, center, radius(mark), 0, tau);
    ctx.strokeStyle = mark === 0 ? "#87cec1" : "#354657";
    ctx.lineWidth = (mark === 0 ? 1.5 : 1) * ratio;
    ctx.stroke();
  }
  const now = data?.values.seconds ?? 0;
  const interval = data?.interval ?? 0.1;
  for (const [, time, value] of history) {
    if (!Number.isFinite(value) || time < now - horizon) continue;
    const end = (time % horizon) * tau / horizon - Math.PI / 2;
    const start = end - interval * tau / horizon - 0.35 / outer;
    const delta = value - target;
    ctx.beginPath();
    ctx.arc(center, center, radius(delta), start, end);
    ctx.arc(center, center, inner, end, start, true);
    ctx.closePath();
    ctx.fillStyle = delta > data.warning ? "#f0bd6a" : delta < -data.warning ? "#557caa" : "#56c9b4";
    ctx.fill();
  }
  const head = (now % horizon) * tau / horizon - Math.PI / 2;
  ctx.beginPath();
  ctx.moveTo(center + inner * Math.cos(head), center + inner * Math.sin(head));
  ctx.lineTo(center + (outer + 5 * ratio) * Math.cos(head), center + (outer + 5 * ratio) * Math.sin(head));
  ctx.strokeStyle = "#f1f7ff";
  ctx.lineWidth = ratio;
  ctx.stroke();
  ctx.font = `${11 * ratio}px system-ui`;
  for (const mark of [-36, -24, -12, 0, 12]) {
    ctx.fillStyle = mark === 0 ? "#b7eee4" : "#aebfce";
    ctx.fillText(String(Math.round((target + mark) * 10) / 10), center + 6 * ratio, center - radius(mark) - 3 * ratio);
  }
  ctx.fillStyle = "#b5c5d4";
  ctx.textAlign = "center";
  ctx.fillText(`${horizon} с`, center, center + 4 * ratio);
  ctx.textAlign = "start";
}

/** Mount the standalone live meter and a selectable existing same-origin WebRTC player. */
export async function mountDetail(container, { config, catalog, canManage, request }) {
  const base = `/api/nodes/${encodeURIComponent(config.id)}/detail`;
  const root = element("div", "", "detail");
  const header = element("header", "", "top");
  const title = element("h1", config.name);
  const status = element("span", "Очікує сигнал", "status");
  status.setAttribute("role", "status");
  const reset = element("button", "Скинути", "reset");
  reset.type = "button";
  reset.classList.add("button", "subtle");
  reset.hidden = !canManage;
  reset.disabled = true;
  header.append(title, status, reset);

  const panel = element("section", "", "panel");
  const chart = element("div", "", "chart");
  const canvas = document.createElement("canvas");
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", "Радар короткочасної гучності за останній період");
  chart.append(canvas);
  const summary = element("div", "", "summary");
  const source = element("p", "", "reference");
  source.hidden = true;
  const reference = element("p", "", "reference");
  const readings = element("dl", "", "readings");
  const values = new Map();
  for (const [id, label] of measures) {
    const figure = element("dd", "—");
    readings.append(element("dt", label), figure);
    values.set(id, figure);
  }
  const peakTitle = element("p", "Піки каналів · dBFS", "peak-title");
  summary.append(source, reference, readings, peakTitle);
  const peaks = peakMeters(summary, true);
  panel.append(chart, summary);

  const player = element("section", "", "player");
  const picker = selectField([["", "Без відео"]], "");
  const playerLabel = appendField(player, "WebRTC", picker);
  const videoHost = element("div", "", "video");
  player.append(videoHost);
  root.append(header, panel, player);
  container.append(root);
  let data = null;
  let history = [];
  let after = 0;
  let measurement = "";
  let resetting = false;
  const viewKey = `ipm.loudness.video.${config.id}`;

  /** Redraw only the existing canvas when its panel changes size. */
  function redraw() { paintRadar(canvas, data, history); }

  const resize = new ResizeObserver(redraw);
  resize.observe(chart);

  /** Present a new sample and retain only the configured time window. */
  function update(sample) {
    if (sample.measurement !== measurement) {
      measurement = sample.measurement;
      history = [];
      after = 0;
    }
    history.push(...sample.history.filter(([sequence]) => sequence > after));
    history = history.filter(([, seconds]) => seconds >= (sample.values.seconds ?? 0) - sample.horizon);
    if (history.length) after = history.at(-1)[0];
    data = sample;
    const unit = sample.unit;
    const truePeaks = (sample.values.true_peaks ?? []).filter(Number.isFinite);
    const truePeak = truePeaks.length ? Math.max(...truePeaks) : null;
    for (const [key, item] of values) {
      const value = key === "true_peak" ? truePeak : sample.values[key];
      const suffix = key === "true_peak" ? "dBTP" : key === "range" ? "LU" : unit;
      item.textContent = Number.isFinite(value) ? `${number(value)} ${suffix}` : "—";
      item.classList.toggle("is-clip", key === "true_peak" && Number.isFinite(value) && value > sample.limit);
    }
    reference.textContent = `Ціль ${number(sample.target)} ${unit} · межа ${number(sample.limit)} dBTP`;
    peaks.update(sample);
    status.textContent = "Наживо";
    reset.disabled = resetting;
    redraw();
  }

  const poll = polling(async (signal) => {
    try {
      const sample = await request(`${base}?history=true&after=${after}`, { signal });
      if (!signal.aborted && !resetting) update(sample);
    } catch (error) {
      if (signal.aborted) return;
      status.textContent = error.message;
      reset.disabled = true;
      for (const item of values.values()) item.textContent = "—";
      peaks.clear();
    }
  }, 100);

  /** Reset the shared programme measurement without reloading either browser view. */
  async function resetMeasurement() {
    resetting = reset.disabled = true;
    poll.setEnabled(false);
    try {
      update(await request(`${base}/reset`, { method: "POST", body: {} }));
    } catch (error) {
      status.textContent = error.message;
    } finally {
      resetting = false;
      poll.setEnabled(!document.hidden);
    }
  }
  reset.addEventListener("click", resetMeasurement);

  /** Embed the public viewer of an existing registered WebRTC source. */
  function selectVideo() {
    videoHost.replaceChildren();
    if (playerLabel.value) {
      const frame = document.createElement("iframe");
      frame.title = "Трансляція WebRTC";
      frame.src = `/watch/${encodeURIComponent(playerLabel.value)}?embed=1`;
      frame.allowFullscreen = true;
      videoHost.append(frame);
    }
    try { localStorage.setItem(viewKey, playerLabel.value); } catch { /* Optional preference. */ }
  }
  picker.addEventListener("change", selectVideo);

  /** Pause HTTP updates for hidden pages and preserve the shared measurement on the worker. */
  function visibility() { poll.setEnabled(!document.hidden && !resetting); }
  document.addEventListener("visibilitychange", visibility);
  window.addEventListener("pagehide", () => poll.setEnabled(false));
  window.addEventListener("pageshow", visibility);
  visibility();

  try {
    const graph = await request("/api/nodes");
    const upstream = graph.nodes.find((node) => node.id === config.connections.in?.source_node_id);
    if (upstream) {
      source.textContent = `Звук · ${upstream.name}`;
      source.hidden = false;
    }
    const webRtcTypes = new Set(catalog.modules.filter((item) => item.worker.sockets?.["webrtc-signalling"]).map((item) => item.type));
    for (const node of graph.nodes.filter((item) => webRtcTypes.has(item.type))) picker.add(new Option(node.name, node.id));
    try { picker.value = localStorage.getItem(viewKey) ?? ""; } catch { /* Optional preference. */ }
    if (picker.selectedIndex < 0) picker.selectedIndex = 0;
    selectVideo();
  } catch {
    picker.disabled = true;
  }
}
