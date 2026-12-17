/** Add a labelled field to a module-owned form container. */
export function appendField(container, label, input, { readOnly = false, help = "" } = {}) {
  const wrapper = document.createElement("label");
  const text = document.createElement("span");
  text.textContent = label;
  input.disabled = readOnly;
  wrapper.append(text, input);
  if (help) {
    const hint = document.createElement("small");
    hint.className = "field-help";
    hint.textContent = help;
    wrapper.append(hint);
  }
  container.append(wrapper);
  return input;
}

/** Build a select with stable values and labels supplied by a node module. */
export function selectField(options, value) {
  const select = document.createElement("select");
  setOptions(select, options, value);
  return select;
}

/** Replace options while preserving the module's current value. */
function setOptions(select, options, value) {
  select.replaceChildren(...options.map(([key, label]) => new Option(label, key)));
  select.value = value;
}
