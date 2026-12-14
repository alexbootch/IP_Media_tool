import { mountEncoderSettings } from "/assets/mpegts-encoder-fields.js";

/** Preserve the combined settings form for SRT output nodes created before the split. */
export function mount(container, context) {
  return mountEncoderSettings(container, context);
}
