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
export function mountCard(container, { config }) {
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
  row.append(link, address, active);
  container.append(row);
  return {
    /** Update the number of visible inputs after the worker publishes status. */
    updateStatus(worker) {
      const count = worker?.metrics?.live_tiles;
      active.hidden = !Number.isInteger(count);
      if (!active.hidden) active.textContent = `Джерела ${count}/${config.settings.input_count ?? 4}`;
    },
    /** Remove the link and release its listener. */
    unmount() {
      address.removeEventListener("focus", selectAddress);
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
