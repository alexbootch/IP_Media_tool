import { mountEncoderSettings } from "/assets/mpegts-encoder-fields.js";

/** Mount NVENC H.265 settings for this node with the GPU's supported modes. */
export function mount(container, context) {
  return mountEncoderSettings(container, context, "hevc", true);
}
