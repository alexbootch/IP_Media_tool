import { appendField } from "/assets/node-fields.js";

/** Read comma- or newline-separated NDI entries from the form. */
function readList(field) {
  return field.value.split(/[,\n]+/).map((value) => value.trim()).filter(Boolean);
}

/** Mount this sender's settings independently of any other node. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-ndi-output__fields";
  container.append(fields);
  const name = appendField(fields, "Назва потоку NDI", document.createElement("input"), { readOnly });
  name.required = true;
  name.maxLength = 128;
  const serverEnabled = document.createElement("input");
  serverEnabled.type = "checkbox";
  appendField(fields, "Discovery Server", serverEnabled,
    { readOnly, help: "Вимкнено — публікація через mDNS. Увімкнено — через Discovery Server." });
  const servers = appendField(fields, "Адреси Discovery Server", document.createElement("textarea"),
    { readOnly, help: "Адреси через кому або з нового рядка. Можна вказати порт." });
  const groups = appendField(fields, "Групи публікації", document.createElement("textarea"),
    { readOnly, help: "Групи через кому або з нового рядка. Типова група — Public." });
  servers.rows = groups.rows = 2;
  let dirty = false;

  /** Enable address editing only when this sender uses a Discovery Server. */
  function refreshServerField() {
    servers.disabled = readOnly || !serverEnabled.checked;
    servers.required = serverEnabled.checked;
  }

  /** Preserve draft changes while the graph receives status updates. */
  function markDirty() {
    dirty = true;
    refreshServerField();
  }

  fields.addEventListener("input", markDirty);
  fields.addEventListener("change", markDirty);
  refreshServerField();
  return {
    /** Read the sender settings without starting the worker. */
    readSettings() {
      const ndi_name = name.value.trim();
      const addresses = readList(servers);
      const sendGroups = readList(groups);
      if (!ndi_name) throw new Error("Вкажіть назву потоку NDI.");
      if (serverEnabled.checked && !addresses.length) throw new Error("Вкажіть адресу Discovery Server.");
      if (new TextEncoder().encode(sendGroups.join(",")).length > 248) {
        throw new Error("Список груп NDI перевищує 248 байтів.");
      }
      return { ndi_name, discovery_server_enabled: serverEnabled.checked, discovery_servers: addresses, send_groups: sendGroups };
    },
    /** Load a saved draft only while the operator has made no changes. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      name.value = settings.ndi_name ?? "";
      serverEnabled.checked = settings.discovery_server_enabled ?? false;
      servers.value = (settings.discovery_servers ?? []).join("\n");
      groups.value = (settings.send_groups ?? ["Public"]).join("\n");
      refreshServerField();
    },
    /** Keep the settings form independent of hardware inventory updates. */
    updateCapabilities() {},
    /** Remove this instance's form and listeners. */
    unmount() {
      fields.removeEventListener("input", markDirty);
      fields.removeEventListener("change", markDirty);
      fields.remove();
    },
  };
}

/** Format the PCM layout used by this NDI sender. */
export function sessionRows(detail) {
  const rows = [];
  const inputChannels = detail.status?.metrics?.audio_input_channels;
  const outputChannels = detail.status?.metrics?.audio_output_channels;
  if (Number.isInteger(inputChannels) && Number.isInteger(outputChannels)) {
    const silent = outputChannels - inputChannels;
    rows.push(["Аудіоканали", `${inputChannels} → ${outputChannels}${silent ? ` · тиша: ${silent}` : ""}`]);
  }
  return rows;
}
