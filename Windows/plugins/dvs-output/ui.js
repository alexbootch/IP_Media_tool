/** Select an available physical DVS playback channel or adjacent pair. */
export function mount(container, { nodeId, readOnly, request }) {
  const row = document.createElement("div");
  row.className = "node-dvs-output__fields";
  const channelCount = document.createElement("select");
  channelCount.add(new Option("Моно", "1"));
  channelCount.add(new Option("Стерео", "2"));
  const channels = document.createElement("select");
  const status = document.createElement("p");
  status.className = "field-help";
  status.setAttribute("role", "status");

  /** Create one compact field with an associated native label. */
  function field(name, control) {
    const label = document.createElement("label");
    const title = document.createElement("span");
    title.textContent = name;
    label.append(title, control);
    return label;
  }

  row.append(field("Розкладка", channelCount), field("Канали DVS", channels));
  container.append(row, status);
  let inventory = null;
  let config = null;
  let occupied = new Set();
  let disposed = false;
  channelCount.disabled = readOnly;
  channels.disabled = true;

  /** Rebuild only contiguous, unreserved mono or stereo choices. */
  function paint(preferred) {
    const count = Number(channelCount.value);
    channels.replaceChildren(new Option("Обери канали", ""));
    const devices = Object.values(inventory?.devices ?? {});
    const available = new Set(devices.flatMap((device) => device.playback));
    const starts = [...available].sort((a, b) => a - b).filter((first) =>
      Array.from({ length: count }, (_, offset) => first + offset).every((id) => available.has(id) && !occupied.has(id))
    );
    for (const first of starts) {
      channels.add(new Option(count === 1 ? String(first) : `${first} + ${first + 1}`, String(first)));
    }
    const saved = config?.settings;
    if (saved?.channel_count === count && saved.first_channel === preferred && !starts.includes(preferred)) {
      const label = count === 1 ? String(preferred) : `${preferred} + ${preferred + 1}`;
      channels.add(new Option(`${label} · збережено`, String(preferred)));
    }
    channels.value = String(preferred);
    if (channels.selectedIndex < 0) channels.selectedIndex = 0;
    channels.disabled = readOnly || channels.options.length < 2;
    status.textContent = inventory?.error ?? (inventory
      ? (inventory.mode ? `Активна сесія · ${inventory.mode}` : starts.length ? "" : "Немає вільних каналів.")
      : "Перевіряємо канали DVS…");
  }

  /** Recalculate legal channel starts after changing mono or stereo. */
  function changeCount() { paint(Number(channels.value)); }

  /** Fetch hardware inventory and reservations without touching the saved settings. */
  async function load() {
    try {
      const [hardware, graph] = await Promise.all([request("/api/hardware/dvs"), request("/api/nodes")]);
      if (disposed) return;
      inventory = hardware;
      occupied = new Set(graph.nodes.filter((node) => node.type === "dvs-output" && node.id !== nodeId)
        .flatMap((node) => Array.from({ length: node.settings.channel_count }, (_, i) => node.settings.first_channel + i)));
    } catch {
      if (disposed) return;
      inventory = { error: "Не вдалося прочитати канали DVS." };
    }
    paint(Number(channels.value) || config?.settings.first_channel);
  }

  channelCount.addEventListener("change", changeCount);
  void load();
  return {
    /** Return only the physical selection and channel count. */
    readSettings() {
      const first = Number(channels.value);
      if (!first) throw new Error("Обери доступні канали DVS.");
      return { first_channel: first, channel_count: Number(channelCount.value) };
    },
    /** Restore selections without treating runtime inventory as saved data. */
    updateConfig(value) {
      config = value;
      channelCount.value = String(value?.settings.channel_count ?? 1);
      paint(value?.settings.first_channel);
    },
    /** Hardware options are loaded from the Windows DVS session. */
    updateCapabilities() {},
    /** Detach controls and ignore late inventory responses. */
    unmount() { disposed = true; row.remove(); status.remove(); },
  };
}
