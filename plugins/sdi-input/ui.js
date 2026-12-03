import { appendField, DEFAULT_DECKLINK_PROFILE, deckLinkProfileField, selectField, settingsController } from "/assets/node-fields.js";
import { mountPreview } from "/assets/node-preview.js";

/** Mount only the live SDI preview and per-channel meters on the card. */
export function mountCard(container, { config, request, viewState }) {
  return mountPreview(container, { nodeId: config.id, request, viewState, imageAlt: "Відеопрев’ю SDI" });
}

/** Build one SDI capture form and return its settings collector. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-sdi-input__fields";
  container.append(fields);
  const port = appendField(fields, "Порт DeckLink", document.createElement("select"), { readOnly });
  port.required = true;
  const profile = deckLinkProfileField(fields, readOnly);
  const channels = appendField(fields, "Вбудовані аудіоканали",
    selectField([["", "Оберіть кількість каналів"], ["2", "2"], ["8", "8"], ["16", "16"]], ""),
    { readOnly, help: "Вкажи кількість каналів генератора чи джерела SDI." });
  channels.required = true;
  const format = appendField(fields, "Формат PCM",
    selectField([["S32LE", "S32LE"], ["S16LE", "S16LE"]], "S32LE"), { readOnly });
  let measureAv;

  /** Read the current form without writing the config or changing worker state. */
  function readSettings() {
    return { persistent_id: port.value, profile: profile.value, audio_channels: Number(channels.value),
      audio_format: format.value, ...(measureAv === undefined ? {} : { measure_av: measureAv }) };
  }

  /** Load the saved capture parameters into an untouched form. */
  function applySettings(settings) {
    profile.value = settings.profile ?? DEFAULT_DECKLINK_PROFILE;
    channels.value = String(settings.audio_channels ?? "");
    format.value = settings.audio_format ?? "S32LE";
    measureAv = settings.measure_av;
  }
  return settingsController(container, fields, { port, direction: "input", readSettings, applySettings });
}
