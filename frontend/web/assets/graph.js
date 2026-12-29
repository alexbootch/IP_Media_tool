import { showError } from "/assets/api.js";
import { formatBytes, formatPercent } from "/assets/resource-usage.js";
import { initializeGraphPresets } from "/assets/graph-presets.js";

const STATUS = {
  stopped: "Зупинено", starting: "Запуск…", stopping: "Зупинка…", running: "Працює",
  waiting_source: "Очікує джерело", waiting_signal: "Очікує сигнал", error: "Помилка воркера",
};
const SVG_NS = "http://www.w3.org/2000/svg";
const LIMIT = 100000;
const MIN_ZOOM = 0.2;
const MAX_ZOOM = 2.5;
const SESSION_COUNTER_LABELS = {
  video_frames: "Кадри відео",
  video_buffers: "Відеобуфери",
  audio_buffers: "Аудіобуфери",
  shm_drops: "Відкинуто при записі в SHM",
  shm_skipped: "Пропущено під час читання SHM",
  shm_borrowed_video: "Кадри з SHM без копіювання",
  startup_drops: "Пропущено при старті відтворення",
  late_drops: "Відкинуто через запізнення",
  capture_discontinuities: "Розриви під час захоплення",
  signal_losses: "Втрати сигналу",
  timestamp_drops: "Відкинуто через часові мітки",
  format_drops: "Відкинуто під час зміни формату",
};
const sessionNumber = new Intl.NumberFormat("uk-UA");
const sessionTime = new Intl.DateTimeFormat("uk-UA", { dateStyle: "short", timeStyle: "medium" });

/** Make a plain element, keeping server content out of HTML and CSS strings. */
function element(tag, label = "", className = "") {
  const item = document.createElement(tag);
  item.textContent = label;
  item.className = className;
  return item;
}

/** Make a button that never submits its surrounding form. */
function button(label, action, className = "button subtle") {
  const item = element("button", label, className);
  item.type = "button";
  item.addEventListener("click", action);
  return item;
}

/** Label a compact node action for both tooltips and assistive technology. */
function iconButton(symbol, label, action) {
  const item = button(symbol, action, "graph-card-action");
  item.title = label;
  item.setAttribute("aria-label", label);
  return item;
}

/** Generate a v4 ID on both HTTPS and the documented local HTTP deployment. */
function nodeId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

/** Keep a large imported coordinate from overflowing browser layout limits. */
function drawingCoordinate(value) {
  return Math.max(-LIMIT, Math.min(LIMIT, value));
}

/** Present server validation details without rendering arbitrary markup. */
function failureText(failure) {
  const detail = Array.isArray(failure.issues) ? failure.issues.slice(0, 3).map(({ path, message }) => `${path || "/"} — ${message}`).join(" · ") : "";
  const conflict = failure.code === "revision_conflict" ? " Онови граф перед повторною спробою." : "";
  return `${failure.message}${detail ? ` ${detail}` : ""}${conflict}`;
}

/** Attach the editor to the authenticated workspace and its existing APIs. */
export function initializeGraph({ request, user, notify }) {
  const $ = (id) => document.getElementById(id);
  const ui = {
    viewport: $("graph-viewport"), stage: $("graph-stage"), plane: $("graph-plane"), cards: $("graph-nodes"), edges: $("graph-edges"),
    bank: $("node-bank"), inputBank: $("node-bank-input"), processorBank: $("node-bank-processor"),
    outputBank: $("node-bank-output"), reload: $("graph-reload"),
    runtime: $("graph-runtime"), dialog: $("graph-dialog"),
    zoomIn: $("graph-zoom-in"), zoomOut: $("graph-zoom-out"), zoomReset: $("graph-zoom-reset"), zoomFit: $("graph-zoom-fit"),
    form: $("graph-form"), name: $("graph-name"), nameEdit: $("graph-name-edit"), title: $("graph-dialog-title"),
    settings: $("graph-settings"), connections: $("graph-connections"),
    moduleSettings: $("graph-module-settings"), jsonSettings: $("graph-json-settings"),
    formError: $("graph-form-error"), save: $("graph-save"), close: $("graph-dialog-close"),
    deleteDialog: $("graph-delete-dialog"), deleteForm: $("graph-delete-form"), deleteName: $("graph-delete-name"),
    deleteError: $("graph-delete-error"), deleteCancel: $("graph-delete-cancel"), deleteConfirm: $("graph-delete-confirm"),
    logDialog: $("graph-log-dialog"), logTitle: $("graph-log-title"), logLines: $("graph-log-lines"),
    logError: $("graph-log-error"), logRefresh: $("graph-log-refresh"), logClose: $("graph-log-close"),
    infoDialog: $("graph-info-dialog"), infoTitle: $("graph-info-title"), infoFields: $("graph-info-fields"),
    infoNotice: $("graph-info-notice"), infoError: $("graph-info-error"), infoClose: $("graph-info-close"),
  };
  const canReadLogs = user.role === "admin" || user.role === "operator";
  const allowedTypes = new Set(user.allowed_node_types);
  let nodes = new Map();
  let modules = new Map();
  let workers = new Map();
  let moduleIssues = [];
  let runtimeReady = false;
  let graphBusy = false;
  let deleteTarget = null;
  let pollGeneration = 0;
  let frame = 0;
  let offset = { x: 20, y: 20 };
  let selection = null;
  let edgeSelection = null;
  let editBase = null;
  let formPlacement = null;
  let drag = null;
  let bankDrag = null;
  let wire = null;
  let pan = null;
  let zoom = 1;
  let formBusy = false;
  let logView = null;
  let infoView = null;
  let moduleController = null;
  let formNodeId = null;
  let settingsRevision = 0;
  const moduleStyles = new Set();
  const commands = new Map();
  const cards = new Map();
  const cardViews = new Map();
  const bankItems = [];
  const resize = new ResizeObserver(queueEdges);
  resize.observe(ui.viewport);
  if (matchMedia("(max-width: 760px)").matches) ui.bank.open = false;

  /** Allow creation only while the runtime can persist the new config. */
  function canCreate(type) {
    return modules.get(type)?.can_create && runtimeReady && !graphBusy && !drag && !wire && !ui.dialog.open;
  }

  /** Surface diagnostics outside the workspace through the shared app toast. */
  function report(failure) {
    notify(failureText(failure), true);
  }

  /** Check whether the account manages this node's configuration. */
  function managesNode(config) {
    return user.role === "admin" || (user.role === "operator" &&
      config.created_by === user.id && allowedTypes.has(config.type));
  }

  /** Check whether the worker is inactive and its configuration is available. */
  function inactive(config) {
    const worker = workers.get(config.id);
    return runtimeReady && !graphBusy && !commands.has(config.id) && modules.has(config.type) &&
      !worker?.process_alive && !worker?.restart_pending && !["starting", "stopping"].includes(worker?.state);
  }

  /** Allow editing inactive instances managed by this account. */
  function editable(config) {
    return managesNode(config) && inactive(config);
  }

  /** Allow edits to declared live inputs while keeping the rest of the running config locked. */
  function connectionEditable(config, portId) {
    if (inactive(config)) return true;
    const worker = workers.get(config.id);
    const port = findPort(config, portId, "input");
    return Boolean(runtimeReady && !graphBusy && !commands.has(config.id) && worker?.process_alive &&
      !worker.restart_pending && ["running", "waiting_source", "waiting_signal"].includes(worker.state) &&
      (port?.hot || (port?.hot_setting && config.settings[port.hot_setting]?.includes(port.index))));
  }

  /** A canvas move is independent of the worker's current state. */
  function movable(config) {
    return runtimeReady && !graphBusy && nodes.get(config.id) === config;
  }

  /** Return the configured port or a placeholder for a missing module. */
  function findPort(config, portId, direction) {
    const module = modules.get(config?.type);
    return configuredPorts(config, module).find((port) => port.id === portId && port.direction === direction)
      ?? module?.generated_outputs?.find((port) => port.id === portId && port.direction === direction);
  }

  /** Resolve a port's display category independently of connection compatibility. */
  function portMediaKind(port) {
    if (port.contract_type === "mpeg_ts") return "mpeg-ts";
    if (port.contract_type === "raw_av") return port.media_kind ?? "av";
    return "unknown";
  }

  /** Describe the same categories in hints and accessible edge names. */
  function mediaKindLabel(kind) {
    return { av: "Відео й аудіо", video: "Відео", audio: "Аудіо", "mpeg-ts": "MPEG-TS" }[kind] ?? "";
  }

  /** Resolve the input handles enabled by this instance's configured counts. */
  function configuredPorts(config, module) {
    const declared = module?.ports ?? [];
    if (!module?.generated_inputs?.length) return declared;
    return [...declared, ...module.generated_inputs.filter((port) => {
      const count = config?.settings?.[port.count_setting] ?? port.default_count;
      return Number.isInteger(count) && port.index <= count;
    })];
  }

  /** Show generated ports once published and keep the anchors of saved connections. */
  function visiblePorts(config, module) {
    const declared = configuredPorts(config, module);
    if (!module?.generated_outputs?.length) return declared;
    const visible = new Set(workers.get(config.id)?.published_output_ports ?? []);
    for (const consumer of nodes.values()) {
      for (const link of Object.values(consumer.connections)) {
        if (link.source_node_id === config.id) visible.add(link.source_port_id);
      }
    }
    return [...declared, ...module.generated_outputs.filter((port) => visible.has(port.id))];
  }

  /** Refresh worker state and permissions without replacing cards or the open form. */
  function paintControls() {
    for (const item of bankItems) item.disabled = !canCreate(item.dataset.nodeType) && !bankDrag;
    ui.reload.disabled = graphBusy || Boolean(drag || bankDrag || wire);
    ui.zoomIn.disabled = zoom >= MAX_ZOOM || Boolean(drag || wire || bankDrag);
    ui.zoomOut.disabled = zoom <= MIN_ZOOM || Boolean(drag || wire || bankDrag);
    ui.zoomReset.disabled = Boolean(drag || wire || bankDrag);
    ui.zoomFit.disabled = !cards.size || Boolean(drag || wire || bankDrag);
    const source = selection && findPort(nodes.get(selection.id), selection.portId, "output");
    for (const [id, card] of cards) {
      const config = nodes.get(id);
      const worker = workers.get(id);
      const pending = commands.get(id);
      const state = pending === "start" ? "starting" : pending === "stop" ? "stopping" : worker?.state ?? "stopped";
      const active = worker?.process_alive || worker?.restart_pending || state === "starting" || state === "stopping";
      card.root.dataset.state = runtimeReady ? state : "unknown";
      card.status.dataset.state = state;
      const signal = state === "running" && card.root.dataset.direction === "input" ? worker?.video_signal : null;
      const detail = worker?.restart_pending ? "Очікує відновлення" : signal;
      card.status.textContent = runtimeReady ? `${STATUS[state] ?? state}${detail ? ` · ${detail}` : ""}` : "Статус недоступний";
      card.status.title = worker?.error?.message ?? card.status.textContent;
      card.dot.title = card.status.textContent;
      const usage = runtimeReady && worker?.process_alive ? worker.resources : null;
      card.resources.hidden = !usage;
      if (usage) {
        card.resources.textContent = `CPU ${formatPercent(usage.cpu_percent)} · RAM ${formatBytes(usage.rss_bytes)}`;
        if (usage.gpus?.length === 1) {
          const [gpu] = usage.gpus;
          if (Number.isFinite(gpu.gpu_percent)) card.resources.textContent += ` · GPU ${formatPercent(gpu.gpu_percent)}`;
          if (Number.isFinite(gpu.vram_used_mib)) card.resources.textContent += ` · VRAM ${formatBytes(gpu.vram_used_mib * 1048576)}`;
        } else if (usage.gpus?.length > 1) {
          card.resources.textContent += ` · GPU ×${usage.gpus.length}`;
        }
      }
      if (card.edit) {
        card.edit.title = editable(config) ? "Налаштувати" : "Переглянути";
        card.edit.setAttribute("aria-label", card.edit.title);
      }
      card.header.classList.toggle("can-move", movable(config));
      card.start.disabled = !inactive(config) || active || Boolean(drag);
      card.stop.disabled = !runtimeReady || pending === "stop" || (!active && state !== "error");
      card.remove.disabled = !editable(config) || Boolean(drag || bankDrag || wire);
      card.controls?.updateVisibility?.(!document.hidden && !$("workspace-view").hidden);
      card.controls?.updateStatus?.(runtimeReady && state === "running" ? worker : null);
      for (const port of card.ports) {
        const possible = Boolean(port.contractType && source && selection.id !== id && source.contract_type === port.contractType && connectionEditable(config, port.id));
        port.button.disabled = !runtimeReady || graphBusy || Boolean(drag) || !port.contractType || (port.direction === "input" && !possible);
        port.button.classList.toggle("is-target", port.direction === "input" && !port.button.disabled);
        if (port.disconnect) port.disconnect.disabled = !connectionEditable(config, port.id) || Boolean(drag || bankDrag || wire);
        if (port.direction === "output") port.button.setAttribute("aria-pressed", String(selection?.id === id && selection.portId === port.id));
      }
    }
  }

  /** Display config and module diagnostics from the latest server snapshot. */
  function paintDiagnostics(issues) {
    const entries = [...moduleIssues, ...issues];
    $("graph-diagnostics").hidden = !entries.length;
    $("graph-diagnostics-count").textContent = `(${entries.length})`;
    const items = document.createDocumentFragment();
    for (const { path, message } of entries) items.append(element("li", `${path} — ${message}`));
    $("graph-diagnostics-items").replaceChildren(items);
  }

  /** Position a card from model coordinates, optionally using a drag preview. */
  function positionCard(card, position) {
    card.style.left = `${drawingCoordinate(position.x) + offset.x}px`;
    card.style.top = `${drawingCoordinate(position.y) + offset.y}px`;
  }

  /** Coalesce layout updates from dragging and resizing into one frame. */
  function queueEdges() {
    if (!frame) frame = requestAnimationFrame(drawEdges);
  }

  /** Measure cards in model coordinates, independent of zoom and scrolling. */
  function contentSize() {
    let width = 0, height = 0;
    for (const { root } of cards.values()) {
      width = Math.max(width, root.offsetLeft + root.offsetWidth + 40);
      height = Math.max(height, root.offsetTop + root.offsetHeight + 40);
    }
    return { width, height };
  }

  /** Convert screen coordinates into the unscaled drawing plane. */
  function planePoint(x, y, bounds = ui.plane.getBoundingClientRect()) {
    return { x: (x - bounds.left) / zoom, y: (y - bounds.top) / zoom };
  }

  /** Hit-test the visible workspace without mistaking floating controls for the plane. */
  function overPlane(x, y) {
    return ui.viewport.contains(document.elementFromPoint(x, y));
  }

  /** Locate the center of a circular contract handle. */
  function portPoint(port, bounds) {
    const rect = port.getBoundingClientRect();
    return planePoint(rect.left + rect.width / 2, rect.top + rect.height / 2, bounds);
  }

  /** Draw one cubic curve for an entire media contract. */
  function edgePath(from, to, mediaKind, preview = false) {
    const bend = Math.max(34, Math.min(150, Math.abs(to.x - from.x) / 2));
    const path = document.createElementNS(SVG_NS, "path");
    path.dataset.mediaKind = mediaKind;
    path.setAttribute("d", `M${from.x},${from.y} C${from.x + bend},${from.y} ${to.x - bend},${to.y} ${to.x},${to.y}`);
    if (preview) {
      path.classList.add("graph-edge-preview");
      path.setAttribute("aria-hidden", "true");
    }
    return path;
  }

  /** Check the selected edge against the exact saved producer and consumer ports. */
  function matchesEdge(nodeId, portId, link) {
    return Boolean(link && edgeSelection?.nodeId === nodeId && edgeSelection.portId === portId &&
      edgeSelection.sourceNodeId === link.source_node_id && edgeSelection.sourcePortId === link.source_port_id);
  }

  /** Give one edge a wider pointer target while keeping its visible stroke thin. */
  function selectableEdge(from, to, config, portId, link, mediaKind) {
    const group = document.createElementNS(SVG_NS, "g");
    const line = edgePath(from, to, mediaKind);
    const hit = line.cloneNode();
    hit.classList.add("graph-edge-hit");
    group.classList.add("graph-edge");
    group.dataset.nodeId = config.id;
    group.dataset.portId = portId;
    group.setAttribute("role", "button");
    group.setAttribute("tabindex", "0");
    group.setAttribute("aria-keyshortcuts", "Delete");
    const route = `${nodes.get(link.source_node_id)?.name ?? "Джерело"} → ${config.name}`;
    group.setAttribute("aria-label", [route, mediaKindLabel(mediaKind)].filter(Boolean).join(" · "));
    group.append(line, hit);
    group.addEventListener("click", () => selectEdge(config, portId, link));
    /** Support selecting a focused edge with the keyboard. */
    function activate(event) {
      if (event.key !== " " && event.key !== "Enter") return;
      event.preventDefault();
      selectEdge(config, portId, link);
    }
    group.addEventListener("keydown", activate);
    return group;
  }

  /** Update selection styling without replacing the focused SVG element. */
  function paintEdgeSelection() {
    for (const edge of ui.edges.querySelectorAll(".graph-edge")) {
      const { nodeId, portId } = edge.dataset;
      const selected = matchesEdge(nodeId, portId, nodes.get(nodeId)?.connections[portId]);
      edge.classList.toggle("is-selected", selected);
      edge.setAttribute("aria-pressed", String(selected));
    }
  }

  /** Select an edge independently of the in-progress connection gesture. */
  function selectEdge(config, portId, link) {
    if (drag || bankDrag || wire || pan) return;
    selection = null;
    edgeSelection = { nodeId: config.id, portId, sourceNodeId: link.source_node_id, sourcePortId: link.source_port_id };
    paintEdgeSelection();
    paintControls();
  }

  /** Keep connected edges attached to the group when its handles are collapsed. */
  function edgeAnchor(card, key) {
    const handle = card?.anchors.get(key);
    if (!handle || handle.classList.contains("is-unresolved")) return null;
    const group = card?.portGroups.get(key);
    return group && !group.details.open ? group.anchor : handle;
  }

  /** Size the scroll surface and draw links between measured port positions. */
  function drawEdges() {
    if (frame) cancelAnimationFrame(frame);
    frame = 0;
    if (!ui.viewport.clientWidth) return;
    const size = contentSize();
    const width = Math.max(size.width, ui.viewport.clientWidth / zoom) + 180 / zoom;
    const height = Math.max(size.height, ui.viewport.clientHeight / zoom) + 180 / zoom;
    ui.plane.style.width = `${Math.ceil(width)}px`;
    ui.plane.style.height = `${Math.ceil(height)}px`;
    ui.plane.style.transform = `scale(${zoom})`;
    ui.stage.style.width = `${Math.ceil(width * zoom)}px`;
    ui.stage.style.height = `${Math.ceil(height * zoom)}px`;
    const bounds = ui.plane.getBoundingClientRect();
    const paths = document.createDocumentFragment();
    for (const config of nodes.values()) {
      for (const [targetId, link] of Object.entries(config.connections)) {
        const output = edgeAnchor(cards.get(link.source_node_id), `output:${link.source_port_id}`);
        const input = edgeAnchor(cards.get(config.id), `input:${targetId}`);
        if (!output || !input) continue;
        const targetKind = input.dataset.mediaKind;
        const mediaKind = targetKind === "audio" || targetKind === "video" ? targetKind : output.dataset.mediaKind;
        paths.append(selectableEdge(portPoint(output, bounds), portPoint(input, bounds), config, targetId, link, mediaKind));
      }
    }
    if (wire?.moved) paths.append(edgePath(portPoint(wire.button, bounds),
      planePoint(wire.x, wire.y, bounds), wire.button.dataset.mediaKind, true));
    ui.edges.replaceChildren(paths);
    paintEdgeSelection();
  }

  /** Change zoom around a screen point, keeping its model coordinates stationary. */
  function setZoom(value, x = ui.viewport.clientWidth / 2, y = ui.viewport.clientHeight / 2) {
    if (drag || bankDrag || wire || pan) return;
    const next = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, value));
    const point = { x: (ui.viewport.scrollLeft + x) / zoom, y: (ui.viewport.scrollTop + y) / zoom };
    zoom = next;
    drawEdges();
    ui.viewport.scrollLeft = point.x * zoom - x;
    ui.viewport.scrollTop = point.y * zoom - y;
    ui.zoomReset.textContent = `${Math.round(zoom * 100)}%`;
    paintControls();
  }

  /** Bring the whole configured graph into the visible workspace. */
  function fitGraph() {
    const { width, height } = contentSize();
    if (!width || !height) return;
    setZoom(Math.min(1, ui.viewport.clientWidth / width, ui.viewport.clientHeight / height), 0, 0);
    ui.viewport.scrollTo(0, 0);
  }

  /** Create a labeled port with an unresolved indicator and a stable edge anchor. */
  function appendPort(card, config, port, container = card.portList) {
    const link = port.direction === "input" ? config.connections[port.id] : null;
    const upstream = nodes.get(link?.source_node_id);
    const source = findPort(upstream, link?.source_port_id, "output");
    const unresolved = Boolean(link && (!source || source.contract_type !== port.contract_type));
    const label = `${port.name}${link ? (unresolved ? " · джерело недоступне" : " · з’єднано") : ""}`;
    let suppressClick = false;
    const item = button("", (event) => {
      if (!suppressClick || event.detail === 0) void choosePort(config, port);
      suppressClick = false;
    }, "graph-port");
    const row = element("div", label, "graph-port-row");
    row.dataset.direction = port.direction;
    item.dataset.direction = port.direction;
    item.dataset.mediaKind = portMediaKind(port);
    item.dataset.nodeId = config.id;
    item.dataset.portId = port.id;
    item.setAttribute("aria-label", label);
    item.classList.toggle("is-unresolved", unresolved);
    item.classList.toggle("is-connected", Boolean(link && !unresolved));
    const description = link ? `${upstream?.name ?? link.source_node_id} / ${source?.name ?? link.source_port_id}` : port.name;
    item.title = [description, mediaKindLabel(item.dataset.mediaKind)].filter(Boolean).join(" · ");
    row.append(item);
    const disconnect = link ? button("×", () => disconnectPort(config, port.id), "graph-port-disconnect") : null;
    if (disconnect) {
      disconnect.title = "Роз’єднати";
      disconnect.setAttribute("aria-label", `Роз’єднати ${port.name}`);
      row.append(disconnect);
    }
    if (port.direction === "input") card.controls?.mountInput?.(row, { port, sourceName: upstream?.name });
    container.append(row);
    card.ports.push({ id: port.id, direction: port.direction, contractType: port.contract_type, button: item, disconnect });
    card.anchors.set(`${port.direction}:${port.id}`, item);
    if (port.direction === "output") {
      item.addEventListener("pointerdown", (event) => {
        suppressClick = false;
        beginWire(event, config, port, item);
      });
      item.addEventListener("pointermove", moveWire);
      item.addEventListener("pointerup", (event) => { suppressClick = finishWire(event); });
      item.addEventListener("pointercancel", cancelWire);
      item.addEventListener("lostpointercapture", cancelWire);
    }
  }

  /** Add a collapsible port group with a shared anchor on the side of its handles. */
  function appendPortGroup(card, key, name, port) {
    const details = element("details", "", "graph-port-group");
    details.dataset.direction = port.direction;
    const summary = element("summary", name, "graph-port-group-summary");
    const anchor = element("span", "", "graph-port-group-anchor");
    anchor.dataset.mediaKind = portMediaKind(port);
    anchor.setAttribute("aria-hidden", "true");
    summary.append(anchor);
    details.append(summary);
    details.open = card.portGroupStates.get(key) ?? true;
    /** Retain the current view when the card is rebuilt and redraw its linked edges. */
    details.addEventListener("toggle", () => {
      if (!details.isConnected) return;
      card.portGroupStates.set(key, details.open);
      queueEdges();
    });
    card.portList.append(details);
    return { key, details, anchor };
  }

  /** Preserve each group's view when status or configuration rebuilds the handles. */
  function rememberPortGroups(card) {
    for (const { key, details } of card.portGroups.values()) card.portGroupStates.set(key, details.open);
  }

  /** Rebuild route handles while leaving the module body and any stream in place. */
  function renderPorts(card, config, module, ports = visiblePorts(config, module)) {
    rememberPortGroups(card);
    card.portList.replaceChildren();
    card.ports.length = 0;
    card.anchors.clear();
    card.portGroups.clear();
    card.renderedPortIds = ports.map((port) => port.id).join(",");
    const groups = new Map();
    for (const port of ports) {
      if (!port.collapse_group) {
        appendPort(card, config, port);
        continue;
      }
      const { id, name } = port.collapse_group;
      const key = `${port.direction}:${id}`;
      if (!groups.has(key)) groups.set(key, appendPortGroup(card, key, name, port));
      const group = groups.get(key);
      card.portGroups.set(`${port.direction}:${port.id}`, group);
      appendPort(card, config, port, group.details);
    }
    for (const id of Object.keys(config.connections)) {
      if (!card.anchors.has(`input:${id}`)) appendPort(card, config, { id, name: id, direction: "input" });
    }
  }

  /** Refresh live output handles without rebuilding cards or interrupting a wire drag. */
  function refreshPublishedPorts() {
    if (drag || bankDrag || wire) return;
    let changed = false;
    for (const card of cards.values()) {
      if (!card.module?.generated_outputs?.length) continue;
      const ports = visiblePorts(card.config, card.module);
      if (card.renderedPortIds === ports.map((port) => port.id).join(",")) continue;
      renderPorts(card, card.config, card.module, ports);
      changed = true;
    }
    if (changed) drawEdges();
  }

  /** Build cards only when configuration changes, keeping polling non-disruptive. */
  function render() {
    const previousOffset = offset;
    const previousScroll = { x: ui.viewport.scrollLeft, y: ui.viewport.scrollTop };
    offset = { x: 20, y: 20 };
    for (const config of nodes.values()) {
      offset.x = Math.max(offset.x, 20 - drawingCoordinate(config.position.x));
      offset.y = Math.max(offset.y, 20 - drawingCoordinate(config.position.y));
    }
    for (const config of nodes.values()) {
      const module = modules.get(config.type);
      const previous = cards.get(config.id);
      if (previous?.config === config && previous.module === module) {
        positionCard(previous.root, config.position);
        renderPorts(previous, config, module);
        continue;
      }
      if (previous) {
        rememberPortGroups(previous);
        previous.controls?.unmount();
        resize.unobserve(previous.root);
        previous.root.remove();
      }
      const root = element("article", "", "graph-card");
      root.dataset.nodeType = config.type;
      root.dataset.nodeId = config.id;
      root.dataset.direction = module?.kind ?? "";
      const header = element("div", "", "graph-card-header");
      const dot = element("span", "", "graph-card-dot");
      dot.setAttribute("aria-hidden", "true");
      const name = element("strong", config.name);
      name.title = config.name;
      const status = element("p", "", "graph-card-status small-text");
      const resources = element("p", "", "graph-card-resources muted small-text");
      resources.hidden = true;
      resources.title = "CPU у відсотках від усіх логічних ядер сервера. RAM — резидентна пам’ять воркера (RSS).";
      const body = element("div", "", "graph-card-body");
      body.append(element("span", module?.name ?? `${config.type} · Модуль недоступний`, "muted graph-card-type"), status, resources);
      const controlsHost = element("div", "", "graph-card-module");
      const portList = element("div", "", "graph-card-ports");
      const actions = element("div", "", "graph-card-actions");
      const edit = module?.ui.show_settings === false ? null : iconButton("⚙", "Налаштувати", () => openForm(config));
      const start = iconButton("▶", "Запустити", () => lifecycle(config, "start"));
      const stop = iconButton("■", "Зупинити", () => lifecycle(config, "stop"));
      const remove = iconButton("×", "Видалити ноду", () => confirmNodeDeletion(config));
      remove.classList.add("graph-card-delete");
      remove.hidden = !managesNode(config);
      actions.append(start, stop);
      if (edit) actions.append(edit);
      if (module?.ui.show_info !== false) actions.append(iconButton("ⓘ", "Інфо", () => openNodeInfo(config)));
      if (canReadLogs) actions.append(iconButton("≡", "Журнал", () => openNodeLog(config)));
      actions.append(remove);
      header.append(dot, name, actions);
      root.append(header, controlsHost, body, portList);
      const card = { root, header, dot, status, resources, portList, edit, start, stop, remove, config, module, ports: [], anchors: new Map(),
        portGroups: new Map(), portGroupStates: previous?.portGroupStates ?? new Map() };
      cards.set(config.id, card);
      renderPorts(card, config, module);
      header.addEventListener("pointerdown", (event) => beginDrag(event, config, card));
      header.addEventListener("pointermove", moveDrag);
      header.addEventListener("pointerup", finishDrag);
      header.addEventListener("pointercancel", cancelDrag);
      header.addEventListener("lostpointercapture", cancelDrag);
      positionCard(root, config.position);
      ui.cards.append(root);
      resize.observe(root);
      void mountCardControls(module, config, card, controlsHost);
    }
    for (const [id, card] of cards) {
      if (nodes.has(id)) continue;
      card.controls?.unmount();
      resize.unobserve(card.root);
      card.root.remove();
      cards.delete(id);
      cardViews.delete(id);
    }
    paintControls();
    drawEdges();
    ui.viewport.scrollTo(previousScroll.x + (offset.x - previousOffset.x) * zoom,
      previousScroll.y + (offset.y - previousOffset.y) * zoom);
  }

  /** Resolve only module assets listed in its validated manifest. */
  function moduleAsset(module, entry) {
    return `/assets/node-modules/${encodeURIComponent(module.type)}/${module.ui[entry]}`;
  }

  /** Load a module's scoped stylesheet on its first card or settings dialog. */
  function ensureModuleStyle(module) {
    if (moduleStyles.has(module.type)) return;
    const stylesheet = document.createElement("link");
    stylesheet.rel = "stylesheet";
    stylesheet.href = moduleAsset(module, "stylesheet");
    document.head.append(stylesheet);
    moduleStyles.add(module.type);
  }

  /** Attach an optional presentation panel independently of the settings dialog. */
  async function mountCardControls(module, config, card, host) {
    if (!module) return;
    try {
      const { mountCard } = await import(moduleAsset(module, "path"));
      if (!mountCard || cards.get(config.id) !== card) return;
      ensureModuleStyle(module);
      if (!cardViews.has(config.id)) cardViews.set(config.id, {});
      /** Merge a module's inline setting edits with the latest saved graph configuration. */
      async function saveSettings(settings) {
        const current = nodes.get(config.id);
        if (!current || !managesNode(current) || cards.get(config.id) !== card) throw new Error("Картка більше недоступна для редагування.");
        await saveConfig({ ...current, settings: { ...current.settings, ...settings } }, current);
      }
      const controller = mountCard(host, { config, request, canEdit: managesNode(config), viewState: cardViews.get(config.id), saveSettings });
      card.controls = controller;
      if (controller.mountInput) {
        renderPorts(card, config, module);
        queueEdges();
      }
      controller.updateVisibility?.(!document.hidden && !$("workspace-view").hidden);
      const worker = workers.get(config.id);
      controller.updateStatus?.(runtimeReady && worker?.state === "running" && !commands.has(config.id) ? worker : null);
    } catch {
      // The settings dialog and native node actions remain available independently of the panel.
    }
  }

  /** Read saved configs and module metadata without discarding a failed refresh. */
  async function loadGraph() {
    if (graphBusy || drag || bankDrag || wire || ui.dialog.open || ui.deleteDialog.open) return;
    graphBusy = true;
    paintControls();
    try {
      const [catalog, graph] = await Promise.all([request("/api/node-modules"), request("/api/nodes")]);
      modules = new Map(catalog.modules.map((item) => [item.type, item]));
      nodes = new Map(graph.nodes.map((item) => [item.id, item]));
      moduleIssues = catalog.diagnostics;
      selection = null;
      paintDiagnostics(graph.diagnostics);
      renderBank();
    } catch (failure) {
      report(failure);
    } finally {
      graphBusy = false;
      render();
    }
  }

  /** Poll runtime summaries without treating a failed request as stopped workers. */
  async function pollWorkers() {
    if (!document.hidden && !$("workspace-view").hidden) {
      const generation = pollGeneration;
      try {
        const current = new Map();
        let cursor = 0;
        do {
          const page = await request(`/api/workers?offset=${cursor}`, { signal: AbortSignal.timeout(7000) });
          if (generation !== pollGeneration) return;
          for (const item of page.workers) current.set(item.node_id, item);
          if (page.next_offset !== null && page.next_offset <= cursor) throw new Error("Некоректна сторінка статусів.");
          cursor = page.next_offset;
        } while (cursor !== null);
        workers = current;
        updateModuleSource();
        runtimeReady = true;
        ui.runtime.hidden = true;
        refreshPublishedPorts();
      } catch (failure) {
        if (generation !== pollGeneration) return;
        runtimeReady = false;
        ui.runtime.hidden = false;
        ui.runtime.textContent = `Runtime недоступний · ${failure.message}`;
      } finally {
        paintControls();
        if (drag && !movable(drag.config)) cancelDrag();
      }
    }
  }

  /** Open one node's journal and discard any responses from an earlier dialog. */
  function openNodeLog(config) {
    logView = { id: config.id, loading: false };
    ui.logTitle.textContent = `Журнал · ${config.name}`;
    ui.logLines.textContent = "Завантаження…";
    showError(ui.logError);
    ui.logDialog.showModal();
    void loadNodeLog();
  }

  /** Refresh only the open journal and keep the last output if a request fails. */
  async function loadNodeLog() {
    const view = logView;
    if (!view || !ui.logDialog.open || view.loading) return;
    view.loading = true;
    ui.logRefresh.disabled = true;
    try {
      const { lines } = await request(`/api/nodes/${view.id}/logs`, { signal: AbortSignal.timeout(7000) });
      if (logView !== view || !ui.logDialog.open) return;
      const text = [...lines].reverse().join("\n");
      const next = text || "У журналі ще немає подій.";
      if (ui.logLines.textContent !== next) ui.logLines.textContent = next;
      showError(ui.logError);
    } catch (failure) {
      if (logView === view && ui.logDialog.open) showError(ui.logError, failureText(failure));
    } finally {
      view.loading = false;
      if (logView === view) ui.logRefresh.disabled = false;
    }
  }

  /** Open the latest manual session for this node, including a finished session. */
  function openNodeInfo(config) {
    const module = modules.get(config.type);
    const renderer = module ? import(moduleAsset(module, "path")).then(({ sessionRows }) => sessionRows).catch(() => null) : null;
    infoView = { id: config.id, loading: false, controller: new AbortController(), renderer };
    ui.infoTitle.textContent = `Статистика сесії · ${config.name}`;
    ui.infoNotice.textContent = "Завантаження…";
    ui.infoNotice.hidden = false;
    ui.infoFields.replaceChildren();
    showError(ui.infoError);
    ui.infoDialog.showModal();
    void loadNodeInfo();
  }

  /** Render elapsed time as hours, minutes, and seconds, even for multi-day runs. */
  function formatElapsed(seconds) {
    return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
      .map((part) => String(part).padStart(2, "0")).join(":");
  }

  /** Show counters and timings from the supervisor without exposing raw caps or IDs. */
  function paintNodeInfo(detail, sessionRows) {
    const session = detail.session;
    ui.infoNotice.hidden = Boolean(session);
    ui.infoNotice.textContent = session ? "" : "Для цієї ноди ще немає статистики сесії.";
    const rows = [["Стан", STATUS[detail.state] ?? detail.state]];
    const usage = detail.process_alive ? detail.resources : null;
    if (usage) {
      rows.push(["CPU · усі логічні ядра", formatPercent(usage.cpu_percent)],
        ["RAM · RSS", formatBytes(usage.rss_bytes)]);
      for (const gpu of usage.gpus ?? []) {
        const vram = Number.isFinite(gpu.vram_used_mib) ? formatBytes(gpu.vram_used_mib * 1048576) : "—";
        rows.push([`GPU ${gpu.gpu_index}`, `${formatPercent(gpu.gpu_percent)} · NVENC ${formatPercent(gpu.encoder_percent)} · NVDEC ${formatPercent(gpu.decoder_percent)} · VRAM ${vram}`]);
      }
    }
    if (session) {
      rows.push(["Початок", sessionTime.format(new Date(session.started_at))],
        ["Тривалість сесії", formatElapsed(session.elapsed_seconds)],
        ["Перезапуски", sessionNumber.format(session.restarts)]);
      if (session.ended_at) rows.push(["Завершення", sessionTime.format(new Date(session.ended_at))]);
      if (detail.restart_count !== session.restarts) rows.push(["Спроби перезапуску", sessionNumber.format(detail.restart_count)]);
      if (detail.restart_pending) rows.push(["Відновлення", "Очікує повторного запуску"]);
      if (Number.isInteger(detail.last_exit_code)) rows.push(["Останній код завершення", detail.last_exit_code]);
      for (const [key, label] of Object.entries(SESSION_COUNTER_LABELS)) {
        const value = session.counters[key];
        if (!Number.isFinite(value)) continue;
        rows.push([label, sessionNumber.format(value)]);
      }
      if (sessionRows) rows.push(...sessionRows(detail, { formatNumber: (value) => sessionNumber.format(value), formatBytes }));
    }
    if (detail.status?.error?.message) rows.push(["Остання помилка", detail.status.error.message]);
    const contents = document.createDocumentFragment();
    for (const [label, value] of rows) contents.append(element("dt", label), element("dd", String(value)));
    ui.infoFields.replaceChildren(contents);
  }

  /** Poll only the open info dialog and abandon any result from a closed view. */
  async function loadNodeInfo() {
    const view = infoView;
    if (!view || !ui.infoDialog.open || view.loading || document.hidden) return;
    view.loading = true;
    try {
      const detail = await request(`/api/nodes/${view.id}/status`, {
        signal: AbortSignal.any([view.controller.signal, AbortSignal.timeout(7000)]),
      });
      const sessionRows = await view.renderer;
      if (infoView !== view || !ui.infoDialog.open) return;
      paintNodeInfo(detail, sessionRows);
      showError(ui.infoError);
    } catch (failure) {
      if (infoView === view && ui.infoDialog.open) {
        ui.infoNotice.hidden = true;
        showError(ui.infoError, failureText(failure));
      }
    } finally {
      view.loading = false;
    }
  }

  /** Schedule the next status poll only after the current one finishes. */
  async function pollLoop() {
    try { await Promise.all([pollWorkers(), loadNodeLog(), loadNodeInfo()]); }
    finally { setTimeout(pollLoop, 2500); }
  }

  /** Persist a new config or an exact revision, then redraw from the server response. */
  async function saveConfig(config, previous = null, field = null) {
    if (graphBusy) throw new Error("Зачекай завершення поточного запису.");
    graphBusy = true;
    paintControls();
    try {
      const path = previous ? `/api/nodes/${previous.id}` : "/api/nodes";
      const query = previous ? `?expected_revision=${previous.revision}` : "";
      const data = field
        ? await request(`${path}/${field}${query}`, { method: "PATCH", body: config[field] })
        : await request(path + query, { method: previous ? "PUT" : "POST", body: { ...config, revision: previous ? previous.revision + 1 : 1 } });
      nodes.set(data.node.id, data.node);
      paintDiagnostics(data.diagnostics);
      selection = null;
    } finally {
      graphBusy = false;
      render();
    }
  }

  /** Submit one explicit lifecycle command and let the next poll reconcile status. */
  async function lifecycle(config, operation) {
    if (!runtimeReady || (commands.has(config.id) && (operation !== "stop" || commands.get(config.id) === "stop"))) return;
    const pending = operation;
    commands.set(config.id, pending);
    pollGeneration += 1;
    paintControls();
    try {
      const suffix = operation === "start" ? `?expected_revision=${config.revision}` : "";
      const result = await request(`/api/nodes/${config.id}/${operation}${suffix}`, { method: "POST", body: {} });
      if (commands.get(config.id) === pending) {
        workers.set(config.id, { ...result, error: result.status?.error });
      }
    } catch (failure) {
      if (commands.get(config.id) === pending) report(failure);
    } finally {
      if (commands.get(config.id) === pending) {
        commands.delete(config.id);
        pollGeneration += 1;
        paintControls();
      }
    }
  }

  /** Select an output, then write the selected link only in its consumer config. */
  async function choosePort(config, port) {
    if (port.direction === "output") {
      edgeSelection = null;
      paintEdgeSelection();
      selection = selection?.id === config.id && selection.portId === port.id ? null : { id: config.id, portId: port.id };
      paintControls();
      return;
    }
    const source = selection && findPort(nodes.get(selection.id), selection.portId, "output");
    if (!source || selection.id === config.id || source.contract_type !== port.contract_type || !connectionEditable(config, port.id)) return;
    const connections = { ...config.connections, [port.id]: { source_node_id: selection.id, source_port_id: selection.portId } };
    try { await saveConfig({ connections }, config, "connections"); }
    catch (failure) { report(failure); }
  }

  /** Remove the whole media contract from the consumer's configuration. */
  async function disconnectPort(config, portId) {
    if (!connectionEditable(config, portId) || !config.connections[portId]) return;
    const connections = { ...config.connections };
    delete connections[portId];
    try {
      await saveConfig({ connections }, config, "connections");
      if (edgeSelection?.nodeId === config.id && edgeSelection.portId === portId) edgeSelection = null;
    }
    catch (failure) { report(failure); }
  }

  /** Build node banks from the installed module catalog. */
  function renderBank() {
    bankItems.length = 0;
    ui.inputBank.replaceChildren();
    ui.processorBank.replaceChildren();
    ui.outputBank.replaceChildren();
    const banks = { input: ui.inputBank, processor: ui.processorBank, output: ui.outputBank };
    for (const module of modules.values()) {
      const group = banks[module.kind];
      if (!group || !module.can_create) continue;
      const item = button(module.name, (event) => {
        if (event.detail !== 0) return;
        const bounds = ui.viewport.getBoundingClientRect();
        void addAtPoint(module.type, bounds.left + bounds.width / 3, bounds.top + bounds.height / 3);
      }, "node-bank-item");
      item.title = "Перетягни на робоче поле";
      item.dataset.nodeType = module.type;
      item.addEventListener("pointerdown", (event) => beginBankDrag(event, module, item));
      item.addEventListener("pointermove", moveBankDrag);
      item.addEventListener("pointerup", finishBankDrag);
      item.addEventListener("pointercancel", cancelBankDrag);
      item.addEventListener("lostpointercapture", cancelBankDrag);
      group.append(item);
      bankItems.push(item);
    }
  }

  /** Capture a bank drag consistently for mouse, pen and touch. */
  function beginBankDrag(event, module, item) {
    if (!canCreate(module.type) || bankDrag || !event.isPrimary || event.button !== 0) return;
    bankDrag = { id: event.pointerId, x: event.clientX, y: event.clientY, module, item, ghost: null };
    item.setPointerCapture(event.pointerId);
    paintControls();
  }

  /** Preview the bank item and highlight only valid drop space. */
  function moveBankDrag(event) {
    if (event.pointerId !== bankDrag?.id) return;
    if (!bankDrag.ghost) {
      if (Math.hypot(event.clientX - bankDrag.x, event.clientY - bankDrag.y) < 4) return;
      bankDrag.ghost = element("div", bankDrag.module.name, "node-bank-ghost");
      bankDrag.ghost.setAttribute("aria-hidden", "true");
      document.body.append(bankDrag.ghost);
    }
    bankDrag.ghost.style.left = `${event.clientX}px`;
    bankDrag.ghost.style.top = `${event.clientY}px`;
    ui.viewport.classList.toggle("is-drop-target", overPlane(event.clientX, event.clientY));
  }

  /** Open the node settings for a valid drop position. */
  function finishBankDrag(event) {
    if (event.pointerId !== bankDrag?.id) return;
    moveBankDrag(event);
    const type = bankDrag.module.type;
    const dropped = bankDrag.ghost && overPlane(event.clientX, event.clientY);
    cancelBankDrag(event);
    if (dropped) void addAtPoint(type, event.clientX, event.clientY);
  }

  /** Clear drag indicators without creating a node. */
  function cancelBankDrag(event) {
    if (!bankDrag || (event && event.pointerId !== bankDrag.id)) return;
    const { item, id, ghost } = bankDrag;
    bankDrag = null;
    if (item.hasPointerCapture(id)) item.releasePointerCapture(id);
    ghost?.remove();
    ui.viewport.classList.remove("is-drop-target");
    paintControls();
  }

  /** Build the initial node config for both direct drops and the settings form. */
  function newNodeConfig(module, position, id = nodeId()) {
    return { schema_version: 1, id, type: module.type, settings_version: module.settings_version,
      name: module.name, position, settings: {}, connections: {}, secret_refs: {} };
  }

  /** Create a node with defaults on drop, or open its form when settings are available. */
  async function addAtPoint(type, x, y) {
    const module = modules.get(type);
    if (!canCreate(type)) return;
    const point = planePoint(x, y);
    const position = { x: Math.round(drawingCoordinate(point.x - offset.x)), y: Math.round(drawingCoordinate(point.y - offset.y)) };
    if (module.ui.show_settings !== false) {
      openForm(null, { type, position });
      return;
    }
    try { await saveConfig(newNodeConfig(module, position)); }
    catch (failure) { report(failure); }
  }

  /** Capture an output handle until the pointer chooses a consumer port. */
  function beginWire(event, config, port, item) {
    if (wire || drag || bankDrag || pan || !event.isPrimary || event.button !== 0 || item.disabled) return;
    wire = { id: event.pointerId, source: { id: config.id, portId: port.id }, button: item,
      startX: event.clientX, startY: event.clientY, x: event.clientX, y: event.clientY, moved: false };
    item.setPointerCapture(event.pointerId);
  }

  /** Activate compatible input handles and track the preview curve. */
  function moveWire(event) {
    if (event.pointerId !== wire?.id) return;
    if (!wire.moved) {
      if (Math.hypot(event.clientX - wire.startX, event.clientY - wire.startY) < 4) return;
      wire.moved = true;
      selection = wire.source;
      paintControls();
    }
    wire.x = event.clientX;
    wire.y = event.clientY;
    queueEdges();
  }

  /** Commit a drag only when the pointer ends on a compatible input handle. */
  function finishWire(event) {
    if (event.pointerId !== wire?.id) return false;
    moveWire(event);
    const moved = wire.moved;
    const target = moved && document.elementFromPoint(event.clientX, event.clientY)?.closest(".graph-port.is-target");
    const compatible = target && !target.disabled;
    const source = wire.source;
    cancelWire(event);
    if (compatible) {
      const config = nodes.get(target.dataset.nodeId);
      const port = findPort(config, target.dataset.portId, "input");
      if (port) {
        selection = source;
        void choosePort(config, port);
      }
    }
    return moved;
  }

  /** Release the handle and remove a discarded preview. */
  function cancelWire(event) {
    if (!wire || (event && event.pointerId !== wire.id)) return;
    const { id, button: item, moved } = wire;
    wire = null;
    if (item.hasPointerCapture(id)) item.releasePointerCapture(id);
    if (moved) selection = null;
    paintControls();
    queueEdges();
  }

  /** Capture the initiating pointer and preserve the original revision for CAS. */
  function beginDrag(event, config, card) {
    if (drag || bankDrag || wire || pan || event.button !== 0 || event.target.closest("button") || !movable(config)) return;
    drag = { config, card, id: event.pointerId, x: event.clientX, y: event.clientY, left: ui.viewport.scrollLeft, top: ui.viewport.scrollTop, position: null };
    card.header.setPointerCapture(event.pointerId);
    card.root.classList.add("is-dragging");
    paintControls();
  }

  /** Show a local preview; skip writes until the pointer is released. */
  function moveDrag(event) {
    if (!drag || drag.id !== event.pointerId) return;
    const dx = (event.clientX - drag.x + ui.viewport.scrollLeft - drag.left) / zoom;
    const dy = (event.clientY - drag.y + ui.viewport.scrollTop - drag.top) / zoom;
    if (!drag.position && (Math.abs(dx) + Math.abs(dy)) * zoom < 4) return;
    const origin = drag.config.position;
    drag.position = {
      x: Math.round(Math.max(0, drawingCoordinate(origin.x) + offset.x + dx) - offset.x),
      y: Math.round(Math.max(0, drawingCoordinate(origin.y) + offset.y + dy) - offset.y),
    };
    positionCard(drag.card.root, drag.position);
    queueEdges();
  }

  /** Clear the pointer preview and commit one position update or restore it on failure. */
  async function finishDrag(event) {
    if (!drag || drag.id !== event.pointerId) return;
    moveDrag(event);
    const { config, position } = drag;
    cancelDrag(event);
    if (!position || !movable(config) || (position.x === config.position.x && position.y === config.position.y)) return;
    try { await saveConfig({ position }, config, "position"); }
    catch (failure) { report(failure); }
  }

  /** Cancel a pointer interaction without persisting its preview coordinates. */
  function cancelDrag(event) {
    if (!drag || (event && drag.id !== event.pointerId)) return;
    const { card, config, id } = drag;
    drag = null;
    if (card.header.hasPointerCapture(id)) card.header.releasePointerCapture(id);
    card.root.classList.remove("is-dragging");
    positionCard(card.root, config.position);
    paintControls();
    queueEdges();
  }

  /** Start panning only when the pointer is on an empty part of the canvas. */
  function beginPan(event) {
    if (drag || bankDrag || wire || pan || !event.isPrimary || event.button !== 0 || event.target.closest(".graph-card, .graph-edge")) return;
    selection = null;
    edgeSelection = null;
    paintEdgeSelection();
    paintControls();
    pan = { id: event.pointerId, x: event.clientX + ui.viewport.scrollLeft, y: event.clientY + ui.viewport.scrollTop };
    ui.viewport.setPointerCapture(event.pointerId);
    ui.viewport.classList.add("is-panning");
  }

  /** Pan by translating screen movement into scroll offsets. */
  function movePan(event) {
    if (event.pointerId !== pan?.id) return;
    ui.viewport.scrollTo(pan.x - event.clientX, pan.y - event.clientY);
  }

  /** Release the canvas pointer without altering any node positions. */
  function endPan(event) {
    if (!pan || (event && event.pointerId !== pan.id)) return;
    const { id } = pan;
    pan = null;
    if (ui.viewport.hasPointerCapture(id)) ui.viewport.releasePointerCapture(id);
    ui.viewport.classList.remove("is-panning");
  }

  /** Zoom with the wheel while keeping the graph point beneath it fixed. */
  function wheelZoom(event) {
    if (event.target.closest("select, input") || !event.deltaY) return;
    event.preventDefault();
    const bounds = ui.viewport.getBoundingClientRect();
    const delta = Math.min(120, Math.abs(event.deltaY) * (event.deltaMode === 1 ? 16 : 1));
    setZoom(zoom * Math.exp(-Math.sign(event.deltaY) * delta / 300), event.clientX - bounds.left, event.clientY - bounds.top);
  }

  /** Render one source selector per input, preserving unresolved saved references. */
  function connectionFields(config, inputs, readOnly) {
    ui.connections.replaceChildren();
    for (const port of inputs) {
      const label = element("label", `Вхід: ${port.name}`);
      const select = element("select");
      select.dataset.portId = port.id;
      select.disabled = readOnly;
      select.add(new Option("Без з’єднання", ""));
      const link = config.connections[port.id];
      const saved = link ? JSON.stringify([link.source_node_id, link.source_port_id]) : "";
      for (const upstream of nodes.values()) {
        if (upstream.id === config.id) continue;
        for (const output of visiblePorts(upstream, modules.get(upstream.type))) {
          if (output.direction === "output" && output.contract_type === port.contract_type) {
            select.add(new Option(`${upstream.name} / ${output.name}`, JSON.stringify([upstream.id, output.id])));
          }
        }
      }
      if (saved && !Array.from(select.options).some((item) => item.value === saved)) {
        select.add(new Option(`Джерело недоступне · ${link.source_node_id} / ${link.source_port_id}`, saved));
      }
      select.value = saved;
      label.append(select);
      ui.connections.append(label);
    }
  }

  /** Show the draft name in the dialog heading. */
  function displayNodeName(value) {
    ui.name.value = value;
    ui.name.hidden = true;
    ui.title.setAttribute("aria-label", value || "Нода");
    ui.nameEdit.textContent = value || "Нода";
    ui.nameEdit.setAttribute("aria-label", `Редагувати назву ноди «${value || "Нода"}»`);
    ui.nameEdit.hidden = false;
  }

  /** Replace the heading with an input when the operator activates the name. */
  function beginNodeRename() {
    if (formBusy || ui.nameEdit.disabled) return;
    ui.nameEdit.hidden = true;
    ui.name.hidden = false;
    ui.name.focus();
    ui.name.select();
  }

  /** Accept a non-empty name into the draft when editing finishes. */
  function finishNodeRename() {
    const name = ui.name.value.trim();
    if (ui.name.hidden || !name) return;
    displayNodeName(name);
  }

  /** Accept or cancel the inline edit from the keyboard without submitting the form. */
  function handleNodeNameKey(event) {
    if (event.isComposing || !["Enter", "Escape"].includes(event.key)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.key === "Escape") displayNodeName(ui.nameEdit.textContent);
    else {
      ui.name.value = ui.name.value.trim();
      finishNodeRename();
    }
    if (ui.name.hidden) ui.nameEdit.focus();
    else ui.name.reportValidity();
  }

  /** Open creation, revision-bound editing or a read-only view of the config. */
  function openForm(config = null, placement = null) {
    if (graphBusy || drag || wire || bankDrag || ui.dialog.open || (!config && !canCreate(placement?.type))) return;
    editBase = config;
    formPlacement = placement;
    formNodeId = config?.id ?? nodeId();
    const readOnly = Boolean(config && !editable(config));
    const type = config?.type ?? placement.type;
    displayNodeName(config?.name ?? modules.get(type)?.name ?? "Нода");
    ui.settings.value = JSON.stringify(config?.settings ?? {}, null, 2);
    const module = modules.get(type);
    const usesEdges = module?.kind === "output" || module?.kind === "processor";
    const inputs = usesEdges ? [] : configuredPorts(config, module).filter((port) => port.direction === "input");
    if (config && !usesEdges) {
      for (const id of Object.keys(config.connections)) {
        if (!inputs.some((port) => port.id === id)) inputs.push({ id, name: id });
      }
    }
    connectionFields(config ?? { connections: {} }, inputs, readOnly);
    for (const field of [ui.name, ui.nameEdit, ui.settings]) field.disabled = readOnly;
    ui.save.hidden = readOnly;
    showError(ui.formError);
    ui.dialog.showModal();
    paintControls();
    void showModuleSettings(config, type, readOnly);
  }

  /** Load a release module's form for this open dialog, keeping JSON as a fallback. */
  async function showModuleSettings(config, type, readOnly) {
    const revision = ++settingsRevision;
    const module = modules.get(type);
    const initialJSON = ui.settings.value;
    moduleController?.unmount();
    moduleController = null;
    ui.moduleSettings.replaceChildren();
    ui.jsonSettings.hidden = false;
    if (!module) return;
    try {
      const { mount } = await import(moduleAsset(module, "path"));
      if (typeof mount !== "function" || revision !== settingsRevision || !ui.dialog.open || ui.settings.value !== initialJSON) return;
      const container = document.createElement("div");
      container.dataset.nodeType = type;
      const controller = mount(container, { nodeId: formNodeId, readOnly, request, manifest: module });
      controller.updateConfig(config);
      ensureModuleStyle(module);
      ui.moduleSettings.replaceChildren(container);
      ui.jsonSettings.hidden = true;
      moduleController = controller;
      updateModuleSource();
      let capabilities = null;
      if (module.requirements.capabilities.some(({ provider }) => provider === "decklink")) {
        do {
          capabilities = await request("/api/hardware/decklink-capabilities", { signal: AbortSignal.timeout(7000) }).catch(() => null);
          if (revision !== settingsRevision || !ui.dialog.open) return;
          controller.updateCapabilities(capabilities);
          if (capabilities?.query_running) {
            /** Give the current startup scan time to finish without starting a new one. */
            await new Promise((resolve) => setTimeout(resolve, 1200));
          }
        } while (capabilities?.query_running && revision === settingsRevision && ui.dialog.open);
        return;
      }
      if (module.requirements.capabilities.some(({ provider }) => provider === "gpu")) {
        do {
          capabilities = await request("/api/hardware/encoder-capabilities", { signal: AbortSignal.timeout(7000) })
            .catch(() => ({ adapters: [] }));
          if (revision !== settingsRevision || !ui.dialog.open) return;
          controller.updateCapabilities(capabilities);
          if (capabilities.query_running) {
            /** Wait briefly for the existing server probe to finish. */
            await new Promise((resolve) => setTimeout(resolve, 1200));
          }
        } while (capabilities.query_running && revision === settingsRevision && ui.dialog.open);
        return;
      }
      if (revision === settingsRevision && ui.dialog.open) controller.updateCapabilities(capabilities);
    } catch {
      // Independent modules may fail to load or have only the generic JSON editor.
    }
  }

  /** Pass the connected producer's reported audio count to a settings form that uses it. */
  function updateModuleSource() {
    if (!ui.dialog.open || !moduleController?.updateSource) return;
    const source = editBase?.connections?.in;
    const channels = source && workers.get(source.source_node_id)?.audio_channels_by_port?.[source.source_port_id];
    moduleController.updateSource(channels ?? null);
  }

  /** Collect the form, preserve secret references, and let server schemas validate settings. */
  async function submitConfig(event) {
    event.preventDefault();
    if (formBusy || ui.save.hidden) return;
    const name = ui.name.value.trim();
    if (!name) {
      showError(ui.formError, "Вкажи назву ноди.");
      beginNodeRename();
      return;
    }
    formBusy = true;
    ui.save.disabled = ui.close.disabled = true;
    showError(ui.formError);
    try {
      const manifest = modules.get(editBase?.type ?? formPlacement.type);
      const draft = editBase ?? newNodeConfig(manifest, formPlacement.position, formNodeId);
      let settings;
      if (moduleController) settings = moduleController.readSettings();
      else {
        try { settings = JSON.parse(ui.settings.value); }
        catch { throw new Error("Параметри мають бути коректним JSON."); }
      }
      if (!settings || Array.isArray(settings) || typeof settings !== "object") throw new Error("Параметри мають бути JSON-об’єктом.");
      const connections = manifest.kind === "input" ? Object.create(null) : (draft.connections ?? {});
      for (const source of ui.connections.querySelectorAll("select")) {
        if (!source.value) continue;
        const [source_node_id, source_port_id] = JSON.parse(source.value);
        connections[source.dataset.portId] = { source_node_id, source_port_id };
      }
      await saveConfig({ ...draft, name, settings, connections }, editBase);
      ui.dialog.close();
    } catch (failure) {
      showError(ui.formError, failureText(failure));
    } finally {
      formBusy = false;
      ui.save.disabled = ui.close.disabled = false;
    }
  }

  /** Show the node name and retain the exact revision for confirmation. */
  function confirmNodeDeletion(config) {
    if (nodes.get(config.id) !== config || ui.dialog.open || ui.deleteDialog.open || drag || bankDrag || wire || pan || !editable(config)) return;
    deleteTarget = config;
    ui.deleteName.textContent = config.name;
    showError(ui.deleteError);
    ui.deleteDialog.showModal();
  }

  /** Delete the confirmed revision using the runtime's existing backup and graph checks. */
  async function deleteNode(event) {
    event.preventDefault();
    const config = deleteTarget;
    if (!ui.deleteDialog.open || !config || ui.deleteConfirm.disabled) return;
    if (nodes.get(config.id) !== config || !editable(config)) {
      showError(ui.deleteError, "Ноду зараз не можна видалити. Закрий підтвердження й перевір її стан.");
      return;
    }
    graphBusy = true;
    ui.deleteCancel.disabled = ui.deleteConfirm.disabled = true;
    showError(ui.deleteError);
    paintControls();
    try {
      await request(`/api/nodes/${config.id}?expected_revision=${config.revision}`, { method: "DELETE", body: {} });
      nodes.delete(config.id);
      workers.delete(config.id);
      pollGeneration += 1;
      selection = null;
      if (edgeSelection?.nodeId === config.id || edgeSelection?.sourceNodeId === config.id) edgeSelection = null;
      ui.deleteDialog.close();
      render();
    } catch (failure) {
      showError(ui.deleteError, failureText(failure));
      return;
    } finally {
      graphBusy = false;
      ui.deleteCancel.disabled = ui.deleteConfirm.disabled = false;
      paintControls();
    }
    await loadGraph();
  }

  /** Cancel a pending route gesture without modifying a consumer config. */
  function escapeGraph(event) {
    if (event.key !== "Escape" || ui.dialog.open || ui.deleteDialog.open || ui.logDialog.open || ui.infoDialog.open) return;
    cancelBankDrag();
    cancelWire();
    cancelDrag();
    endPan();
    selection = null;
    edgeSelection = null;
    paintEdgeSelection();
    paintControls();
  }

  /** Delete the selected contract through the consumer's saved configuration. */
  function deleteSelectedEdge(event) {
    if (event.key !== "Delete" || !edgeSelection || drag || wire || bankDrag || pan ||
        $("workspace-view").hidden || document.querySelector("dialog[open]") ||
        event.target?.closest?.("input, textarea, select, [contenteditable]")) return;
    const { nodeId, portId } = edgeSelection;
    const config = nodes.get(nodeId);
    if (!matchesEdge(nodeId, portId, config?.connections[portId])) return;
    event.preventDefault();
    if (graphBusy || event.repeat) return;
    if (!connectionEditable(config, portId)) {
      notify("Зупини ноду-споживача перед видаленням з’єднання.", true);
      return;
    }
    void disconnectPort(config, portId);
  }

  ui.reload.addEventListener("click", loadGraph);
  ui.zoomIn.addEventListener("click", () => setZoom(zoom * 1.25));
  ui.zoomOut.addEventListener("click", () => setZoom(zoom / 1.25));
  ui.zoomReset.addEventListener("click", () => setZoom(1));
  ui.zoomFit.addEventListener("click", fitGraph);
  ui.viewport.addEventListener("wheel", wheelZoom, { passive: false });
  ui.viewport.addEventListener("pointerdown", beginPan);
  ui.viewport.addEventListener("pointermove", movePan);
  ui.viewport.addEventListener("pointerup", endPan);
  ui.viewport.addEventListener("pointercancel", endPan);
  ui.viewport.addEventListener("lostpointercapture", endPan);
  document.addEventListener("keydown", escapeGraph);
  document.addEventListener("keydown", deleteSelectedEdge);
  document.addEventListener("visibilitychange", paintControls);
  new MutationObserver(paintControls).observe($("workspace-view"), { attributeFilter: ["hidden"] });
  ui.close.addEventListener("click", () => ui.dialog.close());
  ui.nameEdit.addEventListener("click", beginNodeRename);
  ui.name.addEventListener("blur", finishNodeRename);
  ui.name.addEventListener("keydown", handleNodeNameKey);
  ui.deleteForm.addEventListener("submit", deleteNode);
  ui.deleteCancel.addEventListener("click", () => ui.deleteDialog.close());
  ui.deleteDialog.addEventListener("cancel", (event) => { if (ui.deleteConfirm.disabled) event.preventDefault(); });
  ui.deleteDialog.addEventListener("close", () => { if (!ui.deleteDialog.open) deleteTarget = null; });
  ui.logClose.addEventListener("click", () => ui.logDialog.close());
  ui.logRefresh.addEventListener("click", loadNodeLog);
  ui.logDialog.addEventListener("close", () => { logView = null; });
  ui.infoClose.addEventListener("click", () => ui.infoDialog.close());
  ui.infoDialog.addEventListener("close", () => {
    if (ui.infoDialog.open) return;
    infoView?.controller.abort();
    infoView = null;
  });
  ui.dialog.addEventListener("cancel", (event) => { if (formBusy) event.preventDefault(); });
  ui.dialog.addEventListener("close", () => {
    settingsRevision += 1;
    moduleController?.unmount();
    moduleController = null;
    paintControls();
  });
  ui.form.addEventListener("submit", submitConfig);
  initializeGraphPresets({
    request, notify, reloadGraph: loadGraph,
    canOpen: () => !graphBusy && !drag && !bankDrag && !wire && !ui.dialog.open && !ui.deleteDialog.open,
  });
  loadGraph();
  pollLoop();
}
