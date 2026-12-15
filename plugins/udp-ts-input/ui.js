import { appendField, selectField } from "/assets/node-fields.js";
import { mountPreview } from "/assets/node-preview.js";

/** Mount the preview of the receiver's decoded SHM signal. */
export function mountCard(container, { config, request, viewState }) {
  return mountPreview(container, { nodeId: config.id, request, viewState, imageAlt: "Відеопрев’ю UDP/RTP" });
}

/** Mount the receive settings and preserve the current draft. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-udp-ts-input__fields";
  container.append(fields);
  const options = [["udp", "MPEG-TS через UDP"], ["rtp", "MPEG-TS через RTP/UDP"]];
  const mode = appendField(fields, "Протокол", selectField(options, "udp"), { readOnly });
  const address = appendField(fields, "Локальна адреса або multicast-група", document.createElement("input"), {
    readOnly, help: "0.0.0.0 приймає на всіх локальних IPv4-адресах.",
  });
  Object.assign(address, { required: true, maxLength: 45, pattern: "[0-9A-Fa-f:.]+" });
  const port = appendField(fields, "Локальний UDP-порт", document.createElement("input"), { readOnly });
  Object.assign(port, { type: "number", min: "1", max: "65535", required: true });
  const iface = appendField(fields, "Інтерфейс multicast", document.createElement("input"), {
    readOnly, help: "Наприклад, enp3s0. Якщо поле порожнє, інтерфейс вибирає Linux.",
  });
  Object.assign(iface, { maxLength: 15, pattern: "[A-Za-z0-9_.\\-]*" });
  const latency = appendField(fields, "Буфер RTP, мс", document.createElement("input"), { readOnly });
  Object.assign(latency, { type: "number", min: "0", max: "2000", required: true });
  const hardware = document.createElement("input");
  hardware.type = "checkbox";
  appendField(fields, "Апаратне декодування", hardware, {
    readOnly, help: "Для кодеків і режимів, які підтримує обладнання. Інакше використовується CPU.",
  });
  const threads = appendField(fields, "Потоки декодера JPEG XS", document.createElement("input"), {
    readOnly, help: "0 — автоматично. JPEG XS декодується на CPU.",
  });
  Object.assign(threads, { type: "number", min: "0", max: "2147483647", required: true });
  let dirty = false;

  /** Show the jitter buffer only for RTP. */
  function updateMode() {
    latency.parentElement.hidden = mode.value !== "rtp";
    latency.disabled = readOnly || mode.value !== "rtp";
  }

  /** Preserve edits and update protocol-specific visibility. */
  function onEdit(event) {
    dirty = true;
    if (event.target === mode) updateMode();
  }

  fields.addEventListener("input", onEdit);
  fields.addEventListener("change", onEdit);
  return {
    /** Serialize the receive endpoint and decoder preferences. */
    readSettings() {
      return { mode: mode.value, address: address.value.trim(), port: port.valueAsNumber,
        multicast_interface: iface.value.trim(), rtp_latency_ms: latency.valueAsNumber,
        hardware_decode: hardware.checked, jpegxs_threads: threads.valueAsNumber };
    },
    /** Load the saved settings or initialize a local receiver. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      mode.value = settings.mode ?? "udp";
      address.value = settings.address ?? "0.0.0.0";
      port.value = settings.port ?? 5000;
      iface.value = settings.multicast_interface ?? "";
      latency.value = settings.rtp_latency_ms ?? 100;
      hardware.checked = settings.hardware_decode ?? false;
      threads.value = settings.jpegxs_threads ?? 0;
      updateMode();
    },
    /** Decoder capabilities are resolved by the worker when caps arrive. */
    updateCapabilities() {},
    /** Release this form's controls and listeners. */
    unmount() {
      fields.removeEventListener("input", onEdit);
      fields.removeEventListener("change", onEdit);
      fields.remove();
    },
  };
}
