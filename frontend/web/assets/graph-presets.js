import { showError } from "/assets/api.js";

const CHANGES = {
  add: "Додати", remove: "Видалити", name: "Перейменувати", settings: "Змінити налаштування",
  settings_version: "Змінити версію налаштувань", position: "Перемістити", connections: "Змінити з’єднання",
};
const MAX_BYTES = 1048576;

/** Manage saved graph snapshots and show a review before replacing the graph. */
export function initializeGraphPresets({ request, notify, reloadGraph, canOpen }) {
  const get = (id) => document.getElementById(`graph-preset-${id}`);
  const dialog = document.getElementById("graph-presets-dialog");
  const open = document.getElementById("graph-presets-open");
  const close = document.getElementById("graph-presets-close");
  const form = get("save");
  const name = get("name");
  const list = get("list");
  const preview = get("preview");
  const exportButton = get("export");
  const remove = get("remove");
  const importButton = get("import");
  const file = get("file");
  const plan = get("plan");
  const apply = get("apply");
  const error = get("error");
  let presets = new Map();
  let confirmation = null;
  let busy = false;

  /** Keep actions consistent with the currently selected preset and pending request. */
  function paint() {
    const selected = presets.get(list.value);
    for (const control of [close, name, form.querySelector("button"), list, importButton]) control.disabled = busy;
    preview.disabled = exportButton.disabled = remove.disabled = busy || !selected;
    remove.hidden = !selected?.can_delete;
    apply.disabled = busy || confirmation?.id !== list.value;
  }

  /** Clear a preview when its selected preset is no longer current. */
  function clearPlan() {
    confirmation = null;
    plan.hidden = true;
    get("changes").replaceChildren();
  }

  /** Fetch the current library and preserve or explicitly select one entry. */
  async function refresh(selected = list.value) {
    const { presets: entries } = await request("/api/graph-presets");
    presets = new Map(entries.map((entry) => [entry.id, entry]));
    list.replaceChildren();
    if (!entries.length) list.append(new Option("Немає збережених пресетів", ""));
    for (const entry of entries) list.append(new Option(`${entry.name} · ${entry.node_count} нод`, entry.id));
    if (presets.has(selected)) list.value = selected;
    clearPlan();
  }

  /** Run one library action and surface its own error in the dialog. */
  async function run(action) {
    if (busy) return;
    busy = true;
    showError(error);
    paint();
    try {
      await action();
    } catch (failure) {
      showError(error, failure.message);
    } finally {
      busy = false;
      paint();
    }
  }

  /** Open a fresh copy of the preset library. */
  function openLibrary() {
    if (!canOpen() || dialog.open) return;
    clearPlan();
    dialog.showModal();
    void run(refresh);
  }

  /** Capture the current graph under a name entered by the user. */
  function save(event) {
    event.preventDefault();
    void run(async () => {
      const entry = await request("/api/graph-presets", { method: "POST", body: { name: name.value.trim() } });
      name.value = "";
      await refresh(entry.id);
      notify("Пресет збережено.");
    });
  }

  /** Ask the server to calculate and authorize all changes before confirmation. */
  function review() {
    const id = list.value;
    clearPlan();
    void run(async () => {
      const { changes, token } = await request(`/api/graph-presets/${id}/preview`);
      for (const change of changes) {
        const line = document.createElement("li");
        line.textContent = `${CHANGES[change.kind]} · ${change.name}`;
        if (change.port) line.append(` · ${change.port}: ${change.before} → ${change.after}`);
        get("changes").append(line);
      }
      get("notice").textContent = changes.length
        ? "Ці зміни замінять поточний граф. Для зміни з’єднань або налаштувань запущені ноди потрібно зупинити."
        : "Поточний граф уже відповідає пресету.";
      confirmation = changes.length ? { id, token } : null;
      plan.hidden = false;
    });
  }

  /** Apply the reviewed revision and refresh the graph after the server commits. */
  function applyPlan() {
    if (!confirmation || confirmation.id !== list.value) return;
    const { id, token } = confirmation;
    void run(async () => {
      try {
        await request(`/api/graph-presets/${id}/apply`, { method: "POST", body: { token } });
      } catch (failure) {
        if (failure.code === "revision_conflict") clearPlan();
        throw failure;
      }
      clearPlan();
      dialog.close();
      await reloadGraph();
      notify("Пресет завантажено в граф.");
    });
  }

  /** Validate and store the selected JSON without applying it to the graph. */
  function importFile() {
    const selected = file.files[0];
    file.value = "";
    if (!selected) return;
    void run(async () => {
      if (selected.size > MAX_BYTES) throw new Error("Файл пресета перевищує 1 МіБ.");
      const entry = await request("/api/graph-presets/import", { method: "POST", rawJson: selected });
      await refresh(entry.id);
      notify("Пресет імпортовано.");
    });
  }

  /** Download a portable JSON document using the saved preset's name. */
  function exportPreset() {
    const id = list.value;
    void run(async () => {
      const documentData = await request(`/api/graph-presets/${id}/export`);
      const url = URL.createObjectURL(new Blob([JSON.stringify(documentData, null, 2) + "\n"], { type: "application/json" }));
      const link = document.createElement("a");
      link.href = url;
      const filename = documentData.name.replace(/[<>:"/\\|?*]/g, "-");
      link.download = `${filename}.json`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
  }

  /** Delete only the library entry after explicit confirmation. */
  function deletePreset() {
    const entry = presets.get(list.value);
    if (!entry?.can_delete || !window.confirm(`Видалити пресет «${entry.name}»?`)) return;
    void run(async () => {
      await request(`/api/graph-presets/${entry.id}`, { method: "DELETE", body: {} });
      await refresh();
    });
  }

  open.addEventListener("click", openLibrary);
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
  form.addEventListener("submit", save);
  list.addEventListener("change", () => { clearPlan(); showError(error); paint(); });
  preview.addEventListener("click", review);
  apply.addEventListener("click", applyPlan);
  importButton.addEventListener("click", () => file.click());
  file.addEventListener("change", importFile);
  exportButton.addEventListener("click", exportPreset);
  remove.addEventListener("click", deletePreset);
}
