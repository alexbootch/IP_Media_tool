import { mountEncoderSettings } from "/assets/mpegts-encoder-fields.js";

/** Mount the JPEG XS Encoder settings with its fixed codec and audio pairs. */
export function mount(container, context) {
  return mountEncoderSettings(container, context, "jpegxs");
}
