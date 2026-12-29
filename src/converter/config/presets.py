"""Portable graph snapshots and permission-aware replacement plans."""

import hashlib
import json

from converter.config.validation import ConfigError, canonical_id
from converter.security.graph_access import can_add_node_type, manages_node


MAX_PRESET_BYTES = 1_048_576
MAX_PRESET_NODES = 256
PRESET_FIELDS = ("id", "type", "settings_version", "name", "position", "settings", "connections")
CONFIG_FIELDS = ("name", "settings", "settings_version")


def capture_preset(name, configs):
    """Capture editable graph fields, leaving out account, revision and secret metadata."""
    return {"schema_version": 1, "name": name,
            "nodes": [{key: config[key] for key in PRESET_FIELDS} for config in configs]}


def validate_preset(document, schemas):
    """Validate portable structure and ensure all links stay inside the snapshot."""
    if (not isinstance(document, dict) or set(document) != {"schema_version", "name", "nodes"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or not isinstance(document["name"], str) or not 1 <= len(document["name"].strip()) <= 100
            or len(document["name"]) > 100
            or not isinstance(document["nodes"], list) or len(document["nodes"]) > MAX_PRESET_NODES):
        raise ConfigError("invalid_preset", "Очікується пресет версії 1 з назвою та щонайбільше 256 нодами.")
    configs = {}
    for item in document["nodes"]:
        if not isinstance(item, dict) or set(item) != set(PRESET_FIELDS):
            raise ConfigError("invalid_preset", "Пресет містить неповну ноду або сторонні поля.")
        config = {**item, "schema_version": 1, "revision": 1, "secret_refs": {}}
        schemas.validate("node-config", config)
        node_id = canonical_id(config["id"])
        if node_id in configs:
            raise ConfigError("invalid_preset", "Ідентифікатори нод у пресеті повторюються.")
        configs[node_id] = config
    for config in configs.values():
        for link in config["connections"].values():
            if canonical_id(link["source_node_id"]) not in configs:
                raise ConfigError("invalid_preset", f"У пресеті бракує джерела для ноди «{config['name']}».")
    return configs


def source_label(graph, link):
    """Describe an edge endpoint for the preset review."""
    if link is None:
        return "від’єднано"
    source_id = link["source_node_id"]
    return f"{graph.get(source_id, {}).get('name', source_id)} · {link['source_port_id']}"


def plan_preset(document, current, actor, modules):
    """Build an exact replacement and authorize each change before any write."""
    desired = validate_preset(document, modules.schemas)
    updates, changes = {}, []
    removed = sorted(current.keys() - desired.keys())
    for node_id in removed:
        previous = current[node_id]
        if not manages_node(actor, previous):
            raise ConfigError("forbidden", f"Немає дозволу видаляти ноду «{previous['name']}».", 403)
        changes.append({"kind": "remove", "name": previous["name"]})
    for node_id, candidate in desired.items():
        previous = current.get(node_id)
        if previous is None:
            if not can_add_node_type(actor, candidate["type"]):
                raise ConfigError("forbidden", f"Немає дозволу додавати тип «{candidate['type']}».", 403)
            candidate["created_by"] = actor["id"]
            updates[node_id] = candidate
            changes.append({"kind": "add", "name": candidate["name"]})
        else:
            if candidate["type"] != previous["type"]:
                raise ConfigError("invalid_preset", f"Тип ноди «{previous['name']}» відрізняється від пресета.", 409)
            config_fields = [key for key in CONFIG_FIELDS if candidate[key] != previous[key]]
            if config_fields and not manages_node(actor, previous):
                raise ConfigError("forbidden", f"Немає дозволу змінювати конфігурацію ноди «{previous['name']}».", 403)
            for key in (*config_fields, "position"):
                if candidate[key] != previous[key]:
                    changes.append({"kind": key, "name": previous["name"]})
            old_links, new_links = previous["connections"], candidate["connections"]
            for port in sorted(old_links.keys() | new_links.keys()):
                before, after = old_links.get(port), new_links.get(port)
                if before != after:
                    changes.append({"kind": "connections", "name": previous["name"], "port": port,
                                    "before": source_label(current, before), "after": source_label(desired, after)})
            saved = {**previous, **{key: candidate[key] for key in (*CONFIG_FIELDS, "position", "connections")}}
            if saved != previous:
                saved["revision"] += 1
                updates[node_id] = saved
            desired[node_id] = saved
        modules.validate_config(desired[node_id])
    errors = [item for item in modules.validate_graph(desired) if item["severity"] == "error"]
    if errors:
        raise ConfigError("invalid_graph", "Пресет містить несумісні з’єднання або цикл.", issues=errors)
    revision_data = [document, sorted((key, config["revision"]) for key, config in current.items())]
    token = hashlib.sha256(json.dumps(revision_data, sort_keys=True).encode()).hexdigest()
    return updates, removed, changes, token
