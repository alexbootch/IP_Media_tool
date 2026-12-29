"""Read-only plugin discovery; worker modules are never imported by control."""

import copy
from pathlib import Path

from converter.config.validation import ConfigError, canonical_id, issue, read_json
from converter.platform_layout import PLATFORM, PLATFORM_DIRECTORY


def node_entry_path(directory, filename, platform_scoped=False):
    """Resolve a declared entry in its own node directory and reject symlink escapes."""
    if platform_scoped:
        directory = directory.parents[1] / PLATFORM_DIRECTORY / "plugins" / directory.name
    path = directory / filename
    if not path.is_relative_to(directory) or path.resolve() != path or not path.is_file():
        raise ConfigError("invalid_module", f"Node entry is absent or unsafe for {PLATFORM}.")
    return path


def expand_port_groups(groups, direction):
    """Expand numbered templates into stable graph ports and attach their group metadata."""
    ports = []
    for group in groups:
        for index in range(1, group["count"] + 1):
            port = {"id": f"{group['id_prefix']}{index:02d}", "name": f"{group['name']} {index}",
                    "direction": direction, "contract_type": group["contract_type"], "required": direction == "input"}
            if "media_kind" in group:
                port["media_kind"] = group["media_kind"]
            if direction == "input":
                port.update(index=index, count_setting=group["count_setting"], default_count=group["default_count"],
                            required=group.get("required", True))
                if group.get("hot"):
                    port["hot"] = True
                if "hot_setting" in group:
                    port["hot_setting"] = group["hot_setting"]
            if group.get("collapsible"):
                port["collapse_group"] = {"id": group["id_prefix"], "name": group["name"]}
            ports.append(port)
    return ports


def configured_ports(module, config):
    """Return all outputs and only the inputs enabled by the saved settings."""
    if not module["generated_inputs"]:
        return module["ports"]
    settings = config.get("settings", {})
    ports = {port["id"]: port for port in [*module["manifest"]["ports"], *module["generated_outputs"]]}
    for port in module["generated_inputs"]:
        count = settings.get(port["count_setting"], port["default_count"])
        if type(count) is int and port["index"] <= count:
            ports[port["id"]] = port
    return ports


def live_input_ports(module, config):
    """Select the declared inputs whose connections this instance can replace while running."""
    return {port["id"] for port in configured_ports(module, config).values()
            if port.get("hot") or ("hot_setting" in port and port["index"] in config["settings"].get(port["hot_setting"], ()))}


class ModuleRegistry:
    """Keep validated module metadata and plugin-local settings schemas in memory."""

    def __init__(self, directory, schemas):
        """Initialize an empty registry; scan explicitly during application startup."""
        self.directory = Path(directory).resolve(strict=True)
        self.schemas = schemas
        self.modules = {}
        self.diagnostics = []

    def scan(self):
        """Load complete plugins, isolating invalid modules and ignoring empty placeholders."""
        modules, diagnostics = {}, []
        for directory in sorted(self.directory.iterdir()):
            if not directory.is_dir() or directory.name.startswith("."):
                continue
            if not (directory / "manifest.json").exists() and not any(directory.glob("*.py")):
                continue
            try:
                if directory.is_symlink() or not directory.resolve().is_relative_to(self.directory):
                    raise ConfigError("invalid_module", "Plugin directory must not be a symlink.")
                manifest = read_json(directory / "manifest.json")
                self.schemas.validate("node-manifest", manifest)
                if manifest["type"] != directory.name:
                    raise ConfigError("invalid_module", "Plugin type must match its directory name.")
                worker = manifest["worker"]
                worker_path = node_entry_path(directory, worker["path"], worker.get("platform_scoped", False))
                sockets = worker.get("sockets", {})
                if len(set(sockets.values())) != len(sockets):
                    raise ConfigError("invalid_module", "Worker sockets must have distinct filenames.")
                required_files = ("ui.js", "styles.css", "README.md", "config.schema.json")
                if manifest["ui"].get("player_overlay"):
                    required_files += ("player.js", "player.css")
                for name in required_files:
                    path = directory / name
                    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(directory):
                        raise ConfigError("invalid_module", "Required plugin file is absent or unsafe.")
                output_groups = manifest.get("output_port_groups", ())
                input_groups = manifest.get("input_port_groups", ())
                if sum(group["count"] for group in output_groups) > 256:
                    raise ConfigError("invalid_module", "Output groups exceed the 256-port limit.")
                if any(group["default_count"] > group["count"] for group in input_groups):
                    raise ConfigError("invalid_module", "Default input group size exceeds its limit.")
                generated_outputs = expand_port_groups(output_groups, "output")
                generated_inputs = expand_port_groups(input_groups, "input")
                declared = [*manifest["ports"], *generated_inputs, *generated_outputs]
                if sum(port["direction"] == "input" for port in declared) > 64:
                    raise ConfigError("invalid_module", "Inputs exceed the 64-connection limit.")
                ports = {port["id"]: port for port in declared}
                if len(ports) != len(declared):
                    raise ConfigError("invalid_module", "Duplicate plugin port ID.")
                directions = {port["direction"] for port in ports.values()}
                required_directions = {"input": {"output"}, "output": {"input"}, "processor": {"input", "output"}}
                if directions != required_directions[manifest["kind"]]:
                    raise ConfigError("invalid_module", "Port directions do not match plugin kind.")
                preview = manifest.get("preview")
                if preview is not None:
                    port = ports.get(preview["source_port_id"], {})
                    if port.get("direction") != "output" or port.get("contract_type") != "raw_av":
                        raise ConfigError("invalid_module", "Preview requires a declared raw A/V output port.")
                    if PLATFORM in preview.get("platforms", ("linux",)):
                        preview = {**preview, "worker_path": node_entry_path(
                            directory, preview["worker_path"], preview.get("platform_scoped", False))}
                    else:
                        preview = None
                schema, uri, store = self.schemas.plugin_schema(directory)
                modules[manifest["type"]] = {"manifest": manifest, "ports": ports, "schema": schema, "uri": uri,
                                             "store": store, "worker_path": worker_path, "preview": preview, "generated_outputs": generated_outputs,
                                             "generated_inputs": generated_inputs}
            except Exception as error:
                diagnostics.append(issue(getattr(error, "code", "invalid_module"), directory.name, "Plugin could not be registered."))
        self.modules, self.diagnostics = modules, diagnostics

    def snapshot(self):
        """Return detached metadata, never schema internals or executable workers."""
        catalog = []
        for module in self.modules.values():
            metadata = copy.deepcopy(module["manifest"])
            if module["preview"] is None:
                metadata.pop("preview", None)
            for group in ("generated_inputs", "generated_outputs"):
                if module[group]:
                    metadata[group] = copy.deepcopy(module[group])
            catalog.append(metadata)
        return {"modules": catalog, "diagnostics": copy.deepcopy(self.diagnostics), "capabilities_verified": False}

    def get(self, node_type):
        """Look up an available type without importing its worker or probing hardware."""
        if node_type not in self.modules:
            raise ConfigError("module_unavailable", "Node module is not registered.", 409)
        return self.modules[node_type]

    def get_preview(self, node_type):
        """Return the registered preview entry and source port, if available."""
        return self.modules.get(node_type, {}).get("preview")

    def get_worker_socket(self, node_type, endpoint):
        """Return the declared socket filename for this endpoint, if available."""
        module = self.modules.get(node_type)
        if module is None:
            return None
        return module["manifest"]["worker"].get("sockets", {}).get(endpoint)

    def validate_config(self, config):
        """Check the base config, canonical IDs and plugin-specific settings schema."""
        self.schemas.validate("node-config", config)
        canonical_id(config["id"])
        for connection in config["connections"].values():
            canonical_id(connection["source_node_id"])
        module = self.get(config["type"])
        if config["settings_version"] != module["manifest"]["settings_version"]:
            raise ConfigError("incompatible_version", "Plugin settings require an explicit migration.", 409)
        self.schemas.validate_schema(module["schema"], module["uri"], module["store"], config["settings"])
        for group in module["manifest"].get("input_port_groups", ()):
            count = config["settings"].get(group["count_setting"], group["default_count"])
            if type(count) is not int or not 0 <= count <= group["count"]:
                raise ConfigError("invalid_config", "Input group size exceeds its declared range.")
            if "hot_setting" in group:
                indices = config["settings"].get(group["hot_setting"], [])
                if not isinstance(indices, list) or any(type(index) is not int or not 1 <= index <= count for index in indices):
                    raise ConfigError("invalid_config", "Номери входів для гарячого перемикання виходять за налаштований діапазон.")
        ports = configured_ports(module, config)
        for port_id in config["connections"]:
            if module["ports"].get(port_id, {}).get("direction") != "input":
                raise ConfigError("invalid_connection", "Connection key is not a declared input port.")
            if port_id not in ports:
                raise ConfigError("invalid_connection", "Спочатку роз’єднайте вхідні порти, які хочете прибрати.")

    def validate_graph(self, configs):
        """Report unresolved sources and missing inputs; reject invalid edges and cycles."""
        issues, edges = [], {node_id: set() for node_id in configs}
        for node_id, config in configs.items():
            module = self.modules.get(config["type"])
            ports = configured_ports(module, config) if module is not None else {}
            if module is not None:
                for port in ports.values():
                    if port["direction"] == "input" and port["required"] and port["id"] not in config["connections"]:
                        issues.append(issue("missing_connection", f"/{node_id}/connections/{port['id']}", "Required input is not connected; start is blocked.", "warning"))
            for port_id, connection in config["connections"].items():
                path = f"/{node_id}/connections/{port_id}"
                source_id = connection["source_node_id"]
                if source_id == node_id:
                    issues.append(issue("invalid_connection", path, "A node cannot connect to itself."))
                    continue
                if source_id not in configs:
                    issues.append(issue("unresolved_connection", path, "Source node is unavailable; reference retained.", "warning"))
                    continue
                edges[source_id].add(node_id)
                source_module = self.modules.get(configs[source_id]["type"])
                if module is None or source_module is None:
                    issues.append(issue("module_unavailable", path, "Endpoint module is unavailable; start is blocked.", "warning"))
                    continue
                local = ports.get(port_id)
                source = source_module["ports"].get(connection["source_port_id"])
                if not local or local["direction"] != "input" or not source or source["direction"] != "output" or local["contract_type"] != source["contract_type"]:
                    issues.append(issue("invalid_connection", path, "Ports or contract types are incompatible."))
        degrees = {node_id: 0 for node_id in edges}
        for targets in edges.values():
            for target in targets:
                degrees[target] += 1
        pending = [node_id for node_id, degree in degrees.items() if degree == 0]
        visited = 0
        while pending:
            node_id = pending.pop()
            visited += 1
            for target in edges[node_id]:
                degrees[target] -= 1
                if degrees[target] == 0:
                    pending.append(target)
        if visited != len(edges):
            issues.append(issue("graph_cycle", "/connections", "Node connections contain a cycle."))
        return issues
