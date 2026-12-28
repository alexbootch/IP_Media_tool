"""Prepare an isolated NDI receive configuration and run one bounded search."""

from ipaddress import ip_address
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import BoundedSemaphore

from converter.config.validation import ConfigError
from converter.hardware.windows import PROBE_PYTHON_FLAGS


LOGGER = logging.getLogger("ip-media-tool.ndi-discovery")
SEARCHES = BoundedSemaphore(2)
SEARCH_SECONDS = 5
PROCESS_TIMEOUT = 12
MAX_SOURCES = 512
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


def receive_config(settings):
    """Translate a receiver's discovery settings to the native NDI JSON format."""
    allowed = {"discovery_server_enabled", "discovery_servers", "receive_groups"}
    if not isinstance(settings, dict) or settings.keys() - allowed:
        raise ConfigError("invalid_config", "Unknown NDI discovery settings.")
    addresses = discovery_addresses(settings)
    groups = read_list(settings, "receive_groups", ["Public"], 32, 128)
    return {"ndi": {
        "networks": {"discovery": addresses},
        "groups": {"recv": ",".join(groups or ["Public"])},
    }}


def discover_sources(settings):
    """Run a fresh finder once, then release its process and private configuration."""
    config = receive_config(settings)
    if not SEARCHES.acquire(blocking=False):
        raise ConfigError("busy", "NDI searches are busy. Try again in a few seconds.", 429)
    try:
        return run_finder(config)
    finally:
        SEARCHES.release()


def run_finder(config):
    """Give only the NDI helper its configuration and enforce a total process deadline."""
    with tempfile.TemporaryDirectory(prefix="ip-media-ndi-find-") as temporary:
        directory = Path(temporary)
        (directory / "ndi-config.v1.json").write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        arguments = [sys.executable]
        source = Path(__file__).resolve().parents[2]
        imports = [source]
        options = {}
        environment = {
            **os.environ,
            "NDI_CONFIG_DIR": temporary,
            "PYTHONDONTWRITEBYTECODE": "1",
            "GST_DEBUG": "0",
        }
        if os.name == "nt":
            runtime = Path(environment.get("IP_MEDIA_TOOL_GSTREAMER", ""))
            bindings = runtime / "python-gi"
            if not runtime.is_absolute() or not (bindings / "gi").is_dir():
                raise ConfigError("dependency_unavailable", "Не знайдено Python GI у встановленому GStreamer для Windows.", 503)
            arguments.extend(PROBE_PYTHON_FLAGS)
            imports.extend((source.parent / "vendor", bindings))
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
            environment.setdefault("GST_REGISTRY", str(directory / "registry.bin"))
        else:
            environment["GST_REGISTRY"] = str(directory / "registry.bin")
        environment["PYTHONPATH"] = os.pathsep.join(map(str, imports))
        try:
            result = subprocess.run(
                [*arguments, "-m", "converter.ndi.finder"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=environment, timeout=PROCESS_TIMEOUT, check=False, **options,
            )
        except subprocess.TimeoutExpired:
            raise ConfigError("timeout", "NDI discovery did not finish in time.", 504) from None
        except OSError:
            LOGGER.exception("Cannot launch the NDI finder.")
            raise ConfigError("dependency_unavailable", "Cannot start the NDI finder.", 503) from None
    if result.returncode != 0:
        LOGGER.warning("NDI finder failed with exit code %s.", result.returncode)
        raise ConfigError("dependency_unavailable", "Cannot search for NDI sources. Check the GStreamer NDI plugin and runtime.", 503)
    try:
        return json.loads(result.stdout)
    except (ValueError, UnicodeError):
        raise ConfigError("dependency_unavailable", "The NDI finder returned an invalid result.", 503) from None
