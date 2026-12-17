import { appendField, selectField } from "/assets/node-fields.js";

/** Mount the UDP/RTP transport form for a node with one MPEG-TS input. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-udp-ts-output__fields";
  container.append(fields);
  const options = [["udp", "MPEG-TS через UDP"], ["rtp", "MPEG-TS через RTP/UDP"]];
  const mode = appendField(fields, "Протокол", selectField(options, "udp"), { readOnly });
  const address = appendField(fields, "IP-адреса призначення", document.createElement("input"), {
    readOnly, help: "Unicast-адреса приймача або multicast-група.",
  });
  Object.assign(address, { required: true, maxLength: 45, pattern: "[0-9A-Fa-f:.]+" });
  const port = appendField(fields, "UDP-порт призначення", document.createElement("input"), { readOnly });
  Object.assign(port, { type: "number", min: "1", max: "65535", required: true });
  const ttl = appendField(fields, "Multicast TTL", document.createElement("input"), {
    readOnly, help: "Застосовується до multicast. Значення 1 залишає потік у локальному сегменті.",
  });
  Object.assign(ttl, { type: "number", min: "1", max: "255", required: true });
  let dirty = false;

  /** Keep user edits while the dialog receives other snapshots. */
  function onEdit() {
    dirty = true;
  }

  fields.addEventListener("input", onEdit);
  fields.addEventListener("change", onEdit);
  return {
    /** Serialize the selected transport and its destination. */
    readSettings() {
      return { mode: mode.value, address: address.value.trim(), port: port.valueAsNumber,
        multicast_ttl: ttl.valueAsNumber };
    },
    /** Populate a fresh form from the saved config or loopback defaults. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      mode.value = settings.mode ?? "udp";
      address.value = settings.address ?? "127.0.0.1";
      port.value = settings.port ?? 5000;
      ttl.value = settings.multicast_ttl ?? 1;
    },
    /** Keep the form independent of optional hardware capabilities. */
    updateCapabilities() {},
    /** Release the form and its listeners on dialog close. */
    unmount() {
      fields.removeEventListener("input", onEdit);
      fields.removeEventListener("change", onEdit);
      fields.remove();
    },
  };
}

/** Format this sender's packet volume. */
export function sessionRows(detail, { formatBytes }) {
  const bytes = detail.status?.metrics?.udp_bytes_sent;
  return Number.isFinite(bytes) ? [["Передано через UDP", formatBytes(bytes)]] : [];
}
