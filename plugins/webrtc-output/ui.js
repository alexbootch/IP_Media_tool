import { gopField, numberInput, VIDEO_MODES } from "/assets/mpegts-encoder-fields.js";
import { mountNvencSettings } from "/assets/nvenc-encoder-fields.js";

/** Limit choices to progressive browser-compatible 8-bit 4:2:0 AVC. */
function browserModes(modes) {
  const profiles = ["constrained-baseline", "baseline", "main", "high"];
  return modes.filter(({ profile }) => profiles.includes(profile))
    .map(({ profile, formats }) => ({ profile, formats: formats.filter(({ format }) => format === "NV12") }))
    .filter(({ formats }) => formats.length);
}

/** Mount the common NVENC editor with defaults for low-latency playback. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-webrtc-output__fields";
  container.append(fields);
  const nvenc = mountNvencSettings(fields, {
    codec: "h264", readOnly, modeChoices: VIDEO_MODES, numberInput, gopField, filterModes: browserModes,
    defaults: { video_profile: "constrained-baseline", bitrate_kbps: 4000, preset: "p1",
      tune: "ultra-low-latency", gop_seconds: 0.5 },
  });
  let dirty = false;

  /** Preserve settings edits while the graph receives updates. */
  function onEdit(event) {
    dirty = true;
    nvenc.onEdit(event.target);
  }
  fields.addEventListener("input", onEdit);
  fields.addEventListener("change", onEdit);

  return {
    /** Return only NVENC controls supported by the selected GPU. */
    readSettings() {
      return nvenc.readSettings();
    },
    /** Load the saved settings or the defaults for a new output. */
    updateConfig(config) {
      if (dirty) return;
      const settings = config?.settings ?? {};
      nvenc.updateConfig({ ...settings, bitrate_kbps: settings.bitrate_kbps ?? settings.video_bitrate_kbps });
    },
    /** Populate device-supported modes when the graph receives GPU capabilities. */
    updateCapabilities(capabilities) {
      nvenc.updateCapabilities(capabilities);
    },
    /** Release this settings panel. */
    unmount() {
      fields.removeEventListener("input", onEdit);
      fields.removeEventListener("change", onEdit);
      fields.remove();
    },
  };
}

/** Expose the stable browser player URL directly on the node card. */
export function mountCard(container, { config }) {
  const row = document.createElement("div");
  row.className = "node-webrtc-output__watch";
  const link = document.createElement("a");
  link.href = `/watch/${encodeURIComponent(config.id)}`;
  link.target = "_blank";
  link.rel = "noopener";
  link.textContent = "Відкрити трансляцію";
  const address = document.createElement("input");
  address.type = "url";
  address.value = link.href;
  address.readOnly = true;
  address.setAttribute("aria-label", "Посилання на трансляцію");

  /** Select the full address for copying, including on HTTP deployments. */
  const selectAddress = () => address.select();
  address.addEventListener("focus", selectAddress);
  row.append(link, address);
  container.append(row);
  return {
    /** Release the card's link and input. */
    unmount() {
      address.removeEventListener("focus", selectAddress);
      row.remove();
    },
  };
}
