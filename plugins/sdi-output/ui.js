import { appendField, selectField } from "/assets/node-fields.js";

/** Replace options while preserving the module's current value. */
function setOptions(select, options, value) {
  select.replaceChildren(...options.map(([key, label]) => new Option(label, key)));
  select.value = value;
}

const UNGROUPED_BOARD = "unresolved";
const PORT_USAGE = {
  active: "зайнятий",
  assigned: "призначений",
  free: "вільний",
};

/** Use the driver's display numbering when it identifies every output on this board. */
function connectorChoices(ports) {
  const numbers = ports.map(({ display_name: name }) => /\(([1-9]\d*)\)\s*$/.exec(name ?? "")?.[1]);
  const useDisplayNumbers = numbers.every(Boolean) && new Set(numbers).size === ports.length;
  return ports.map((entry, index) => [entry.persistent_id, `Вихід ${useDisplayNumbers ? numbers[index] : index + 1}`]);
}

/** Keep the saved port and draft independent of inventory and usage updates. */
function settingsController(container, fields, { board, port, status, profile, nodeId, request, readSettings, applySettings, onPortChange }) {
  let dirty = false;
  let capabilities;
  let usage = null;
  let portIds = "";
  let usageTimer;
  let usageRequest;

  /** Return identified connectors usable in this direction from the cached board inventory. */
  function availablePorts() {
    return (capabilities?.ports ?? []).filter((entry) =>
      entry.identity_status === "persistent" && entry.has_output);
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
    const prompt = capabilities === undefined || capabilities?.query_running ? "Завантаження…"
      : choices.length ? "Оберіть плату" : "Плат не знайдено";
    setOptions(board, [["", prompt], ...choices], selectedBoard);

    const connectorOptions = connectorChoices(ports.filter((entry) => (entry.board_id ?? UNGROUPED_BOARD) === selectedBoard));
    if (currentId && !knownPort) connectorOptions.push([currentId, "Збережений вихід"]);
    const connectorPrompt = selectedBoard ? "Оберіть вихід" : "Спочатку оберіть плату";
    setOptions(port, [["", connectorPrompt], ...connectorOptions], currentId);
    refreshPort();
  }

  /** Show the selected connector's availability beside its field label. */
  function refreshPortStatus() {
    const state = usage?.[port.value];
    const value = !port.value ? "" : PORT_USAGE[state] ??
      (availablePorts().some((entry) => entry.persistent_id === port.value) ? "статус невідомий" : "недоступний");
    status.dataset.portUsage = state ?? "";
    status.textContent = value ? ` — ${value}` : "";
    status.title = state === "assigned" ? "Роз’єм призначений іншій ноді, яка зараз зупинена." : "";
  }

  /** Refresh profiles from the board or the selected ungrouped port without changing the SDI mode. */
  function refreshPort() {
    refreshPortStatus();
    const selectedBoard = (capabilities?.boards ?? []).find((entry) => entry.board_id === board.value);
    const selectedPort = availablePorts().find((entry) => entry.persistent_id === port.value);
    profile.updateModel(
      selectedBoard?.model_name || selectedPort?.model_name,
      capabilities?.driver?.profile_switching !== false,
      selectedPort?.supported_profiles,
    );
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
      refreshPortStatus();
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
    refreshPort();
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
  ["default", "Залишити поточний режим", "Плата зберігає чинний розподіл роз’ємів на входи й виходи."],
  ["one-sub-device-full", "Пара SDI · окремий вхід і вихід", "Перший роз’єм пари приймає сигнал, другий віддає. Обидва можуть працювати одночасно. На Duo 2 підключіть камеру до SDI 1, а монітор — до SDI 2."],
  ["one-sub-device-half", "Один тракт · вхід або вихід", "Плата задіює роз’єми як один тракт. Він або приймає, або віддає сигнал. Якщо одному сигналу потрібно кілька SDI-кабелів, ці роз’єми працюють разом."],
  ["two-sub-devices-full", "Дві пари · у кожній вхід і вихід", "Плата об’єднує роз’єми у дві незалежні пари. На 8K Pro SDI 1 і SDI 3 приймають сигнал, а SDI 2 і SDI 4 віддають. Обидві пари можуть працювати одночасно."],
  ["two-sub-devices-half", "Два незалежні роз’єми", "Плата розділяє вибрану пару. На Duo 2 SDI 1 і SDI 2 можна використати для двох камер або підключити камеру до одного, а монітор — до другого."],
  ["four-sub-devices-half", "Чотири незалежні роз’єми", "На 8K Pro кожен із SDI 1–4 можна використати як вхід або вихід. Наприклад, три роз’єми приймають сигнали з камер, а четвертий віддає сигнал на монітор."],
];
const DUO_2_PROFILES = new Set(["default", "one-sub-device-full", "two-sub-devices-half"]);
const EIGHT_K_FULL_PROFILE = ["one-sub-device-full", "Один тракт · окремий прийом і вивід",
  "На 8K Pro один пристрій задіює всі чотири роз’єми. SDI 1 і SDI 2 приймають сигнал, а SDI 3 і SDI 4 віддають."];

/** Add a focusable help icon next to a settings label. */
function appendInfoIcon(field, help = "") {
  const icon = document.createElement("span");
  icon.className = "node-sdi-output__field-info";
  icon.tabIndex = 0;
  icon.textContent = "ⓘ";
  icon.title = help;
  icon.setAttribute("aria-label", help);
  field.parentElement.firstElementChild.append(" ", icon);
  return icon;
}

/** Select the exact driver profile to apply when starting this SDI node. */
function deckLinkProfileField(container, readOnly, defaultProfile) {
  const select = appendField(container, "Профіль DeckLink", document.createElement("select"), { readOnly });
  select.required = true;
  const icon = appendInfoIcon(select);
  let requestedProfile = defaultProfile;
  let available = DECKLINK_PROFILES;
  let model = "";
  let canSwitch = true;
  let profileList;

  /** Explain the selected wiring or why an existing profile needs to be replaced. */
  function showHelp() {
    const option = available.find(([value]) => value === select.value);
    select.title = option?.[1] ?? "";
    icon.title = canSwitch
      ? option?.[2] ?? "Збережений профіль недоступний для цієї плати. Оберіть профіль зі списку."
      : "Для зміни профілю відкрийте Blackmagic Desktop Video Setup.";
    icon.setAttribute("aria-label", icon.title);
  }

  /** Preserve a saved choice until the operator explicitly selects an available replacement. */
  function refresh() {
    const supported = available.some(([value]) => value === requestedProfile);
    const options = supported ? available : [["", "Оберіть профіль"], ...available];
    setOptions(select, options, supported ? requestedProfile : "");
    if (!supported) select.options[0].disabled = true;
    showHelp();
  }

  /** Remember the operator's selection across inventory refreshes. */
  function changeProfile() {
    requestedProfile = select.value;
    showHelp();
  }

  select.addEventListener("change", changeProfile);
  refresh();
  return {
    /** Load the saved choice even when the board inventory arrives later. */
    setValue(value) {
      requestedProfile = value ?? defaultProfile;
      refresh();
    },
    /** Filter profile choices by the driver's supported profiles and the detected board. */
    updateModel(name, profileSwitching, supportedProfiles) {
      const next = name ?? "";
      const nextList = supportedProfiles?.join(",");
      if (model === next && canSwitch === profileSwitching && profileList === nextList) return;
      model = next;
      canSwitch = profileSwitching;
      profileList = nextList;
      if (!canSwitch) {
        available = DECKLINK_PROFILES.filter(([value]) => value === "default");
      } else if (/\bduo\s*2\b/i.test(model)) {
        available = DECKLINK_PROFILES.filter(([value]) => DUO_2_PROFILES.has(value));
      } else if (/\b8k\s*pro\b/i.test(model)) {
        available = DECKLINK_PROFILES.map((option) => option[0] === EIGHT_K_FULL_PROFILE[0] ? EIGHT_K_FULL_PROFILE : option);
      } else {
        available = DECKLINK_PROFILES;
      }
      if (supportedProfiles) {
        available = available.filter(([value]) => value === "default" || supportedProfiles.includes(value));
      }
      refresh();
    },
    /** Prevent saving a profile that this board cannot apply. */
    readValue() {
      if (!select.value) throw new Error("Оберіть підтримуваний профіль DeckLink.");
      return select.value;
    },
  };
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
  const routing = document.createElement("div");
  routing.className = "node-sdi-output__routing";
  const timing = document.createElement("div");
  timing.className = "node-sdi-output__pair";
  const video = document.createElement("div");
  video.className = "node-sdi-output__pair";
  fields.append(routing, timing, video);
  const board = appendField(routing, "Плата DeckLink", document.createElement("select"), { readOnly });
  const port = appendField(routing, "Роз’єм DeckLink", document.createElement("select"), { readOnly });
  port.required = true;
  const status = document.createElement("span");
  port.parentElement.firstElementChild.append(status);
  const defaultProfile = manifest.resource_bindings.find(({ provider }) => provider === "decklink")?.profile?.default;
  const profile = deckLinkProfileField(timing, readOnly, defaultProfile);
  const mode = appendField(timing, "Режим SDI", document.createElement("select"), { readOnly });
  mode.required = true;
  const format = appendField(video, "Формат відео",
    selectField([["UYVY", "UYVY · 8 біт"], ["v210", "v210 · 10 біт"]], "UYVY"), { readOnly });
  const deinterlaceMethod = appendField(video, "Деінтерлейс",
    selectField(DEINTERLACE_METHODS, DEFAULT_DEINTERLACE_METHOD), { readOnly });
  appendInfoIcon(deinterlaceMethod, "Застосовується, коли вихід перетворює поля джерела на прогресивні кадри.");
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
      persistent_id: port.value, profile: profile.readValue(), mode: mode.value, video_format: format.value,
      deinterlace_method: deinterlaceMethod.value, playout_delay_ms: delay.valueAsNumber,
    };
  }

  /** Load the saved playout parameters into an untouched form. */
  function applySettings(settings) {
    profile.setValue(settings.profile);
    refreshModes(settings.mode ?? "");
    format.value = settings.video_format ?? "UYVY";
    deinterlaceMethod.value = settings.deinterlace_method ?? DEFAULT_DEINTERLACE_METHOD;
    delay.value = settings.playout_delay_ms ?? 0;
  }
  const controller = settingsController(container, fields, {
    board, port, status, profile, nodeId, request, readSettings, applySettings, onPortChange,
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
