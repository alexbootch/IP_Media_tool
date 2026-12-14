import { appendField, selectField, srtAddressField } from "/assets/node-fields.js";
import { mountPreview } from "/assets/node-preview.js";

/** Mount the expandable preview of the SRT receiver's published SHM signal. */
export function mountCard(container, { config, request, viewState }) {
  return mountPreview(container, { nodeId: config.id, request, viewState, imageAlt: "Відеопрев’ю SRT" });
}

/** Mount one SRT receiver settings form and preserve unsaved edits. */
export function mount(container, { readOnly, request }) {
  const fields = document.createElement("div");
  fields.className = "node-srt-input__fields";
  container.append(fields);
  const mode = appendField(fields, "Режим SRT", selectField([["caller", "Caller"], ["listener", "Listener"]], "caller"), { readOnly });
  const format = appendField(fields, "Контейнер", selectField([["mpegts", "MPEG-TS"], ["matroska", "Matroska"]], "mpegts"), { readOnly });
  const address = srtAddressField(fields, { readOnly, request, callerLabel: "Адреса відправника" });
  const port = appendField(fields, "UDP-порт", document.createElement("input"), { readOnly });
  port.type = "number";
  port.min = "1";
  port.max = "65535";
  port.required = true;
  const latency = appendField(fields, "Затримка SRT, мс", document.createElement("input"), { readOnly });
  latency.type = "number";
  latency.min = "20";
  latency.max = "5000";
  latency.required = true;
  const streamId = appendField(fields, "Stream ID", document.createElement("input"), {
    readOnly, help: "Caller надсилає цей ID. Listener приймає підключення з таким самим ID. Поле необов’язкове.",
  });
  streamId.maxLength = 512;
  const hardware = document.createElement("input");
  hardware.type = "checkbox";
  appendField(fields, "Апаратне декодування", hardware, {
    readOnly, help: "Якщо апаратний декодер недоступний або не приймає формат потоку, нода використовує програмний.",
  });
  const jpegxsThreads = appendField(fields, "Потоки декодера JPEG XS", document.createElement("input"), {
    readOnly, help: "0 — автоматично. JPEG XS завжди декодується на CPU.",
  });
  Object.assign(jpegxsThreads, { type: "number", min: "0", max: "2147483647", step: "1", required: true });
  let dirty = false;

  /** Preserve edits when the control plane sends a newer snapshot. */
  function markDirty(event) {
    dirty = true;
    if (event.target === mode) address.setMode(mode.value);
  }

  fields.addEventListener("input", markDirty);
  fields.addEventListener("change", markDirty);
  return {
    /** Read the current receiver settings. */
    readSettings() {
      const host = address.read();
      if (!host) throw new Error("Вкажіть адресу відправника SRT.");
      return { mode: mode.value, container: format.value, address: host, port: port.valueAsNumber,
        latency_ms: latency.valueAsNumber, stream_id: streamId.value, hardware_decode: hardware.checked,
        jpegxs_threads: jpegxsThreads.valueAsNumber };
    },
    /** Load saved receiver settings while the form is untouched. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      mode.value = settings.mode ?? "caller";
      format.value = settings.container ?? "mpegts";
      address.update(mode.value, settings.address ?? "");
      port.value = settings.port ?? 7001;
      latency.value = settings.latency_ms ?? 125;
      streamId.value = settings.stream_id ?? "";
      hardware.checked = settings.hardware_decode ?? false;
      jpegxsThreads.value = settings.jpegxs_threads ?? 0;
    },
    /** Keep configuration editable independently of current device inventory. */
    updateCapabilities() {},
    /** Release this instance's settings form. */
    unmount() {
      address.unmount();
      fields.removeEventListener("input", markDirty);
      fields.removeEventListener("change", markDirty);
      fields.remove();
    },
  };
}
