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

/** Keep one expandable, on-demand MJPEG stream and its channel peaks in the card. */
function mountPreview(container, { nodeId, request, viewState, imageAlt }) {
  const panel = document.createElement("details");
  panel.className = "node-srt-input__preview-panel";
  panel.open = Boolean(viewState.previewOpen);
  const summary = document.createElement("summary");
  summary.textContent = "Прев’ю";
  const frame = document.createElement("div");
  frame.className = "node-srt-input__preview-frame";
  const image = document.createElement("img");
  image.alt = imageAlt;
  image.hidden = true;
  const status = document.createElement("span");
  status.textContent = "Очікує сигнал";
  status.setAttribute("role", "status");
  frame.append(image, status);
  const meters = document.createElement("div");
  meters.className = "node-srt-input__preview-meters";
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
      meters.classList.toggle("node-srt-input__preview-meters--wrap", peaks.length > 16);
      meters.replaceChildren();
      bars = peaks.map((_, index) => {
        const meter = document.createElement("div");
        meter.className = "node-srt-input__preview-meter";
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
  const gpu = appendField(fields, "Відеокарта для декодування", selectField([["", "Автоматично"]], ""), { readOnly });
  let adapters = [];
  let dirty = false;

  /** Preserve the selected UUID while refreshing the available NVDEC devices. */
  function updateGpu(selected = gpu.value) {
    const choices = adapters.map((adapter) =>
      new Option(`${adapter.display_name} · ${adapter.pci_bus_id}`, adapter.adapter_id));
    if (selected && !adapters.some((adapter) => adapter.adapter_id === selected)) {
      choices.push(new Option("Збережена відеокарта недоступна", selected));
    }
    gpu.replaceChildren(new Option("Автоматично", ""), ...choices);
    gpu.value = selected;
    gpu.disabled = readOnly || !hardware.checked;
  }

  /** Preserve edits when the control plane sends a newer snapshot. */
  function markDirty(event) {
    dirty = true;
    if (event.target === hardware) updateGpu();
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
        jpegxs_threads: jpegxsThreads.valueAsNumber,
        ...(gpu.value ? { gpu_id: gpu.value } : {}) };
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
      updateGpu(settings.gpu_id ?? "");
      jpegxsThreads.value = settings.jpegxs_threads ?? 0;
    },
    /** List adapters with verified NVDEC factories. */
    updateCapabilities(result) {
      adapters = result?.stale ? [] : (result?.adapters ?? []).filter((adapter) => adapter.decoders?.length);
      updateGpu();
    },
    /** Release this instance's settings form. */
    unmount() {
      address.unmount();
      fields.removeEventListener("input", markDirty);
      fields.removeEventListener("change", markDirty);
      fields.remove();
    },
  };
}

const SRT_LISTENER_LABELS = {
  listening: "UDP-порт відкритий, очікує Caller",
  listen_failed: "Не вдалося відкрити UDP-порт. Перевірте локальну адресу й доступність порту.",
  caller_rejected: "Caller відхилено через невідповідність Stream ID",
  caller_connected: "Caller підключився, очікуємо медіадані",
  receiving: "Медіадані надходять",
};
const SRT_DECODER_FALLBACK_LABELS = {
  hardware_unavailable: "Апаратний декодер недоступний",
  hardware_unsupported: "Апаратний декодер не прийняв формат потоку",
  hardware_failed: "Помилка апаратного декодування",
  hardware_timeout: "Апаратний декодер не видав кадрів вчасно",
};

/** Format this receiver's SRT and decoder statistics. */
export function sessionRows(detail, { formatNumber }) {
  const metrics = detail.status?.metrics ?? {};
  const counters = detail.session?.counters ?? {};
  const rows = [];
  if (Number.isFinite(counters.srt_reconnects)) rows.push(["Повторні спроби підключення SRT", formatNumber(counters.srt_reconnects)]);
  if (Number.isFinite(counters.decoder_fallbacks)) rows.push(["Переходи на програмне декодування", formatNumber(counters.decoder_fallbacks)]);
  const listener = SRT_LISTENER_LABELS[metrics.srt_listener_stage];
  if (listener) rows.push(["SRT Listener", listener]);
  const decoder = metrics?.decoder;
  const reason = SRT_DECODER_FALLBACK_LABELS[metrics?.decoder_fallback_reason];
  if (metrics?.video_codec) rows.push(["Відеокодек", metrics.video_codec]);
  if (decoder) rows.push(["Декодер", `${metrics.decoder_hardware ? "Апаратний" : "Програмний"} · ${decoder}`]);
  if (metrics?.video_shm_format) rows.push(["Формат у SHM", metrics.video_shm_format]);
  if (reason) rows.push(["Причина переходу на CPU", reason]);
  return rows;
}
