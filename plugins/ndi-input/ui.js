import { appendField, selectField } from "/assets/node-fields.js";
import { mountPreview } from "/assets/node-preview.js";

/** Mount this node's expandable output preview and audio meters. */
export function mountCard(container, { config, request, viewState }) {
  return mountPreview(container, { nodeId: config.id, request, viewState, imageAlt: "Відеопрев’ю NDI" });
}

/** Split lists entered as comma-separated values or one value per line. */
function readList(field) {
  return field.value.split(/[,\n]+/).map((value) => value.trim()).filter(Boolean);
}

/** Serialize both source fields without conflating names advertised by different hosts. */
function sourceKey(source) {
  return JSON.stringify([source.ndi_name, source.url_address ?? null]);
}

/** Build an independent settings form and discover sources only on demand. */
export function mount(container, { readOnly, request }) {
  const fields = document.createElement("div");
  fields.className = "node-ndi-input__fields";
  container.append(fields);
  const source = appendField(fields, "Джерело NDI", selectField([], ""), { readOnly });
  source.required = true;
  const discover = document.createElement("button");
  discover.type = "button";
  discover.textContent = "Знайти джерела";
  discover.disabled = readOnly;
  const status = document.createElement("small");
  status.className = "field-help";
  status.setAttribute("role", "status");
  fields.append(discover, status);

  const serverEnabled = document.createElement("input");
  serverEnabled.type = "checkbox";
  appendField(fields, "Discovery Server", serverEnabled, { readOnly, help: "Додає пошук через сервер до локального mDNS." });
  const servers = appendField(fields, "Адреси Discovery Server", document.createElement("textarea"),
    { readOnly, help: "Адреси через кому або з нового рядка. Можна вказати порт." });
  const groups = appendField(fields, "Групи прийому", document.createElement("textarea"),
    { readOnly, help: "Групи через кому або з нового рядка. Типова група — Public." });
  servers.rows = groups.rows = 2;

  let dirty = false;
  let pending = null;
  let measureAv;

  /** Update the select while retaining an unchanged draft or a saved offline source. */
  function showSources(sources, selected) {
    const options = new Map();
    for (const item of sources) {
      const label = item.url_address ? `${item.ndi_name} · ${item.url_address}` : item.ndi_name;
      options.set(sourceKey(item), label);
    }
    if (selected && !options.has(selected)) {
      const [name] = JSON.parse(selected);
      options.set(selected, `${name} · вибране джерело`);
    }
    source.replaceChildren(new Option("Оберіть джерело", ""), ...Array.from(options, ([key, label]) => new Option(label, key)));
    source.value = selected;
  }

  /** Read the network settings from the current draft before each scan or save. */
  function discoverySettings() {
    return {
      discovery_server_enabled: serverEnabled.checked,
      discovery_servers: readList(servers),
      receive_groups: readList(groups),
    };
  }

  /** Read the selected source and its isolated discovery settings. */
  function readSettings() {
    if (!source.value) throw new Error("Оберіть джерело NDI.");
    const [ndi_name, url_address] = JSON.parse(source.value);
    const settings = discoverySettings();
    if (settings.discovery_server_enabled && !settings.discovery_servers.length) {
      throw new Error("Вкажіть адресу Discovery Server.");
    }
    return { ndi_name, url_address, ...settings, ...(measureAv === undefined ? {} : { measure_av: measureAv }) };
  }

  /** Load saved discovery settings without contacting the network. */
  function applySettings(settings) {
    measureAv = settings.measure_av;
    serverEnabled.checked = settings.discovery_server_enabled ?? false;
    servers.disabled = readOnly || !serverEnabled.checked;
    servers.required = serverEnabled.checked;
    servers.value = (settings.discovery_servers ?? []).join("\n");
    groups.value = (settings.receive_groups ?? ["Public"]).join("\n");
    showSources([], settings.ndi_name ? sourceKey(settings) : "");
  }

  /** Invalidate old results as soon as the discovery configuration changes. */
  function invalidate() {
    dirty = true;
    pending?.abort();
    pending = null;
    discover.disabled = readOnly;
    servers.disabled = readOnly || !serverEnabled.checked;
    servers.required = serverEnabled.checked;
    showSources([], source.value);
    status.textContent = "";
  }

  /** Keep updates from overwriting an edited source selection. */
  function markDirty() {
    dirty = true;
  }

  /** Request a fresh one-shot discovery result and keep later drafts intact. */
  async function search() {
    if (pending || readOnly) return;
    const settings = discoverySettings();
    if (serverEnabled.checked && !servers.reportValidity()) return;
    const controller = new AbortController();
    pending = controller;
    discover.disabled = true;
    status.textContent = "Пошук NDI-джерел…";
    try {
      const data = await request("/api/ndi/discover", {
        method: "POST", body: settings,
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]),
      });
      if (pending !== controller) return;
      showSources(data.sources, source.value);
      status.textContent = data.sources.length
        ? `Знайдено джерел: ${data.sources.length}${data.truncated ? "+" : ""}`
        : "Джерел не знайдено.";
    } catch (error) {
      if (pending === controller) status.textContent = error.message || "Пошук NDI недоступний.";
    } finally {
      if (pending === controller) {
        pending = null;
        discover.disabled = false;
      }
    }
  }

  source.addEventListener("change", markDirty);
  discover.addEventListener("click", search);
  serverEnabled.addEventListener("change", invalidate);
  servers.addEventListener("input", invalidate);
  groups.addEventListener("input", invalidate);
  return {
    readSettings,
    /** Restore config while this form still contains no edits. */
    updateConfig(config) {
      if (!dirty) applySettings(config?.settings ?? {});
    },
    /** Discovery uses the current draft and has no startup capability snapshot. */
    updateCapabilities() {},
    /** Close the client request and release the form's event handlers. */
    unmount() {
      pending?.abort();
      pending = null;
      source.removeEventListener("change", markDirty);
      discover.removeEventListener("click", search);
      serverEnabled.removeEventListener("change", invalidate);
      servers.removeEventListener("input", invalidate);
      groups.removeEventListener("input", invalidate);
      container.replaceChildren();
    },
  };
}
