import { mountEncoderSettings } from "/assets/mpegts-encoder-fields.js";

/** Mount the x264 Encoder settings with its fixed codec and audio pairs. */
export function mount(container, context) {
  return mountEncoderSettings(container, context, "h264");
}
