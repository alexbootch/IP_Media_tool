/** Mount the Audio Mux setting that controls how many mono input handles the graph shows. */
export function mount(container, { nodeId, readOnly, manifest }) {
  const group = manifest.input_port_groups[0];
  const fields = document.createElement("div");
  fields.className = "node-audio-mux__fields";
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
  hint.className = "field-help";
  hint.id = `audio-mux-channels-${nodeId}`;
  hint.textContent = "Порожні входи видають тишу на своїх позиціях.";
  count.setAttribute("aria-describedby", hint.id);
  label.append(title, count);
  fields.append(label, hint);
  container.append(fields);
  return {
    /** Read the enabled count without changing any existing graph connections. */
    readSettings() {
      if (!count.validity.valid && !readOnly) throw new Error(`Вкажіть цілу кількість моноканалів від 0 до ${group.count}.`);
      return { audio_channels: count.valueAsNumber };
    },
    /** Restore the saved count or use the manifest's default for a new instance. */
    updateConfig(config) { count.value = config?.settings?.audio_channels ?? group.default_count; },
    /** Accept capability updates; this module has no hardware settings. */
    updateCapabilities() {},
    /** Remove the form owned by this module. */
    unmount() { fields.remove(); },
  };
}
