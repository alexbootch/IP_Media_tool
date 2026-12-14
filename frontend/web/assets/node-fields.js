/** Add a labelled field to a module-owned form container. */
export function appendField(container, label, input, { readOnly = false, help = "" } = {}) {
  const wrapper = document.createElement("label");
  const text = document.createElement("span");
  text.textContent = label;
  input.disabled = readOnly;
  wrapper.append(text, input);
  if (help) {
    const hint = document.createElement("small");
    hint.className = "field-help";
    hint.textContent = help;
    wrapper.append(hint);
  }
  container.append(wrapper);
  return input;
}

/** Build a select with stable values and labels supplied by a node module. */
export function selectField(options, value) {
  const select = document.createElement("select");
  setOptions(select, options, value);
  return select;
}

/** Replace options while preserving the module's current value. */
function setOptions(select, options, value) {
  select.replaceChildren(...options.map(([key, label]) => new Option(label, key)));
  select.value = value;
}

/** Show a remote address for Caller and the server's local addresses for Listener. */
export function srtAddressField(container, { readOnly, request, callerLabel }) {
  const wildcard = "0.0.0.0";
  const caller = appendField(container, callerLabel, document.createElement("input"), { readOnly });
  Object.assign(caller, { required: true, maxLength: 253 });
  const listener = appendField(container, "Локальна адреса", selectField([], ""), { readOnly });
  const hint = document.createElement("small");
  hint.className = "field-help";
  hint.setAttribute("aria-live", "polite");
  listener.parentElement.append(hint);
  const lifetime = new AbortController();
  let mode;
  let addresses;
  let pending = false;

  /** Keep a saved or edited address selected even when it is absent from the current list. */
  function render(value = listener.value || wildcard) {
    const options = [[wildcard, `${wildcard} · усі локальні IPv4-адреси`]];
    for (const { address, interface: name } of addresses ?? []) options.push([address, `${address} · ${name}`]);
    if (!options.some(([address]) => address === value)) {
      options.push([value, `${value} · ${addresses ? "збережена адреса поза списком" : "збережена адреса"}`]);
    }
    setOptions(listener, options, value);
    hint.textContent = pending ? "Завантаження адрес…" : addresses === null ? "Перелік локальних адрес недоступний." : "";
  }

  /** Read the server inventory when Listener settings are selected. */
  async function loadAddresses() {
    if (pending) return;
    pending = true;
    render();
    try {
      const result = await request("/api/hardware/local-addresses", {
        signal: AbortSignal.any([lifetime.signal, AbortSignal.timeout(5000)]),
      });
      addresses = result.addresses ?? null;
    } catch {
      addresses = null;
    } finally {
      pending = false;
      if (!lifetime.signal.aborted) render();
    }
  }

  /** Switch the active control while retaining separate drafts for both roles. */
  function setMode(value) {
    if (mode === value) return;
    mode = value;
    const listening = value === "listener";
    caller.parentElement.hidden = listening;
    caller.disabled = readOnly || listening;
    listener.parentElement.hidden = !listening;
    listener.disabled = readOnly || !listening;
    if (listening) void loadAddresses();
  }

  render();
  setMode("caller");
  return {
    setMode,
    /** Restore the address from the saved connection role. */
    update(value, address) {
      caller.value = value === "listener" ? "" : address;
      render(value === "listener" && address ? address : wildcard);
      setMode(value);
    },
    /** Return the address of the active role. */
    read() { return mode === "listener" ? listener.value : caller.value.trim(); },
    /** Cancel discovery when the dialog closes. */
    unmount() { lifetime.abort(); },
  };
}

/** Refresh the discovered ports for one direction, retaining a saved unavailable ID. */
export function updateDeckLinkPorts(select, direction, capabilities, currentId = select.value) {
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
export function settingsController(container, fields, { port, direction, readSettings, applySettings }) {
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

export const DEFAULT_DECKLINK_PROFILE = "two-sub-devices-half";

const DECKLINK_PROFILES = [
  ["default", "default — зберегти поточний профіль"],
  ["one-sub-device-full", "one-sub-device-full — 1, Full-Duplex"],
  ["one-sub-device-half", "one-sub-device-half — 1, Half-Duplex"],
  ["two-sub-devices-full", "two-sub-devices-full — 2, Full-Duplex"],
  ["two-sub-devices-half", "two-sub-devices-half — 2, Half-Duplex"],
  ["four-sub-devices-half", "four-sub-devices-half — 4, Half-Duplex"],
];

/** Select the exact driver profile to apply when starting this SDI node. */
export function deckLinkProfileField(container, readOnly) {
  return appendField(container, "Профіль DeckLink", selectField(DECKLINK_PROFILES, DEFAULT_DECKLINK_PROFILE), {
    readOnly, help: "Застосовується під час запуску. Підтримка профілю залежить від плати.",
  });
}
