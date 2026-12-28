"""Read host and NVIDIA resource counters and local network addresses."""

import asyncio
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import subprocess
import time
from xml.etree import ElementTree


HOST_INTERVAL = 2
GPU_INTERVAL = 5


def local_addresses():
    """Read bindable addresses from active Linux interfaces without probing the network."""
    try:
        result = subprocess.run(
            ["ip", "-j", "address", "show", "up"],
            check=True, capture_output=True, text=True, timeout=2,
        )
        interfaces = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None

    addresses = {}
    for interface in interfaces:
        for info in interface.get("addr_info", []):
            flags = info.get("flags", [])
            if any(info.get(flag) or flag in flags for flag in ("tentative", "dadfailed")):
                continue
            try:
                address = ip_address(info.get("local"))
            except ValueError:
                continue
            if address.is_unspecified or address.is_multicast or (address.version == 6 and address.is_link_local):
                continue
            addresses.setdefault(address, interface["ifname"])
    return [
        {"address": str(address), "interface": name}
        for address, name in sorted(addresses.items(), key=lambda item: (item[1], item[0].version, int(item[0])))
    ]


def cpu_times():
    """Read total and idle CPU ticks, counting guest ticks only once."""
    try:
        with Path("/proc/stat").open(encoding="ascii") as source:
            label, *fields = source.readline().split()
        ticks = list(map(int, fields[:8]))
        if label == "cpu" and len(ticks) == 8:
            return sum(ticks), ticks[3] + ticks[4]
    except (OSError, ValueError):
        pass
    return None


def cpu_percent(before, after):
    """Average CPU busy time across all logical CPUs between two readings."""
    if before is None or after is None:
        return None
    total, idle = (current - previous for previous, current in zip(before, after))
    return round(100 * (total - idle) / total, 1) if 0 <= idle <= total and total else None


def memory_usage():
    """Use MemAvailable so reclaimable system caches are accounted for."""
    try:
        fields = {}
        with Path("/proc/meminfo").open(encoding="ascii") as source:
            for line in source:
                name, _, value = line.partition(":")
                if name in {"MemTotal", "MemAvailable"}:
                    fields[name] = int(value.split()[0]) * 1024
        total, available = fields["MemTotal"], fields["MemAvailable"]
        return {"used_bytes": total - available, "total_bytes": total} if 0 <= available <= total and total else None
    except (OSError, ValueError, KeyError, IndexError):
        return None


def interface_counters():
    """Read device byte counters and available link speeds without adding virtual interfaces together."""
    try:
        lines = Path("/proc/net/dev").read_text(encoding="utf-8").splitlines()[2:]
    except OSError:
        return None
    interfaces = {}
    for line in lines:
        name, _, columns = line.partition(":")
        name = name.strip()
        if not name or name == "lo":
            continue
        device = Path("/sys/class/net") / name
        try:
            fields = columns.split()
            index = int((device / "ifindex").read_text(encoding="ascii"))
            received, sent = int(fields[0]), int(fields[8])
        except (OSError, ValueError, IndexError):
            continue
        try:
            speed = int((device / "speed").read_text(encoding="ascii"))
        except (OSError, ValueError):
            speed = 0
        interfaces[index, name] = (received, sent, speed if speed > 0 else None)
    return interfaces


def interface_rates(previous, current, elapsed):
    """Return per-interface RX/TX rates, dropping rates across counter resets."""
    if current is None:
        return None
    rows = []
    for key, (received, sent, speed) in sorted(current.items(), key=lambda item: item[0][1]):
        old = previous.get(key) if previous is not None and elapsed > 0 else None
        rx = round((received - old[0]) / elapsed) if old and received >= old[0] else None
        tx = round((sent - old[1]) / elapsed) if old and sent >= old[1] else None
        rows.append({"name": key[1], "rx_bytes_per_second": rx, "tx_bytes_per_second": tx, "link_mbps": speed})
    return rows


def host_counters():
    """Read one host snapshot with a monotonic time for calculating network rates."""
    if os.name == "nt":
        from converter.hardware import windows_usage

        network = windows_usage.interface_counters()
        return time.monotonic(), windows_usage.cpu_times(), windows_usage.memory_usage(), network
    network = interface_counters()
    return time.monotonic(), cpu_times(), memory_usage(), network


def nvidia_smi(*arguments):
    """Run a bounded telemetry command for the installed NVIDIA driver."""
    try:
        result = subprocess.run(
            ["nvidia-smi", *arguments], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", env={**os.environ, "LC_ALL": "C"},
            timeout=3, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def measurement(value, unit):
    """Convert a numeric NVIDIA metric, preserving unavailable and unsupported values."""
    match = re.fullmatch(r"([0-9]+)\s*" + re.escape(unit), (value or "").strip())
    number = int(match[1]) if match else None
    return None if unit == "%" and number is not None and number > 100 else number


def gpu_usage():
    """Read overall GPU utilization, video engines and allocated video memory per card."""
    output = nvidia_smi("-q", "-x")
    if output is None:
        return None
    try:
        root = ElementTree.fromstring(output)
    except ElementTree.ParseError:
        return None
    return [{
        "name": gpu.findtext("product_name") or "NVIDIA",
        "pci": gpu.get("id"),
        "gpu_percent": measurement(gpu.findtext("utilization/gpu_util"), "%"),
        "encoder_percent": measurement(gpu.findtext("utilization/encoder_util"), "%"),
        "decoder_percent": measurement(gpu.findtext("utilization/decoder_util"), "%"),
        "vram_used_mib": measurement(gpu.findtext("fb_memory_usage/used"), "MiB"),
        "vram_total_mib": measurement(gpu.findtext("fb_memory_usage/total"), "MiB"),
    } for gpu in root.findall("gpu")]


def process_gpu_usage(pids):
    """Map NVIDIA process metrics to owned PIDs using the driver's column labels."""
    output = nvidia_smi("pmon", "-s", "um", "-c", "1")
    samples = {}
    fields = None
    for raw in (output or "").splitlines():
        line = raw.strip()
        if line.startswith("#"):
            labels = line[1:].split()
            if labels[:2] == ["gpu", "pid"]:
                fields = {name: index for index, name in enumerate(labels)}
            continue
        columns = line.split()
        if fields is None or len(columns) < 2 or not columns[0].isdigit() or not columns[1].isdigit():
            continue
        pid = int(columns[1])
        if pid not in pids:
            continue
        row = {"gpu_index": int(columns[0])}
        for key, label in (("gpu_percent", "sm"), ("encoder_percent", "enc"),
                           ("decoder_percent", "dec"), ("vram_used_mib", "fb")):
            index = fields.get(label, len(columns))
            value = columns[index] if index < len(columns) else ""
            row[key] = measurement(value, "")
            if key != "vram_used_mib" and row[key] is not None and row[key] > 100:
                row[key] = None
        if any(value is not None for key, value in row.items() if key != "gpu_index"):
            samples.setdefault(pid, {})[row["gpu_index"]] = row
    return {pid: list(devices.values()) for pid, devices in samples.items()}


def process_counters(pids):
    """Read worker CPU ticks and resident bytes with their host CPU denominator."""
    if os.name == "nt":
        from converter.hardware import windows_usage

        return windows_usage.process_counters(pids)
    page_size = os.sysconf("SC_PAGE_SIZE")
    result = {}
    for pid in pids:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            fields = stat.rsplit(")", 1)[1].split()
            if fields[0] not in {"Z", "X"}:
                pages = int(fields[21])
                result[pid] = (int(fields[19]), int(fields[11]) + int(fields[12]), pages * page_size if pages >= 0 else None)
        except (OSError, ValueError, IndexError):
            continue
    host_cpu = cpu_times()
    return host_cpu[0] if host_cpu is not None else None, result


class HostUsage:
    """Keep an in-memory host snapshot shared by all authenticated dashboards."""

    def __init__(self):
        """Initialize empty readings for the first sampling window."""
        self.snapshot = {"cpu_percent": None, "memory": None, "gpus": None, "interfaces": None}

    async def sample_host(self):
        """Update CPU, RAM and network independently of driver query time."""
        previous_time, previous_cpu, previous_net = time.monotonic(), None, None
        while True:
            now, cpu, memory, network = await asyncio.to_thread(host_counters)
            self.snapshot.update(cpu_percent=cpu_percent(previous_cpu, cpu), memory=memory,
                                 interfaces=interface_rates(previous_net, network, now - previous_time))
            previous_time, previous_cpu, previous_net = now, cpu, network
            await asyncio.sleep(HOST_INTERVAL)

    async def sample_gpu(self):
        """Sample all NVIDIA cards at a slower cadence than the system counters."""
        while True:
            self.snapshot["gpus"] = await asyncio.to_thread(gpu_usage)
            await asyncio.sleep(GPU_INTERVAL)
