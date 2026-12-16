import { appendField } from "/assets/node-fields.js";

/** Mount the bitrate and viewer limit independently of the media worker. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-webrtc-output__fields";
  container.append(fields);
  const bitrate = appendField(fields, "Бітрейт відео, кбіт/с", document.createElement("input"), { readOnly });
  const viewers = appendField(fields, "Одночасних глядачів", document.createElement("input"), { readOnly });
  for (const [input, minimum, maximum] of [[bitrate, 250, 25000], [viewers, 1, 16]]) {
    input.type = "number";
    input.min = minimum;
    input.max = maximum;
    input.required = true;
  }
  let dirty = false;

  /** Preserve settings edits while the graph receives updates. */
  const markDirty = () => { dirty = true; };
  fields.addEventListener("input", markDirty);

  return {
    /** Return the limits to be saved in the node configuration. */
    readSettings() {
      if (!bitrate.checkValidity() || !viewers.checkValidity()) {
        throw new Error("Вкажіть бітрейт 250–25 000 кбіт/с і ліміт від 1 до 16 глядачів.");
      }
      return { video_bitrate_kbps: bitrate.valueAsNumber, max_viewers: viewers.valueAsNumber };
    },
    /** Load the saved settings or the defaults for a new output. */
    updateConfig(config) {
      if (dirty) return;
      bitrate.value = config?.settings?.video_bitrate_kbps ?? 4000;
      viewers.value = config?.settings?.max_viewers ?? 8;
    },
    /** The software encoder has no hardware capability controls. */
    updateCapabilities() {},
    /** Release this settings panel. */
    unmount() {
      fields.removeEventListener("input", markDirty);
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
