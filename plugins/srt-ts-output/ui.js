import { appendField, selectField, srtAddressField } from "/assets/node-fields.js";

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
