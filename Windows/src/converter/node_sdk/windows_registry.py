"""Register native Windows nodes and validate the selected AV1 hardware mode."""

from converter.config.modules import ModuleRegistry
from converter.config.validation import ConfigError, issue
from converter.node_sdk.windows_dvs import DVS_DIRECTIONS, MAX_CHANNEL, channels_for


AV1 = "nvav1-encoder"


def av1_devices(snapshot):
    """Return only adapters with fresh, device-bound AV1 encoder modes."""
    if snapshot.get("stale"):
        return {}
    return {adapter["adapter_id"].lower(): codec
            for adapter in snapshot.get("adapters", ()) for codec in adapter.get("codecs", ())
            if codec.get("codec") == "av1" and codec.get("encoder_modes")
            and codec.get("encoder_options", {}).get("rate_control")}


class WindowsModuleRegistry(ModuleRegistry):
    """Load common nodes and complete Windows-only modules from their own root."""

    def __init__(self, directory, schemas, *, gpu_snapshot=None):
        """Accept the web/runtime capability snapshot for hardware-gated configs."""
        super().__init__(directory, schemas)
        self.gpu_snapshot = gpu_snapshot
        self.native_directory = self.directory.parent / "Windows" / "plugins"
        self.native_types = set()

    def scan(self):
        """Register platform manifests without treating worker overrides as modules."""
        super().scan()
        if not self.native_directory.is_dir():
            return
        native = ModuleRegistry(self.native_directory, self.schemas)
        native.scan()
        self.native_types = native.modules.keys() - self.modules.keys()
        self.modules.update((name, native.modules[name]) for name in self.native_types)
        self.diagnostics.extend(item for item in native.diagnostics
                                if (self.native_directory / item["path"] / "manifest.json").is_file())

    def snapshot(self):
        """Hide AV1 from the add menu until at least one GPU is verified."""
        catalog = super().snapshot()
        if self.gpu_snapshot is None or AV1 not in self.native_types:
            return catalog
        if self.modules[AV1]["manifest"].get("deprecated"):
            return catalog
        gpu = self.gpu_snapshot()
        if av1_devices(gpu):
            return catalog
        for module in catalog["modules"]:
            if module["type"] == AV1:
                module["deprecated"] = True
        if gpu.get("query_running"):
            catalog["diagnostics"].append(issue("gpu_pending", AV1,
                                                "Перевіряємо підтримку NVENC AV1. Після перевірки онови граф.", "warning"))
        return catalog

    def validate_config(self, config):
        """Reject unsupported AV1 creation and settings even through the API or presets."""
        super().validate_config(config)
        if config["type"] in DVS_DIRECTIONS and channels_for(config["settings"])[-1] > MAX_CHANNEL:
            raise ConfigError("invalid_config", "Обрані канали виходять за межі DVS.")
        if config["type"] != AV1 or self.gpu_snapshot is None:
            return
        settings = config["settings"]
        codec = av1_devices(self.gpu_snapshot()).get(settings["gpu_id"].lower())
        if codec is None:
            raise ConfigError("hardware_unavailable", "Для вибраної NVIDIA GPU підтримку NVENC AV1 не підтверджено.", 409)
        compatible = any(profile["profile"] == settings["video_profile"]
                         and any(fmt["format"] == settings["pixel_format"] and settings["video_mode"] in fmt["modes"]
                                 for fmt in profile["formats"])
                         for profile in codec["encoder_modes"])
        options = codec["encoder_options"]
        if not compatible or settings["rate_control"] not in options["rate_control"]:
            raise ConfigError("unsupported_format", "Вибрані налаштування AV1 недоступні для цієї GPU.", 409)
        unsupported = [key for key in ("preset", "tune", "multi_pass") if key in settings and settings[key] not in options[key]]
        unsupported.extend(key for key in ("b_frames", "lookahead_frames", "vbv_kbits") if settings.get(key, 0) > options[key])
        unsupported.extend(key for key in ("spatial_aq", "temporal_aq") if settings.get(key) and not options[key])
        if unsupported:
            raise ConfigError("unsupported_format", f"Ця GPU не підтримує обрані параметри AV1: {', '.join(unsupported)}.", 409)

    def validate_graph(self, configs):
        """Enforce unique physical channels and reject edges to a disabled DVS output."""
        issues = super().validate_graph(configs)
        occupied = {}
        channels_by_node = {}
        for node_id, config in configs.items():
            direction = DVS_DIRECTIONS.get(config["type"])
            settings = config["settings"]
            if not direction or type(settings.get("first_channel")) is not int or settings.get("channel_count") not in (1, 2):
                continue
            channels = channels_for(settings)
            channels_by_node[node_id] = direction, len(channels)
            for channel in channels:
                previous = occupied.setdefault((direction, channel), config)
                if previous is not config:
                    issues.append(issue("resource_busy", f"/{node_id}/settings/first_channel",
                                        f"Канал DVS {channel} уже призначено ноді «{previous['name']}»."))
        for node_id, config in configs.items():
            for port, connection in config["connections"].items():
                source = channels_by_node.get(connection["source_node_id"])
                if source == ("capture", 1) and connection["source_port_id"] == "audio-02":
                    issues.append(issue("invalid_connection", f"/{node_id}/connections/{port}",
                                        "Спочатку роз’єднай другий вихід ноди DVS."))
        return issues
