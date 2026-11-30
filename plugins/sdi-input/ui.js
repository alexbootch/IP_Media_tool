import { appendField, deckLinkCardControls, selectField, settingsController } from "/assets/node-fields.js";

/** Mount the operator's frequently used SDI capture controls on the graph card. */
export function mountCard(container, { config, saveSettings, request, viewState }) {
  const fields = document.createElement("div");
  fields.className = "node-sdi-input__card";
  container.append(fields);
  const channels = appendField(fields, "PCM канали",
    selectField([["2", "2"], ["8", "8"], ["16", "16"]], String(config.settings.audio_channels)), { readOnly: true });
  const controls = deckLinkCardControls(container, fields, { config, direction: "input", saveSettings,
    controls: [{ input: channels, key: "audio_channels", parse: Number }] });
  const preview = mountPreview(container, { nodeId: config.id, request, viewState });
  return {
    ...controls,
    updateVisibility: preview.updateVisibility,
    /** Close the stream before detaching the card's controls. */
    unmount() {
      preview.unmount();
      controls.unmount();
    },
  };
}

/** Keep one expandable, on-demand MJPEG stream and its channel peaks in the card. */
function mountPreview(container, { nodeId, request, viewState }) {
  const panel = document.createElement("details");
  panel.className = "node-sdi-input__preview";
  panel.open = Boolean(viewState.previewOpen);
  const summary = document.createElement("summary");
  summary.textContent = "Прев’ю";
  const frame = document.createElement("div");
  frame.className = "node-sdi-input__frame";
  const image = document.createElement("img");
  image.alt = "Відеопрев’ю SDI";
  image.hidden = true;
  const status = document.createElement("span");
  status.textContent = "Очікує сигнал";
  status.setAttribute("role", "status");
  frame.append(image, status);
  const meters = document.createElement("div");
  meters.className = "node-sdi-input__meters";
  meters.setAttribute("aria-label", "Пікові рівні вбудованих аудіоканалів");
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
      meters.replaceChildren();
      bars = peaks.map((_, index) => {
        const meter = document.createElement("div");
        meter.className = "node-sdi-input__meter";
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
  async function poll(controller) {
    try {
      const data = await request(`${base}/preview-levels`, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(1500)]) });
      if (controller !== active) return;
      const peaks = Array.isArray(data.peaks) ? data.peaks.slice(0, 16).filter(Number.isFinite) : [];
      paintMeters(peaks);
      paintStatus(data.state);
    } catch {
      if (controller === active) {
        paintMeters([]);
        paintStatus("unavailable");
      }
    } finally {
      if (controller === active) timer = setTimeout(() => { void poll(controller); }, 200);
    }
  }

  /** Close the browser request and discard any pending meter result. */
  function stop() {
    if (!active) return;
    active.abort();
    active = null;
    clearTimeout(timer);
    image.removeAttribute("src");
    paintMeters([]);
  }

  /** Start a fresh MJPEG connection only when the panel is expanded and visible. */
  function reconcile() {
    if (!panel.open || !visible) {
      stop();
    } else if (!active) {
      active = new AbortController();
      imageFailed = false;
      paintStatus("waiting");
      image.src = `${base}/preview.mjpg`;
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
    imageFailed = true;
    paintStatus("unavailable");
  }

  panel.addEventListener("toggle", toggle);
  image.addEventListener("error", onImageError);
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
      panel.remove();
    },
  };
}

/** Build one SDI capture form and return its settings collector. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-sdi-input__fields";
  container.append(fields);
  const port = appendField(fields, "Порт DeckLink", document.createElement("select"), { readOnly });
  port.required = true;
  const channels = appendField(fields, "Вбудовані аудіоканали",
    selectField([["", "Оберіть кількість каналів"], ["2", "2"], ["8", "8"], ["16", "16"]], ""),
    { readOnly, help: "Вкажи кількість каналів генератора чи джерела SDI." });
  channels.required = true;
  const format = appendField(fields, "Формат PCM",
    selectField([["S32LE", "S32LE"], ["S16LE", "S16LE"]], "S32LE"), { readOnly });
  const measure = document.createElement("input");
  measure.type = "checkbox";
  appendField(fields, "Вимірювати A/V за спалахом та імпульсом", measure, { readOnly });

  /** Read the current form without writing the config or changing worker state. */
  function readSettings() {
    return { persistent_id: port.value, audio_channels: Number(channels.value), audio_format: format.value, measure_av: measure.checked };
  }

  /** Load the saved capture parameters into an untouched form. */
  function applySettings(settings) {
    channels.value = String(settings.audio_channels ?? "");
    format.value = settings.audio_format ?? "S32LE";
    measure.checked = settings.measure_av ?? false;
  }
  return settingsController(container, fields, { port, direction: "input", readSettings, applySettings });
}
