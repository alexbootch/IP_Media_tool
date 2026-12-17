import { appendField, selectField } from "/assets/node-fields.js";

/** Replace options while preserving the module's current value. */
function setOptions(select, options, value) {
  select.replaceChildren(...options.map(([key, label]) => new Option(label, key)));
  select.value = value;
}

/** Refresh the discovered ports for one direction, retaining a saved unavailable ID. */
function updateDeckLinkPorts(select, direction, capabilities, currentId = select.value) {
  const label = capabilities === undefined ? "Завантаження портів…" : capabilities ? "Оберіть порт DeckLink" : "Перелік портів недоступний";
  const options = [["", label]];
  const boards = capabilities?.boards ?? [];
  const boardNumbers = new Map(boards.map((board, index) => [board.board_id, index + 1]));
  for (const port of capabilities?.ports ?? []) {
    if (!port[`has_${direction}`] || port.identity_status !== "persistent") continue;
    const number = boardNumbers.get(port.board_id);
    const portName = port.display_name || port.model_name;
    const boardName = boards.length > 1 && number ? `${port.model_name} №${number}` : port.model_name;
    const description = boardName === portName || (boardName === port.model_name && portName.startsWith(boardName))
      ? portName : `${boardName} · ${portName}`;
    options.push([port.persistent_id, `${description} (${port.persistent_id})`]);
  }
  if (currentId && !options.some(([id]) => id === currentId)) options.push([currentId, `Збережений ID ${currentId}`]);
  setOptions(select, options, currentId);
}

/** Isolate the editable draft and release the form on close. */
function settingsController(container, fields, { port, direction, readSettings, applySettings }) {
  let dirty = false;
  let capabilities;

  /** Preserve edited values if the control plane publishes another snapshot. */
  function markDirty() {
    dirty = true;
  }
  fields.addEventListener("change", markDirty);
  fields.addEventListener("input", markDirty);
  return {
    readSettings,
    /** Apply a config snapshot only while the form is untouched. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      updateDeckLinkPorts(port, direction, capabilities, settings.persistent_id ?? "");
      applySettings(settings);
    },
    /** Update the port choices without resetting this node's draft. */
    updateCapabilities(snapshot) {
      capabilities = snapshot;
      updateDeckLinkPorts(port, direction, capabilities);
    },
    /** Remove the instance's own listeners and controls. */
    unmount() {
      fields.removeEventListener("change", markDirty);
      fields.removeEventListener("input", markDirty);
      container.replaceChildren();
    },
  };
}

const DEFAULT_DECKLINK_PROFILE = "two-sub-devices-half";

const DECKLINK_PROFILES = [
  ["default", "default — зберегти поточний профіль"],
  ["one-sub-device-full", "one-sub-device-full — 1, Full-Duplex"],
  ["one-sub-device-half", "one-sub-device-half — 1, Half-Duplex"],
  ["two-sub-devices-full", "two-sub-devices-full — 2, Full-Duplex"],
  ["two-sub-devices-half", "two-sub-devices-half — 2, Half-Duplex"],
  ["four-sub-devices-half", "four-sub-devices-half — 4, Half-Duplex"],
];

/** Select the exact driver profile to apply when starting this SDI node. */
function deckLinkProfileField(container, readOnly) {
  return appendField(container, "Профіль DeckLink", selectField(DECKLINK_PROFILES, DEFAULT_DECKLINK_PROFILE), {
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
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-sdi-output__fields";
  container.append(fields);
  const port = appendField(fields, "Порт DeckLink", document.createElement("select"), { readOnly });
  port.required = true;
  const profile = deckLinkProfileField(fields, readOnly);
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
    profile.value = settings.profile ?? DEFAULT_DECKLINK_PROFILE;
    refreshModes(settings.mode ?? "");
    format.value = settings.video_format ?? "UYVY";
    deinterlaceMethod.value = settings.deinterlace_method ?? DEFAULT_DEINTERLACE_METHOD;
    delay.value = settings.playout_delay_ms ?? 0;
  }
  const controller = settingsController(container, fields, { port, direction: "output", readSettings, applySettings });
  port.addEventListener("change", onPortChange);
  return {
    ...controller,
    /** Refresh choices from the latest DeckLink inventory. */
    updateCapabilities(snapshot) {
      capabilities = snapshot;
      controller.updateCapabilities(snapshot);
      refreshModes(mode.value);
    },
    /** Release the port listener and the common settings form. */
    unmount() {
      port.removeEventListener("change", onPortChange);
      controller.unmount();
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
