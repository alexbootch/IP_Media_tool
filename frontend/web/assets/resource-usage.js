const decimal = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 1 });
const gpuFields = [
  ["gpu_percent", "GPU"], ["encoder_percent", "NVENC"], ["decoder_percent", "NVDEC"],
];

/** Format a percentage and preserve unavailable or warming-up samples. */
export function formatPercent(value) {
  return Number.isFinite(value) ? `${decimal.format(value)} %` : "—";
}

/** Report resident memory and total memory in binary units. */
export function formatBytes(value) {
  if (!Number.isFinite(value)) return "—";
  const mib = value / 1048576;
  return mib >= 1024 ? `${decimal.format(mib / 1024)} ГіБ` : `${decimal.format(mib)} МіБ`;
}

/** Report bytes per second as decimal megabits per second. */
function formatRate(value) {
  return Number.isFinite(value) ? `${decimal.format(value * 8 / 1000000)} Мбіт/с` : "—";
}

/** Display allocated and available video memory for a particular card. */
function formatVram(gpu) {
  if (!Number.isFinite(gpu?.vram_used_mib)) return "—";
  const used = formatBytes(gpu.vram_used_mib * 1048576);
  return Number.isFinite(gpu.vram_total_mib) ? `${used} / ${formatBytes(gpu.vram_total_mib * 1048576)}` : used;
}

/** Render rows from text without accepting markup from drivers or interfaces. */
function showRows(container, rows, emptyText) {
  const content = document.createDocumentFragment();
  for (const [name, value] of rows) {
    const row = document.createElement("p");
    const label = document.createElement("strong");
    const details = document.createElement("span");
    label.textContent = name;
    details.textContent = value;
    row.append(label, details);
    content.append(row);
  }
  if (!rows.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = emptyText;
    content.append(empty);
  }
  container.replaceChildren(content);
}

/** Compare interface activity without summing traffic counted again by bridges or bonds. */
function interfaceActivity(row) {
  return (row.rx_bytes_per_second ?? 0) + (row.tx_bytes_per_second ?? 0);
}

/** Poll shared server readings while the workspace is visible. */
export function initializeResourceUsage({ request }) {
  const panel = document.getElementById("resource-panel");
  const fields = Object.fromEntries(["cpu", "ram", "gpu", "encoder", "decoder", "vram", "network",
    "adapters", "interfaces"].map((key) => [key, document.getElementById(`resource-${key}`)]));
  let details = {};

  /** Keep the header compact and expose every GPU and interface when expanded. */
  function paint() {
    const { cpu_percent, memory, gpus = null, interfaces = null } = details;
    fields.cpu.textContent = formatPercent(cpu_percent);
    fields.ram.textContent = memory
      ? `${formatPercent(100 * memory.used_bytes / memory.total_bytes)} · ${formatBytes(memory.used_bytes)} / ${formatBytes(memory.total_bytes)}` : "—";
    for (const [index, key] of ["gpu", "encoder", "decoder"].entries()) {
      const readings = (gpus ?? []).map((gpu) => gpu[gpuFields[index][0]]).filter(Number.isFinite);
      fields[key].textContent = readings.length
        ? `${formatPercent(Math.max(...readings))}${gpus.length > 1 ? " макс." : ""}` : "—";
    }
    const measured = (gpus ?? []).filter((gpu) => Number.isFinite(gpu.vram_used_mib));
    const vram = measured.length > 1 ? {
      vram_used_mib: measured.reduce((sum, gpu) => sum + gpu.vram_used_mib, 0),
      vram_total_mib: measured.every((gpu) => Number.isFinite(gpu.vram_total_mib))
        ? measured.reduce((sum, gpu) => sum + gpu.vram_total_mib, 0) : null,
    } : measured[0];
    fields.vram.textContent = formatVram(vram) + (measured.length && measured.length < gpus.length ? " частково" : "");
    const network = (interfaces ?? []).filter((row) =>
      Number.isFinite(row.rx_bytes_per_second) || Number.isFinite(row.tx_bytes_per_second))
      .reduce((busiest, row) => !busiest || interfaceActivity(row) > interfaceActivity(busiest) ? row : busiest, null);
    fields.network.textContent = network
      ? `${network.name} · ↓ ${formatRate(network.rx_bytes_per_second)} · ↑ ${formatRate(network.tx_bytes_per_second)}` : "—";
    if (!panel.open) return;
    showRows(fields.adapters, (gpus ?? []).map((gpu) => [
      gpu.pci ? `${gpu.name} · ${gpu.pci}` : gpu.name,
      [...gpuFields.map(([key, label]) => `${label} ${formatPercent(gpu[key])}`), `VRAM ${formatVram(gpu)}`].join(" · "),
    ]), gpus ? "NVIDIA GPU не знайдено." : "Телеметрія NVIDIA недоступна.");
    showRows(fields.interfaces, (interfaces ?? []).map((row) => [
      row.link_mbps ? `${row.name} · ${decimal.format(row.link_mbps)} Мбіт/с` : row.name,
      `↓ ${formatRate(row.rx_bytes_per_second)} · ↑ ${formatRate(row.tx_bytes_per_second)}`,
    ]), interfaces ? "Мережевих інтерфейсів немає." : "Мережеві лічильники недоступні.");
  }

  /** Refresh once per interval without overlapping requests or retaining failed readings. */
  async function refresh() {
    if (!document.hidden) {
      try {
        details = await request("/api/hardware/resource-usage", { signal: AbortSignal.timeout(4000) });
      } catch {
        details = {};
      }
      paint();
    }
    setTimeout(refresh, 2500);
  }

  panel.addEventListener("toggle", paint);
  void refresh();
}
