import { appendField, selectField } from "/assets/node-fields.js";

/** Replace options while preserving the module's current value. */
function setOptions(select, options, value) {
  select.replaceChildren(...options.map(([key, label]) => new Option(label, key)));
  select.value = value;
}

const UNGROUPED_BOARD = "unresolved";
const PORT_USAGE = {
  active: ["🔴", "Використовується"],
  assigned: ["🟡", "Призначено іншій ноді"],
  free: ["🟢", "Вільний"],
};

/** Keep the saved port and draft independent of inventory and usage updates. */
function settingsController(container, fields, { board, port, hint, direction, nodeId, request, readSettings, applySettings, onPortChange }) {
  let dirty = false;
  let capabilities;
  let usage = null;
  let portIds = "";
  let usageTimer;
  let usageRequest;

  /** Return identified connectors usable in this direction from the cached board inventory. */
  function availablePorts() {
    return (capabilities?.ports ?? []).filter((entry) =>
      entry.identity_status === "persistent" && entry[`has_${direction}`]);
  }

  /** Rebuild both selectors without substituting an unavailable saved connector. */
  function refreshChoices(currentId = port.value) {
    const ports = availablePorts();
    const boardIds = new Set(ports.map((entry) => entry.board_id ?? UNGROUPED_BOARD));
    const boards = capabilities?.boards ?? [];
    const choices = boards.flatMap((entry, index) => boardIds.has(entry.board_id)
      ? [[entry.board_id, boards.length > 1 ? `${entry.model_name} №${index + 1}` : entry.model_name]] : []);
    if (boardIds.has(UNGROUPED_BOARD)) choices.push([UNGROUPED_BOARD, "Плата не визначена"]);
    const knownPort = ports.find((entry) => entry.persistent_id === currentId);
    const selectedBoard = knownPort ? knownPort.board_id ?? UNGROUPED_BOARD
      : boardIds.has(board.value) ? board.value : !currentId && choices.length === 1 ? choices[0][0] : "";
    const prompt = capabilities === undefined || capabilities?.query_running ? "Завантаження плат…"
      : choices.length ? "Оберіть плату DeckLink" : "Плати DeckLink недоступні";
    setOptions(board, [["", prompt], ...choices], selectedBoard);

    const connectorOptions = ports.filter((entry) => (entry.board_id ?? UNGROUPED_BOARD) === selectedBoard)
      .map((entry) => {
        const id = entry.persistent_id;
        const [icon] = PORT_USAGE[usage?.[id]] ?? [];
        return [id, `${icon ? `${icon} ` : ""}${entry.display_name || entry.model_name} (${id})`];
      });
    if (currentId && !knownPort) connectorOptions.push([currentId, `Збережений ID ${currentId}`]);
    const connectorPrompt = selectedBoard ? "Оберіть роз’єм DeckLink" : "Спочатку оберіть плату DeckLink";
    setOptions(port, [["", connectorPrompt], ...connectorOptions], currentId);
    refreshUsageHint();
  }

  /** Explain the selected connector's status even when the browser styles native options. */
  function refreshUsageHint() {
    const state = usage?.[port.value];
    hint.dataset.portUsage = state ?? "";
    hint.textContent = !port.value ? "" : PORT_USAGE[state]?.[1] ??
      (availablePorts().some((entry) => entry.persistent_id === port.value)
        ? "Статус використання недоступний" : "Роз’єм відсутній у кеші");
    hint.hidden = !hint.textContent;
  }

  /** Reuse the runtime's usage cache while this settings form remains open. */
  async function pollUsage() {
    const active = new AbortController();
    usageRequest = active;
    const query = new URLSearchParams({ node_id: nodeId, port_ids: portIds });
    const result = await request(`/api/hardware/decklink-port-usage?${query}`, {
      signal: AbortSignal.any([active.signal, AbortSignal.timeout(3000)]),
    }).catch(() => null);
    if (active.signal.aborted) return;
    const next = result?.ports ?? null;
    if (JSON.stringify(next) !== JSON.stringify(usage)) {
      usage = next;
      refreshChoices();
    }
    usageTimer = setTimeout(pollUsage, 1500);
  }

  /** Preserve edited values if the control plane publishes another snapshot. */
  function markDirty() {
    dirty = true;
  }

  /** Leave the connector unselected when the operator switches boards. */
  function changeBoard() {
    refreshChoices("");
    onPortChange?.();
  }

  /** Update the selected status and any mode choices dependent on this connector. */
  function changePort() {
    refreshUsageHint();
    onPortChange?.();
  }

  fields.addEventListener("change", markDirty);
  fields.addEventListener("input", markDirty);
  board.addEventListener("change", changeBoard);
  port.addEventListener("change", changePort);
  return {
    readSettings,
    /** Apply a config snapshot only while the form is untouched. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      refreshChoices(settings.persistent_id ?? "");
      applySettings(settings);
    },
    /** Refresh the board inventory and subscribe to usage for its persistent connectors. */
    updateCapabilities(snapshot) {
      capabilities = snapshot;
      const nextIds = availablePorts().map((entry) => entry.persistent_id).join(",");
      if (nextIds !== portIds) {
        portIds = nextIds;
        usage = null;
        usageRequest?.abort();
        clearTimeout(usageTimer);
        if (portIds) void pollUsage();
      }
      refreshChoices();
    },
    /** Stop reading usage as soon as this form is closed. */
    unmount() {
      usageRequest?.abort();
      clearTimeout(usageTimer);
      board.removeEventListener("change", changeBoard);
      port.removeEventListener("change", changePort);
      fields.removeEventListener("change", markDirty);
      fields.removeEventListener("input", markDirty);
      container.replaceChildren();
    },
  };
}

const DECKLINK_PROFILES = [
  ["default", "default — зберегти поточний профіль"],
  ["one-sub-device-full", "one-sub-device-full — 1, Full-Duplex"],
  ["one-sub-device-half", "one-sub-device-half — 1, Half-Duplex"],
  ["two-sub-devices-full", "two-sub-devices-full — 2, Full-Duplex"],
  ["two-sub-devices-half", "two-sub-devices-half — 2, Half-Duplex"],
  ["four-sub-devices-half", "four-sub-devices-half — 4, Half-Duplex"],
];

/** Select the exact driver profile to apply when starting this SDI node. */
function deckLinkProfileField(container, readOnly, defaultProfile) {
  return appendField(container, "Профіль DeckLink", selectField(DECKLINK_PROFILES, defaultProfile), {
    readOnly, help: "Застосовується під час запуску. Підтримка профілю залежить від плати.",
  });
}

/** Keep one expandable, on-demand MJPEG stream and its channel peaks in the card. */
function mountPreview(container, { nodeId, request, viewState, imageAlt }) {
  const panel = document.createElement("details");
  panel.className = "node-sdi-input__preview-panel";
  panel.open = Boolean(viewState.previewOpen);
  const summary = document.createElement("summary");
  summary.textContent = "Прев’ю";
  const frame = document.createElement("div");
  frame.className = "node-sdi-input__preview-frame";
  const image = document.createElement("img");
  image.alt = imageAlt;
  image.hidden = true;
  const status = document.createElement("span");
  status.textContent = "Очікує сигнал";
  status.setAttribute("role", "status");
  frame.append(image, status);
  const meters = document.createElement("div");
  meters.className = "node-sdi-input__preview-meters";
  meters.setAttribute("aria-label", "Пікові рівні аудіоканалів");
  meters.hidden = true;
  panel.append(summary, frame, meters);
  container.append(panel);
  const base = `/api/nodes/${nodeId}`;
  let active = null;
  let timer;
  let visible = false;
  let imageFailed = false;
  let bars = [];

  /** Reuse the existing bars while a generation has the same channel count. */
  function paintMeters(peaks) {
    if (bars.length !== peaks.length) {
      meters.classList.toggle("node-sdi-input__preview-meters--wrap", peaks.length > 16);
      meters.replaceChildren();
      bars = peaks.map((_, index) => {
        const meter = document.createElement("div");
        meter.className = "node-sdi-input__preview-meter";
        meter.setAttribute("role", "meter");
        meter.setAttribute("aria-label", `Канал ${index + 1}`);
        meter.setAttribute("aria-valuemin", "-60");
        meter.setAttribute("aria-valuemax", "0");
        const fill = document.createElement("i");
        const label = document.createElement("small");
        label.textContent = String(index + 1);
        meter.append(fill, label);
        meters.append(meter);
        return { meter, fill };
      });
    }
    meters.hidden = !peaks.length;
    peaks.forEach((peak, index) => {
      const { meter, fill } = bars[index];
      meter.setAttribute("aria-valuenow", String(peak));
      meter.title = `Канал ${index + 1}: ${peak.toFixed(1)} dBFS`;
      fill.style.height = `${(peak + 60) / 60 * 100}%`;
      fill.dataset.level = peak >= -6 ? "high" : peak >= -18 ? "mid" : "normal";
    });
  }

  /** Reveal live video only while the published SHM generation is delivering frames. */
  function paintStatus(state) {
    const running = state === "running" && !imageFailed;
    image.hidden = !running;
    status.hidden = running;
    const message = imageFailed || state === "unavailable" ? "Прев’ю недоступне" : "Очікує сигнал";
    if (status.textContent !== message) status.textContent = message;
  }

  /** Poll only the currently expanded panel, with no overlapping meter requests. */
  async function poll(viewer) {
    try {
      const data = await request(`${base}/preview-levels?viewer=${viewer.id}`, {
        signal: AbortSignal.any([viewer.controller.signal, AbortSignal.timeout(1500)]),
      });
      if (viewer !== active) return;
      const peaks = Array.isArray(data.peaks) ? data.peaks.filter(Number.isFinite) : [];
      paintMeters(peaks);
      paintStatus(data.state);
    } catch {
      if (viewer === active) {
        paintMeters([]);
        paintStatus("unavailable");
      }
    } finally {
      if (viewer === active) timer = setTimeout(() => { void poll(viewer); }, 200);
    }
  }

  /** Stop this subscription even if removing the image leaves its socket open. */
  function stop() {
    if (!active) return;
    const viewer = active;
    active = null;
    viewer.controller.abort();
    clearTimeout(timer);
    image.removeAttribute("src");
    paintMeters([]);
    void request(`${base}/preview-stop?viewer=${viewer.id}`, {
      method: "POST", redirect: false, keepalive: true,
    }).catch(() => {});
  }

  /** Start a fresh MJPEG connection only when the panel is expanded and visible. */
  function reconcile() {
    if (!panel.open || !visible) {
      stop();
    } else if (!active) {
      const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
      active = { id, controller: new AbortController() };
      imageFailed = false;
      paintStatus("waiting");
      image.src = `${base}/preview.mjpg?viewer=${id}`;
      void poll(active);
    }
  }

  /** Preserve expansion across card updates without persisting it in the node config. */
  function toggle() {
    viewState.previewOpen = panel.open;
    reconcile();
  }

  /** A closed stream or an admission limit can be retried by reopening the panel. */
  function onImageError() {
    if (!active || !panel.open) return;
    stop();
    imageFailed = true;
    paintStatus("unavailable");
  }

  /** Let overflowing meters scroll without zooming the graph underneath. */
  function onMeterWheel(event) {
    if (meters.scrollHeight > meters.clientHeight) event.stopPropagation();
  }

  panel.addEventListener("toggle", toggle);
  image.addEventListener("error", onImageError);
  meters.addEventListener("wheel", onMeterWheel, { passive: true });
  return {
    /** Pause network and SHM work when the workspace or tab is hidden. */
    updateVisibility(show) {
      visible = show;
      reconcile();
    },
    /** Close every request before discarding the card. */
    unmount() {
      stop();
      panel.removeEventListener("toggle", toggle);
      image.removeEventListener("error", onImageError);
      meters.removeEventListener("wheel", onMeterWheel);
      panel.remove();
    },
  };
}

/** Mount only the live SDI preview and per-channel meters on the card. */
export function mountCard(container, { config, request, viewState }) {
  return mountPreview(container, { nodeId: config.id, request, viewState, imageAlt: "Відеопрев’ю SDI" });
}

/** Build one SDI capture form and return its settings collector. */
export function mount(container, { readOnly, nodeId, request, manifest }) {
  const fields = document.createElement("div");
  fields.className = "node-sdi-input__fields";
  container.append(fields);
  const board = appendField(fields, "Плата DeckLink", document.createElement("select"), { readOnly });
  const port = appendField(fields, "Роз’єм DeckLink", document.createElement("select"), { readOnly });
  port.required = true;
  const hint = document.createElement("small");
  hint.className = "field-help";
  port.parentElement.append(hint);
  const defaultProfile = manifest.resource_bindings.find(({ provider }) => provider === "decklink")?.profile?.default;
  const profile = deckLinkProfileField(fields, readOnly, defaultProfile);
  const channels = appendField(fields, "Вбудовані аудіоканали",
    selectField([["", "Оберіть кількість каналів"], ["2", "2"], ["8", "8"], ["16", "16"]], ""),
    { readOnly, help: "Вкажи кількість каналів генератора чи джерела SDI." });
  channels.required = true;
  const format = appendField(fields, "Формат захоплення PCM",
    selectField([["S32LE", "S32LE"], ["S16LE", "S16LE"]], "S32LE"),
    { readOnly, help: "У SHM кожен канал публікується окремо у форматі F32LE, 48 кГц." });
  let measureAv;

  /** Read the current form without writing the config or changing worker state. */
  function readSettings() {
    return { persistent_id: port.value, profile: profile.value, audio_channels: Number(channels.value),
      audio_format: format.value, ...(measureAv === undefined ? {} : { measure_av: measureAv }) };
  }

  /** Load the saved capture parameters into an untouched form. */
  function applySettings(settings) {
    profile.value = settings.profile ?? defaultProfile;
    channels.value = String(settings.audio_channels ?? "");
    format.value = settings.audio_format ?? "S32LE";
    measureAv = settings.measure_av;
  }
  return settingsController(container, fields, { board, port, hint, direction: "input", nodeId, request, readSettings, applySettings });
}
