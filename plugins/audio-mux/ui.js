/** Mount the Audio Mux setting that controls how many mono input handles the graph shows. */
export function mount(container, { nodeId, readOnly, manifest }) {
  const group = manifest.input_port_groups[0];
  const label = document.createElement("label");
  label.className = "node-audio-mux__channels";
  const title = document.createElement("span");
  title.textContent = "Кількість моноканалів";
  const count = document.createElement("input");
  count.type = "number";
  count.min = "0";
  count.max = String(group.count);
  count.step = "1";
  count.required = true;
  count.disabled = readOnly;
  const hint = document.createElement("p");
  hint.className = "node-audio-mux__hint muted";
  hint.id = `audio-mux-channels-${nodeId}`;
  hint.textContent = "Порожні входи видають тишу на своїх позиціях. Позначте канали, яким потрібне гаряче перемикання або синхронізація з іншим джерелом.";
  count.setAttribute("aria-describedby", hint.id);
  label.append(title, count);
  const channels = document.createElement("fieldset");
  channels.className = "node-audio-mux__active";
  channels.disabled = readOnly;
  const legend = document.createElement("legend");
  legend.textContent = "Активні канали";
  const choices = document.createElement("div");
  channels.append(legend, choices);
  container.append(label, hint, channels);
  let selected = new Set();

  /** Render a checkbox for each configured channel while retaining the current selections. */
  function renderChannels() {
    if (count.value === "" || (!readOnly && !count.validity.valid)) return;
    choices.replaceChildren();
    channels.hidden = count.valueAsNumber === 0;
    for (let index = 1; index <= count.valueAsNumber; index += 1) {
      const option = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.checked = selected.has(index);
      /** Record the operator's choice for this channel only. */
      input.addEventListener("change", () => {
        if (input.checked) selected.add(index);
        else selected.delete(index);
      });
      option.append(input, `Audio ${index}`);
      choices.append(option);
    }
  }

  count.addEventListener("input", renderChannels);
  return {
    /** Read the enabled count without changing any existing graph connections. */
    readSettings() {
      if (!count.validity.valid && !readOnly) throw new Error(`Вкажіть цілу кількість моноканалів від 0 до ${group.count}.`);
      return { audio_channels: count.valueAsNumber,
        active_channels: [...selected].filter((index) => index <= count.valueAsNumber).sort((a, b) => a - b) };
    },
    /** Restore the saved count or use the manifest's default for a new instance. */
    updateConfig(config) {
      count.value = config?.settings?.audio_channels ?? group.default_count;
      selected = new Set(config?.settings?.active_channels ?? []);
      renderChannels();
    },
    /** Accept capability updates; this module has no hardware settings. */
    updateCapabilities() {},
    /** Remove the form owned by this module. */
    unmount() { label.remove(); hint.remove(); channels.remove(); },
  };
}
