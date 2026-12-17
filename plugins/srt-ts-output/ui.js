import { appendField, selectField } from "/assets/node-fields.js";

/** Replace options while preserving the module's current value. */
function setOptions(select, options, value) {
  select.replaceChildren(...options.map(([key, label]) => new Option(label, key)));
  select.value = value;
}

/** Show a remote address for Caller and the server's local addresses for Listener. */
function srtAddressField(container, { readOnly, request, callerLabel }) {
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

/** Mount the transport-only settings for an SRT sender accepting a TS edge. */
export function mount(container, { readOnly, request }) {
  const fields = document.createElement("div");
  fields.className = "node-srt-ts-output__fields";
  container.append(fields);
  const mode = appendField(fields, "Режим SRT", selectField([["caller", "Caller"], ["listener", "Listener"]], "caller"), { readOnly });
  const address = srtAddressField(fields, { readOnly, request, callerLabel: "Адреса приймача" });
  const port = appendField(fields, "UDP-порт", document.createElement("input"), { readOnly });
  Object.assign(port, { type: "number", min: "1", max: "65535", required: true });
  const latency = appendField(fields, "Затримка SRT, мс", document.createElement("input"), { readOnly });
  Object.assign(latency, { type: "number", min: "20", max: "5000", required: true });
  const streamId = appendField(fields, "Stream ID", document.createElement("input"), { readOnly });
  streamId.maxLength = 512;
  let dirty = false;

  /** Preserve a draft and refresh the address options when switching connection roles. */
  function onEdit(event) {
    dirty = true;
    if (event.target === mode) address.setMode(mode.value);
  }

  fields.addEventListener("input", onEdit);
  fields.addEventListener("change", onEdit);
  return {
    /** Serialize the SRT socket parameters. */
    readSettings() {
      return { mode: mode.value, address: address.read(), port: port.valueAsNumber,
        latency_ms: latency.valueAsNumber, stream_id: streamId.value };
    },
    /** Load the saved configuration or initialize a new sender. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      mode.value = settings.mode ?? "caller";
      address.update(mode.value, settings.address ?? "");
      port.value = settings.port ?? 9000;
      latency.value = settings.latency_ms ?? 125;
      streamId.value = settings.stream_id ?? "";
    },
    /** SRT socket settings are independent of hardware capabilities. */
    updateCapabilities() {},
    /** Cancel the node's address lookup and remove its form. */
    unmount() {
      address.unmount();
      fields.remove();
    },
  };
}

/** Format this SRT sender's socket and transmission statistics. */
export function sessionRows(detail, { formatNumber, formatBytes }) {
  const metrics = detail.status?.metrics ?? {};
  const counters = detail.session?.counters ?? {};
  const rows = [];
  if (Number.isFinite(counters.srt_reconnects)) rows.push(["Відновлення передачі SRT", formatNumber(counters.srt_reconnects)]);
  if (Number.isFinite(counters.srt_socket_errors)) rows.push(["Помилки сокета SRT Caller", formatNumber(counters.srt_socket_errors)]);
  if (Number.isFinite(counters.srt_peer_disconnects)) rows.push(["Відключення приймачів від SRT Listener", formatNumber(counters.srt_peer_disconnects)]);
  if (Number.isFinite(metrics.srt_bytes_sent)) rows.push(["Передано через SRT", formatBytes(metrics.srt_bytes_sent)]);
  return rows;
}
