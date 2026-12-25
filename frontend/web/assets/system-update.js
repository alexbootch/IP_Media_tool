import { showError } from "/assets/api.js";

const endpoint = "/api/system/update";
const messages = {
  idle: "Оновлення можна запустити вручну.",
  queued: "Запит прийнято. Очікуємо запуску оновлення…",
  running: "Оновлення триває. Перевіряємо, коли сервіс знову стане доступним…",
  succeeded: "Оновлення завершено. Встановлено актуальну версію.",
  failed: "Оновлення не завершилося. Перевірте /opt/ip-media-tool/logs/update.log на сервері.",
  unavailable: "Служба оновлення недоступна.",
  checking: "Перевіряємо доступні збірки на GitHub…",
  available: "Доступна нова збірка.",
  current: "Новішої сумісної збірки поки немає.",
};

/** Bind the administrator's update action and keep the dialog current across the restart. */
export function initializeSystemUpdate({ request, role }) {
  if (role !== "admin") return;
  const button = document.getElementById("system-update-button");
  const dialog = document.getElementById("system-update-dialog");
  const submit = document.getElementById("system-update-start");
  const status = document.getElementById("system-update-status");
  const error = document.getElementById("system-update-error");
  const description = document.getElementById("system-update-description");
  let pageRevision;
  let reload = false;
  let watching = false;
  let posting = false;
  let timeout;
  let revision = 0;

  /** Render the reported result and allow a reload when a newer release is serving. */
  function render(result) {
    pageRevision ??= result.revision;
    const windows = result.platform === "windows";
    reload = result.revision !== pageRevision && (windows || result.state === "succeeded");
    watching = !reload && ["queued", "running", "checking"].includes(result.state);
    if (windows) {
      description.textContent = "Оновлення перезапустить застосунок і зупинить активні ноди. Після перезапуску ноди потрібно запустити вручну.";
    }
    status.textContent = reload ? messages.succeeded : result.message || messages[result.state];
    if (windows && !reload && result.state === "available" && result.target_revision) {
      status.textContent = `Доступна версія ${result.target_revision.slice(0, 12)}. Встановлена версія ${result.revision.slice(0, 12)}.`;
    }
    submit.disabled = posting || (!reload && !result.can_start);
    submit.textContent = reload ? "Перезавантажити сторінку" : "Запустити оновлення";
  }

  /** Fetch status and retry the read while the updater may be restarting the web service. */
  async function poll(expected) {
    clearTimeout(timeout);
    try {
      const result = await request(endpoint, { signal: AbortSignal.timeout(7000) });
      if (!dialog.open || expected !== revision) return;
      showError(error);
      render(result);
    } catch (failure) {
      if (!dialog.open || expected !== revision) return;
      if (watching && !failure.status) status.textContent = "Очікуємо відновлення вебінтерфейсу…";
      else {
        watching = false;
        showError(error, failure.message);
      }
    }
    if (watching && dialog.open && expected === revision) timeout = setTimeout(() => poll(expected), 2000);
  }

  /** Open the confirmation dialog and read the latest state before enabling the action. */
  function open() {
    if (dialog.open) return;
    showError(error);
    status.textContent = "Перевіряємо стан оновлення…";
    submit.disabled = true;
    dialog.showModal();
    void poll(++revision);
  }

  /** Stop polling when the operator leaves the dialog. */
  function close() {
    ++revision;
    clearTimeout(timeout);
  }

  /** Start one manual update and keep polling after a transient HTTP disconnect. */
  async function start() {
    if (posting || submit.disabled) return;
    if (reload) {
      window.location.reload();
      return;
    }
    const expected = ++revision;
    posting = true;
    watching = true;
    submit.disabled = true;
    showError(error);
    status.textContent = "Передаємо запит службі оновлення…";
    let checkStatus = true;
    try {
      const result = await request(endpoint, { method: "POST", signal: AbortSignal.timeout(9000) });
      if (dialog.open && expected === revision) render(result);
    } catch (failure) {
      if (dialog.open && expected === revision && failure.status && failure.status !== 409) {
        watching = false;
        checkStatus = false;
        showError(error, failure.message);
        submit.disabled = false;
        status.textContent = "";
      }
    } finally {
      posting = false;
      if (dialog.open && checkStatus) void poll(revision);
    }
  }

  button.addEventListener("click", open);
  dialog.addEventListener("close", close);
  submit.addEventListener("click", start);
  button.hidden = false;
}
