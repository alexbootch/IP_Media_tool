import { appendField, selectField } from "/assets/node-fields.js";

/** Keep one expandable, on-demand MJPEG stream and its channel peaks in the card. */
function mountPreview(container, { nodeId, request, viewState, imageAlt }) {
  const panel = document.createElement("details");
  panel.className = "node-udp-ts-input__preview-panel";
  panel.open = Boolean(viewState.previewOpen);
  const summary = document.createElement("summary");
  summary.textContent = "Прев’ю";
  const frame = document.createElement("div");
  frame.className = "node-udp-ts-input__preview-frame";
  const image = document.createElement("img");
  image.alt = imageAlt;
  image.hidden = true;
  const status = document.createElement("span");
  status.textContent = "Очікує сигнал";
  status.setAttribute("role", "status");
  frame.append(image, status);
  const meters = document.createElement("div");
  meters.className = "node-udp-ts-input__preview-meters";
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
      meters.classList.toggle("node-udp-ts-input__preview-meters--wrap", peaks.length > 16);
      meters.replaceChildren();
      bars = peaks.map((_, index) => {
        const meter = document.createElement("div");
        meter.className = "node-udp-ts-input__preview-meter";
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

  /** Show the jitter buffer only for RTP. */
  function updateMode() {
    latency.parentElement.hidden = mode.value !== "rtp";
    latency.disabled = readOnly || mode.value !== "rtp";
  }

  /** Preserve edits and update protocol-specific visibility. */
  function onEdit(event) {
    dirty = true;
    if (event.target === hardware) updateGpu();
    if (event.target === mode) updateMode();
  }

  fields.addEventListener("input", onEdit);
  fields.addEventListener("change", onEdit);
  return {
    /** Serialize the receive endpoint and decoder preferences. */
    readSettings() {
      return { mode: mode.value, address: address.value.trim(), port: port.valueAsNumber,
        multicast_interface: iface.value.trim(), rtp_latency_ms: latency.valueAsNumber,
        hardware_decode: hardware.checked, jpegxs_threads: threads.valueAsNumber,
        ...(gpu.value ? { gpu_id: gpu.value } : {}) };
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
      updateGpu(settings.gpu_id ?? "");
      threads.value = settings.jpegxs_threads ?? 0;
      updateMode();
    },
    /** List adapters with verified NVDEC factories. */
    updateCapabilities(result) {
      adapters = result?.stale ? [] : (result?.adapters ?? []).filter((adapter) => adapter.decoders?.length);
      updateGpu();
    },
    /** Release this form's controls and listeners. */
    unmount() {
      fields.removeEventListener("input", onEdit);
      fields.removeEventListener("change", onEdit);
      fields.remove();
    },
  };
}

const UDP_DECODER_FALLBACK_LABELS = {
  hardware_unavailable: "Апаратний декодер недоступний",
  hardware_unsupported: "Апаратний декодер не прийняв формат потоку",
  hardware_failed: "Помилка апаратного декодування",
  hardware_timeout: "Апаратний декодер не видав кадрів вчасно",
};

/** Format this receiver's decoder statistics. */
export function sessionRows(detail, { formatNumber }) {
  const metrics = detail.status?.metrics ?? {};
  const counters = detail.session?.counters ?? {};
  const rows = [];
  if (Number.isFinite(counters.decoder_fallbacks)) rows.push(["Переходи на програмне декодування", formatNumber(counters.decoder_fallbacks)]);
  const decoder = metrics?.decoder;
  const reason = UDP_DECODER_FALLBACK_LABELS[metrics?.decoder_fallback_reason];
  if (metrics?.video_codec) rows.push(["Відеокодек", metrics.video_codec]);
  if (decoder) rows.push(["Декодер", `${metrics.decoder_hardware ? "Апаратний" : "Програмний"} · ${decoder}`]);
  if (metrics?.video_shm_format) rows.push(["Формат у SHM", metrics.video_shm_format]);
  if (reason) rows.push(["Причина переходу на CPU", reason]);
  return rows;
}
