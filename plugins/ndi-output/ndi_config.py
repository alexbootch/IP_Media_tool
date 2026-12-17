"""Build the ndi-output worker's private NDI configuration."""

from ipaddress import ip_address
import re

from converter.config.validation import ConfigError


HOSTNAME_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


def valid_server(value):
    """Accept a hostname or IP address with an optional TCP port."""
    if value.startswith("["):
        match = re.fullmatch(r"\[([0-9a-fA-F:.]+)\](?::([0-9]{1,5}))?", value)
        if match is None or ":" not in match[1]:
            return False
        host, port = match.groups()
    elif value.count(":") > 1:
        host, port = value, None
    else:
        host, separator, port_text = value.partition(":")
        port = port_text if separator else None
    if port is not None and (not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
        return False
    try:
        ip_address(host)
        return True
    except ValueError:
        return all(HOSTNAME_LABEL.fullmatch(label) for label in host.removesuffix(".").split("."))


def read_list(settings, field, default, max_items, max_length):
    """Validate a list before joining values into an NDI configuration string."""
    values = settings.get(field, default)
    if not isinstance(values, list) or len(values) > max_items:
        raise ConfigError("invalid_config", f"Invalid NDI {field} list.")
    normalized = []
    for value in values:
        if not isinstance(value, str) or not value.isprintable() or "," in value:
            raise ConfigError("invalid_config", f"Invalid NDI {field} entry.")
        value = value.strip()
        if not value or len(value) > max_length:
            raise ConfigError("invalid_config", f"Invalid NDI {field} entry.")
        normalized.append(value)
    return list(dict.fromkeys(normalized))


def discovery_addresses(settings):
    """Validate addresses and return the effective server list for one NDI process."""
    enabled = settings.get("discovery_server_enabled", False)
    if type(enabled) is not bool:
        raise ConfigError("invalid_config", "Discovery Server must be enabled or disabled.")
    servers = read_list(settings, "discovery_servers", [], 8, 260)
    if (enabled and not servers) or any(not valid_server(server) for server in servers):
        raise ConfigError("invalid_config", "Specify valid Discovery Server addresses.")
    return ",".join(servers) if enabled else ""


def send_config(settings):
    """Translate the sender's isolated discovery and publication groups to native JSON."""
    addresses = discovery_addresses(settings)
    groups = ",".join(read_list(settings, "send_groups", ["Public"], 32, 128) or ["Public"])
    if len(groups.encode("utf-8")) > 248:
        raise ConfigError("invalid_config", "NDI publication groups exceed 248 UTF-8 bytes.")
    return {"ndi": {"networks": {"discovery": addresses}, "groups": {"send": groups}}}
