import { appendField, DEFAULT_DECKLINK_PROFILE, deckLinkProfileField, selectField, settingsController } from "/assets/node-fields.js";

const DEFAULT_DEINTERLACE_METHOD = "linear";
const DEINTERLACE_METHODS = [
  ["linear", "linear · лінійна інтерполяція"],
  ["yadif", "yadif · адаптивний"],
  ["tomsmocomp", "tomsmocomp · пошук руху"],
  ["greedyh", "greedyh · розширене виявлення руху"],
  ["greedyl", "greedyl · просте виявлення руху"],
  ["vfir", "vfir · вертикальне згладжування"],
  ["linearblend", "linearblend · змішування в часі"],
  ["scalerbob", "scalerbob · подвоєння рядків"],
  ["weave", "weave · поєднання полів"],
  ["weavetff", "weavetff · поєднання полів, верхнє першим"],
  ["weavebff", "weavebff · поєднання полів, нижнє першим"],
];

/** Build one SDI playout form and return its settings collector. */
export function mount(container, { readOnly }) {
  const fields = document.createElement("div");
  fields.className = "node-sdi-output__fields";
  container.append(fields);
  const port = appendField(fields, "Порт DeckLink", document.createElement("select"), { readOnly });
  port.required = true;
  const profile = deckLinkProfileField(fields, readOnly);
  const mode = appendField(fields, "Режим SDI", document.createElement("select"), { readOnly });
  mode.required = true;
  const format = appendField(fields, "Формат відео",
    selectField([["UYVY", "UYVY · 8 біт"], ["v210", "v210 · 10 біт"]], "UYVY"), { readOnly });
  const deinterlaceMethod = appendField(fields, "Метод деінтерлейсу",
    selectField(DEINTERLACE_METHODS, DEFAULT_DEINTERLACE_METHOD), {
      readOnly, help: "Застосовується, коли вихід перетворює поля джерела на прогресивні кадри.",
    });
  const delay = document.createElement("input");
  delay.type = "number";
  delay.min = "0";
  delay.max = "500";
  delay.required = true;
  appendField(fields, "Буфер відтворення, мс", delay, { readOnly });
  let capabilities;

  /** Populate modes reported for this output, retaining its existing setting if requested. */
  function refreshModes(current, preserveUnavailable = true) {
    const selected = capabilities?.ports?.find((entry) => entry.has_output &&
      entry.identity_status === "persistent" && entry.persistent_id === port.value);
    const choices = new Map();
    for (const timing of selected?.output_modes ?? []) {
      for (const nick of timing.gst_modes ?? []) {
        const fps = timing.fps_num / timing.fps_den;
        const cadence = Number.isInteger(fps) ? String(fps) : fps.toFixed(2);
        choices.set(nick, `${nick} · ${timing.width} × ${timing.height} · ${cadence} кадр/с`);
      }
    }
    let prompt = "Режими для вибраного порту недоступні";
    if (!port.value) prompt = "Спочатку оберіть порт DeckLink";
    else if (capabilities === undefined || (!capabilities?.initialized && capabilities?.query_running)) prompt = "Завантаження режимів…";
    else if (choices.size) prompt = "Оберіть режим SDI";
    if (current && preserveUnavailable && !choices.has(current)) {
      choices.set(current, `${current} · збережений режим`);
    }
    mode.replaceChildren(new Option(prompt, ""), ...Array.from(choices, ([nick, label]) => new Option(label, nick)));
    mode.value = choices.has(current) ? current : "";
  }

  /** Keep the chosen mode on a new port only when that port reports it. */
  function onPortChange() {
    refreshModes(mode.value, false);
  }

  /** Read the current form without writing the config or changing worker state. */
  function readSettings() {
    return {
      persistent_id: port.value, profile: profile.value, mode: mode.value, video_format: format.value,
      deinterlace_method: deinterlaceMethod.value, playout_delay_ms: delay.valueAsNumber,
    };
  }

  /** Load the saved playout parameters into an untouched form. */
  function applySettings(settings) {
    profile.value = settings.profile ?? DEFAULT_DECKLINK_PROFILE;
    refreshModes(settings.mode ?? "");
    format.value = settings.video_format ?? "UYVY";
    deinterlaceMethod.value = settings.deinterlace_method ?? DEFAULT_DEINTERLACE_METHOD;
    delay.value = settings.playout_delay_ms ?? 100;
  }
  const controller = settingsController(container, fields, { port, direction: "output", readSettings, applySettings });
  port.addEventListener("change", onPortChange);
  return {
    ...controller,
    /** Refresh choices from the latest DeckLink inventory. */
    updateCapabilities(snapshot) {
      capabilities = snapshot;
      controller.updateCapabilities(snapshot);
      refreshModes(mode.value);
    },
    /** Release the port listener and the common settings form. */
    unmount() {
      port.removeEventListener("change", onPortChange);
      controller.unmount();
    },
  };
}
