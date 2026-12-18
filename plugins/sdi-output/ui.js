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

const DEFAULT_DEINTERLACE_METHOD = "linear";
const DEINTERLACE_METHODS = [
  ["linear", "linear · лінійна інтерполяція"],
  ["yadif", "yadif · адаптивний"],
  ["tomsmocomp", "tomsmocomp · пошук руху"],
  ["greedyh", "greedyh · розширене виявлення руху"],
  ["greedyl", "greedyl · просте виявлення руху"],
  ["vfir", "vfir · вертикальне згладжування"],
  ["linearblend", "linearblend · змішування в часі"],
  ["scalerbob", "scalerbob · подвоєння рядків"],
  ["weave", "weave · поєднання полів"],
  ["weavetff", "weavetff · поєднання полів, верхнє першим"],
  ["weavebff", "weavebff · поєднання полів, нижнє першим"],
];

/** Build one SDI playout form and return its settings collector. */
export function mount(container, { readOnly, nodeId, request, manifest }) {
  const fields = document.createElement("div");
  fields.className = "node-sdi-output__fields";
  container.append(fields);
  const board = appendField(fields, "Плата DeckLink", document.createElement("select"), { readOnly });
  const port = appendField(fields, "Роз’єм DeckLink", document.createElement("select"), { readOnly });
  port.required = true;
  const hint = document.createElement("small");
  hint.className = "field-help";
  port.parentElement.append(hint);
  const defaultProfile = manifest.resource_bindings.find(({ provider }) => provider === "decklink")?.profile?.default;
  const profile = deckLinkProfileField(fields, readOnly, defaultProfile);
  const mode = appendField(fields, "Режим SDI", document.createElement("select"), { readOnly });
  mode.required = true;
  const format = appendField(fields, "Формат відео",
    selectField([["UYVY", "UYVY · 8 біт"], ["v210", "v210 · 10 біт"]], "UYVY"), { readOnly });
  const deinterlaceMethod = appendField(fields, "Метод деінтерлейсу",
    selectField(DEINTERLACE_METHODS, DEFAULT_DEINTERLACE_METHOD), {
      readOnly, help: "Застосовується, коли вихід перетворює поля джерела на прогресивні кадри.",
    });
  const delay = document.createElement("input");
  delay.type = "number";
  delay.min = "0";
  delay.max = "500";
  delay.required = true;
  appendField(fields, "Буфер відтворення, мс", delay, { readOnly });
  let capabilities;

  /** Populate modes reported for this output, retaining its existing setting if requested. */
  function refreshModes(current, preserveUnavailable = true) {
    const selected = capabilities?.ports?.find((entry) => entry.has_output &&
      entry.identity_status === "persistent" && entry.persistent_id === port.value);
    const choices = new Map();
    for (const timing of selected?.output_modes ?? []) {
      for (const nick of timing.gst_modes ?? []) {
        const fps = timing.fps_num / timing.fps_den;
        const cadence = Number.isInteger(fps) ? String(fps) : fps.toFixed(2);
        choices.set(nick, `${nick} · ${timing.width} × ${timing.height} · ${cadence} кадр/с`);
      }
    }
    let prompt = "Режими для вибраного порту недоступні";
    if (!port.value) prompt = "Спочатку оберіть порт DeckLink";
    else if (capabilities === undefined || (!capabilities?.initialized && capabilities?.query_running)) prompt = "Завантаження режимів…";
    else if (choices.size) prompt = "Оберіть режим SDI";
    if (current && preserveUnavailable && !choices.has(current)) {
      choices.set(current, `${current} · збережений режим`);
    }
    mode.replaceChildren(new Option(prompt, ""), ...Array.from(choices, ([nick, label]) => new Option(label, nick)));
    mode.value = choices.has(current) ? current : "";
  }

  /** Keep the chosen mode on a new port only when that port reports it. */
  function onPortChange() {
    refreshModes(mode.value, false);
  }

  /** Read the current form without writing the config or changing worker state. */
  function readSettings() {
    return {
      persistent_id: port.value, profile: profile.value, mode: mode.value, video_format: format.value,
      deinterlace_method: deinterlaceMethod.value, playout_delay_ms: delay.valueAsNumber,
    };
  }

  /** Load the saved playout parameters into an untouched form. */
  function applySettings(settings) {
    profile.value = settings.profile ?? defaultProfile;
    refreshModes(settings.mode ?? "");
    format.value = settings.video_format ?? "UYVY";
    deinterlaceMethod.value = settings.deinterlace_method ?? DEFAULT_DEINTERLACE_METHOD;
    delay.value = settings.playout_delay_ms ?? 0;
  }
  const controller = settingsController(container, fields, {
    board, port, hint, direction: "output", nodeId, request, readSettings, applySettings, onPortChange,
  });
  return {
    ...controller,
    /** Refresh choices from the latest DeckLink inventory. */
    updateCapabilities(snapshot) {
      capabilities = snapshot;
      controller.updateCapabilities(snapshot);
      refreshModes(mode.value);
    },
  };
}

/** Format the DeckLink playout buffer and audio layout. */
export function sessionRows(detail, { formatNumber }) {
  const metrics = detail.status?.metrics ?? {};
  const rows = [];
  if (Number.isFinite(metrics.playout_delay_ms)) rows.push(["Буфер відтворення", `${formatNumber(metrics.playout_delay_ms)} мс`]);
  const inputChannels = metrics.audio_input_channels;
  const outputChannels = metrics.audio_output_channels;
  if (Number.isInteger(inputChannels) && Number.isInteger(outputChannels)) {
    const silent = outputChannels - inputChannels;
    rows.push(["Аудіоканали", `${inputChannels} → ${outputChannels}${silent ? ` · тиша: ${silent}` : ""}`]);
  }
  return rows;
}
