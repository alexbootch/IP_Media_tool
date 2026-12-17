import { appendField, selectField } from "/assets/node-fields.js";

/** Keep one expandable, on-demand MJPEG stream and its channel peaks in the card. */
function mountPreview(container, { nodeId, request, viewState, imageAlt }) {
  const panel = document.createElement("details");
  panel.className = "node-ndi-input__preview-panel";
  panel.open = Boolean(viewState.previewOpen);
  const summary = document.createElement("summary");
  summary.textContent = "Прев’ю";
  const frame = document.createElement("div");
  frame.className = "node-ndi-input__preview-frame";
  const image = document.createElement("img");
  image.alt = imageAlt;
  image.hidden = true;
  const status = document.createElement("span");
  status.textContent = "Очікує сигнал";
  status.setAttribute("role", "status");
  frame.append(image, status);
  const meters = document.createElement("div");
  meters.className = "node-ndi-input__preview-meters";
  meters.setAttribute("aria-label", "Пікові рівні аудіоканалів");
  meters.hidden = true;
  panel.append(summary, frame, meters);
  container.append(panel);
  const base = `/api/nodes/${nodeId}`;
  let active = null;
  let timer;
  let visible = false;
  let imageFailed = false;
  let bars = [];

  /** Reuse the existing bars while a generation has the same channel count. */
  function paintMeters(peaks) {
    if (bars.length !== peaks.length) {
      meters.classList.toggle("node-ndi-input__preview-meters--wrap", peaks.length > 16);
      meters.replaceChildren();
      bars = peaks.map((_, index) => {
        const meter = document.createElement("div");
        meter.className = "node-ndi-input__preview-meter";
        meter.setAttribute("role", "meter");
        meter.setAttribute("aria-label", `Канал ${index + 1}`);
        meter.setAttribute("aria-valuemin", "-60");
        meter.setAttribute("aria-valuemax", "0");
        const fill = document.createElement("i");
        const label = document.createElement("small");
        label.textContent = String(index + 1);
        meter.append(fill, label);
        meters.append(meter);
        return { meter, fill };
      });
    }
    meters.hidden = !peaks.length;
    peaks.forEach((peak, index) => {
      const { meter, fill } = bars[index];
      meter.setAttribute("aria-valuenow", String(peak));
      meter.title = `Канал ${index + 1}: ${peak.toFixed(1)} dBFS`;
      fill.style.height = `${(peak + 60) / 60 * 100}%`;
      fill.dataset.level = peak >= -6 ? "high" : peak >= -18 ? "mid" : "normal";
    });
  }

  /** Reveal live video only while the published SHM generation is delivering frames. */
  function paintStatus(state) {
    const running = state === "running" && !imageFailed;
    image.hidden = !running;
    status.hidden = running;
    const message = imageFailed || state === "unavailable" ? "Прев’ю недоступне" : "Очікує сигнал";
    if (status.textContent !== message) status.textContent = message;
  }

  /** Poll only the currently expanded panel, with no overlapping meter requests. */
  async function poll(viewer) {
    try {
      const data = await request(`${base}/preview-levels?viewer=${viewer.id}`, {
        signal: AbortSignal.any([viewer.controller.signal, AbortSignal.timeout(1500)]),
      });
      if (viewer !== active) return;
      const peaks = Array.isArray(data.peaks) ? data.peaks.filter(Number.isFinite) : [];
      paintMeters(peaks);
      paintStatus(data.state);
    } catch {
      if (viewer === active) {
        paintMeters([]);
        paintStatus("unavailable");
      }
    } finally {
      if (viewer === active) timer = setTimeout(() => { void poll(viewer); }, 200);
    }
  }

  /** Stop this subscription even if removing the image leaves its socket open. */
  function stop() {
    if (!active) return;
    const viewer = active;
    active = null;
    viewer.controller.abort();
    clearTimeout(timer);
    image.removeAttribute("src");
    paintMeters([]);
    void request(`${base}/preview-stop?viewer=${viewer.id}`, {
      method: "POST", redirect: false, keepalive: true,
    }).catch(() => {});
  }

  /** Start a fresh MJPEG connection only when the panel is expanded and visible. */
  function reconcile() {
    if (!panel.open || !visible) {
      stop();
    } else if (!active) {
      const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
      active = { id, controller: new AbortController() };
      imageFailed = false;
      paintStatus("waiting");
      image.src = `${base}/preview.mjpg?viewer=${id}`;
      void poll(active);
    }
  }

  /** Preserve expansion across card updates without persisting it in the node config. */
  function toggle() {
    viewState.previewOpen = panel.open;
    reconcile();
  }

  /** A closed stream or an admission limit can be retried by reopening the panel. */
  function onImageError() {
    if (!active || !panel.open) return;
    stop();
    imageFailed = true;
    paintStatus("unavailable");
  }

  /** Let overflowing meters scroll without zooming the graph underneath. */
  function onMeterWheel(event) {
    if (meters.scrollHeight > meters.clientHeight) event.stopPropagation();
  }

  panel.addEventListener("toggle", toggle);
  image.addEventListener("error", onImageError);
  meters.addEventListener("wheel", onMeterWheel, { passive: true });
  return {
    /** Pause network and SHM work when the workspace or tab is hidden. */
    updateVisibility(show) {
      visible = show;
      reconcile();
    },
    /** Close every request before discarding the card. */
    unmount() {
      stop();
      panel.removeEventListener("toggle", toggle);
      image.removeEventListener("error", onImageError);
      meters.removeEventListener("wheel", onMeterWheel);
      panel.remove();
    },
  };
}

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
