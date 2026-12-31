import { api } from "/assets/api.js";

const host = document.querySelector("#node-view");
const id = location.pathname.split("/").at(-1);

/** Load only the registered module's detail view and use the authenticated API. */
async function start() {
  const [config, session, catalog] = await Promise.all([
    api(`/api/nodes/${encodeURIComponent(id)}`), api("/api/session"), api("/api/node-modules"),
  ]);
  const module = catalog.modules.find((item) => item.type === config.type && item.ui.detail_view);
  if (!module) throw new Error("Окреме вікно недоступне.");
  const base = `/assets/node-modules/${encodeURIComponent(module.type)}/`;
  const stylesheet = document.createElement("link");
  stylesheet.rel = "stylesheet";
  stylesheet.href = base + module.ui.stylesheet;
  document.head.append(stylesheet);
  const { mountDetail } = await import(base + module.ui.path);
  host.dataset.nodeType = module.type;
  document.title = `${config.name} · IP Media Tool`;
  const user = session.user;
  const canManage = user.role === "admin" || (user.role === "operator" && config.created_by === user.id
    && user.allowed_node_types.includes(config.type));
  await mountDetail(host, {
    config, catalog, canManage,
    request: (path, options) => api(path, { ...options, csrf: session.csrf }),
  });
}

/** Display a recoverable page-level load failure. */
function showFailure(error) { host.textContent = error.message; }

void start().catch(showFailure);
