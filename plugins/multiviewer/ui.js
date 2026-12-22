import { appendField, selectField } from "/assets/node-fields.js";

/** Create an integer setting with the bounds declared in the node schema. */
function numberInput(min, max, step = 1) {
  const input = document.createElement("input");
  Object.assign(input, { type: "number", min: String(min), max: String(max), step: String(step), required: true });
  return input;
}

/** Show only the canvas and stream settings for this node. */
export function mount(container, { readOnly, manifest }) {
  const group = manifest.input_port_groups[0];
  const form = document.createElement("div");
  form.className = "node-multiviewer__fields";
  const inputs = appendField(form, "Кількість входів", numberInput(1, group.count), { readOnly });
  const size = appendField(form, "Розмір кадру", selectField([["720p", "720p"], ["1080p", "1080p"]], "1080p"), { readOnly });
  const fps = appendField(form, "Кадрів за секунду", selectField([["25", "25"], ["30", "30"], ["50", "50"], ["60", "60"]], "50"), { readOnly });
  const bitrate = appendField(form, "Бітрейт, кбіт/с", numberInput(250, 50000), { readOnly });
  container.append(form);
  return {
    /** Return the canvas settings after checking the numeric fields. */
    readSettings() {
      if (!readOnly && (!inputs.validity.valid || !bitrate.validity.valid)) {
        throw new Error(`Вкажіть від 1 до ${group.count} входів і бітрейт від 250 до 50 000 кбіт/с.`);
      }
      return { input_count: inputs.valueAsNumber, video_size: size.value, fps: Number(fps.value), bitrate_kbps: bitrate.valueAsNumber };
    },
    /** Restore saved values or initialize a new multiviewer. */
    updateConfig(config) {
      const settings = config?.settings ?? {};
      inputs.value = settings.input_count ?? group.default_count;
      size.value = settings.video_size ?? "1080p";
      fps.value = settings.fps ?? 50;
      bitrate.value = settings.bitrate_kbps ?? 4000;
    },
    /** Accept capability refreshes without replacing the settings draft. */
    updateCapabilities() {},
    /** Remove the form owned by this module. */
    unmount() { form.remove(); },
  };
}

/** Provide the browser link and active tile count on the graph card. */
export function mountCard(container, { config, request, canEdit }) {
  const row = document.createElement("div");
  row.className = "node-multiviewer__playback";
  const link = document.createElement("a");
  link.href = `/watch/${encodeURIComponent(config.id)}`;
  link.target = "_blank";
  link.rel = "noopener";
  link.textContent = "Відкрити WebRTC";
  const address = document.createElement("input");
  address.type = "url";
  address.readOnly = true;
  address.value = link.href;
  address.setAttribute("aria-label", "Посилання на мультив’ювер");
  /** Select the link for copying with mouse or keyboard. */
  function selectAddress() { address.select(); }
  address.addEventListener("focus", selectAddress);
  const active = document.createElement("span");
  active.hidden = true;
  const audio = selectField([], "1");
  const audioField = document.createElement("label");
  audioField.className = "node-multiviewer__audio";
  audioField.append("Звук WebRTC", audio);
  audioField.hidden = true;
  const error = document.createElement("small");
  error.setAttribute("role", "alert");
  error.hidden = true;
  const tileCount = config.settings.input_count ?? 4;
  let instance = null;
  let revision = -1;
  let selected = 1;
  let labels = [];
  let pending = false;

  /** Switch the shared audio at the worker's next PCM block boundary. */
  async function changeAudio() {
    const target = instance;
    pending = audio.disabled = true;
    error.hidden = true;
    try {
      const applied = await request(`/api/nodes/${encodeURIComponent(config.id)}/webrtc/audio-pair`, {
        method: "POST", body: { pair: Number(audio.value) },
      });
      if (target === instance && applied.instance_id === target && applied.revision >= revision) {
        selected = applied.pair;
        revision = applied.revision;
      }
    } catch (failure) {
      if (target === instance) {
        error.textContent = failure.message;
        error.hidden = false;
      }
    } finally {
      pending = false;
      audio.value = String(selected);
      audio.disabled = !canEdit || !instance || tileCount < 2;
    }
  }

  audio.addEventListener("change", changeAudio);
  row.append(link, address, active, audioField, error);
  container.append(row);
  return {
    /** Reconcile tile labels and the selected audio route with the active worker. */
    updateStatus(worker) {
      const metrics = worker?.metrics ?? {};
      const count = metrics.live_tiles;
      active.hidden = !Number.isInteger(count);
      if (!active.hidden) active.textContent = `Джерела ${count}/${tileCount}`;
      if (instance !== (worker?.instance_id ?? null)) {
        instance = worker?.instance_id ?? null;
        revision = -1;
        error.hidden = true;
      }
      audioField.hidden = !Number.isInteger(metrics.audio_tile);
      audio.disabled = pending || !canEdit || !instance || tileCount < 2;
      if (audioField.hidden) return;
      const nextLabels = Array.from({ length: tileCount }, (_, index) => metrics[`tile_name_${index + 1}`] ?? `Джерело ${index + 1}`);
      if (nextLabels.some((label, index) => label !== labels[index])) {
        labels = nextLabels;
        audio.replaceChildren(...labels.map((label, index) => new Option(`${index + 1} · ${label}`, String(index + 1))));
      }
      if (metrics.audio_tile_revision >= revision) {
        revision = metrics.audio_tile_revision;
        selected = metrics.audio_tile;
      }
      if (!pending) audio.value = String(selected);
    },
    /** Remove the link and release its listener. */
    unmount() {
      address.removeEventListener("focus", selectAddress);
      audio.removeEventListener("change", changeAudio);
      instance = null;
      row.remove();
    },
  };
}

/** Display viewer and input statistics in the session dialog. */
export function sessionRows(detail, { formatNumber }) {
  const metrics = detail.status?.metrics ?? {};
  return [["Активні джерела", metrics.live_tiles], ["Глядачі WebRTC", metrics.webrtc_viewers],
    ["Помилки входів", metrics.input_errors]]
    .filter(([, value]) => Number.isInteger(value))
    .map(([label, value]) => [label, formatNumber(value)]);
}
