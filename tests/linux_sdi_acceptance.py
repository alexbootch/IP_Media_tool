"""Linux acceptance for an SDI hardware loopback, with optional marker setup."""

import argparse
from fractions import Fraction
import json
from pathlib import Path
import sys
import time

from converter.config.validation import ConfigError, canonical_id, read_json
from converter.runtime.client import RuntimeClient


SDI_ROUTE = ("sdi-input", "sdi-output", "sdi-input")


def snapshot(client, node_ids, node_types=SDI_ROUTE):
    """Read runtime statuses and verify each role and the producer-to-sender generation."""
    workers = [client.call("status", node_id=node_id) for node_id in node_ids]
    if any(item["state"] != "running" for item in workers):
        raise RuntimeError("All three graph nodes must be running: " + ", ".join(
            f"{node_id}={item['state']}" for node_id, item in zip(node_ids, workers)))
    statuses = [item["status"] for item in workers]
    if tuple(item["node_type"] for item in statuses) != node_types:
        raise RuntimeError("Expected running roles in this order: " + ", ".join(node_types))
    metrics = [{**item["metrics"], "instance_id": item["instance_id"]} for item in statuses]
    if not all(item.get("generation") for item in metrics) or metrics[0]["generation"] != metrics[1]["generation"]:
        raise RuntimeError("Wait for source/consumer generation metrics and check the output connection.")
    if any("av_pairs" not in metrics[index] for index in (0, 2)):
        raise RuntimeError("Wait for embedded audio and enable A/V marker measurement on both inputs.")
    return metrics


def average(before, after):
    """Calculate the signed average A/V offset over only the newly captured markers."""
    return (after["av_sum_ns"] - before["av_sum_ns"]) / (after["av_pairs"] - before["av_pairs"])


def collect(client, node_ids, baseline, wanted, deadline, node_types=SDI_ROUTE):
    """Wait for fresh marker pairs without combining generations or ignoring route loss."""
    while time.monotonic() < deadline:
        now = snapshot(client, node_ids, node_types)
        if any((old["instance_id"], old["generation"]) != (new["instance_id"], new["generation"])
               for old, new in zip(baseline, now)):
            raise RuntimeError("A worker or transport generation changed during measurement.")
        if all(now[index]["av_pairs"] - baseline[index]["av_pairs"] >= wanted for index in (0, 2)):
            return now
        time.sleep(1)
    raise RuntimeError("Too few flash/click pairs. Check the physical loopback and marker levels.")


def check_route(client, node_ids, pairs, deadline, budget_ns, node_types=SDI_ROUTE):
    """Compare two windows of measured A/V offsets and check route loss counters."""
    baseline = snapshot(client, node_ids, node_types)
    middle = collect(client, node_ids, baseline, pairs // 2, deadline, node_types)
    end = collect(client, node_ids, middle, pairs - pairs // 2, deadline, node_types)
    first_added = average(baseline[2], middle[2]) - average(baseline[0], middle[0])
    second_added = average(middle[2], end[2]) - average(middle[0], end[0])
    losses = {}
    capture = ("shm_drops", "capture_discontinuities")
    for index, keys in ((0, capture), (1, ("late_drops", "timestamp_drops", "shm_skipped")), (2, capture)):
        for key in keys:
            losses[f"{index}:{key}"] = end[index][key] - baseline[index][key]
    report = {
        "playout_delay_ms": baseline[1].get("playout_delay_ms"),
        "direct_pairs": end[0]["av_pairs"] - baseline[0]["av_pairs"],
        "loopback_pairs": end[2]["av_pairs"] - baseline[2]["av_pairs"],
        "direct_audio_minus_video_ms": average(baseline[0], end[0]) / 1_000_000,
        "loopback_audio_minus_video_ms": average(baseline[2], end[2]) / 1_000_000,
        "direct_range_ms_since_signal_lock": [end[0][key] / 1_000_000 for key in ("av_min_ns", "av_max_ns")],
        "loopback_range_ms_since_signal_lock": [end[2][key] / 1_000_000 for key in ("av_min_ns", "av_max_ns")],
        "added_skew_ms_first_half": first_added / 1_000_000,
        "added_skew_ms_second_half": second_added / 1_000_000,
        "added_skew_drift_ms": (second_added - first_added) / 1_000_000,
        "threshold_ms": budget_ns / 1_000_000,
        "losses": losses,
    }
    print(json.dumps(report, indent=2))
    if max(abs(first_added), abs(second_added), abs(second_added - first_added)) > budget_ns:
        raise RuntimeError("Added A/V offset or drift exceeded the selected budget.")
    if any(losses.values()):
        raise RuntimeError("The route reported dropped frames during measurement.")
    print("A/V acceptance passed: " + " → ".join(node_types))


def configure_markers(client, node_dir, node_ids, enabled, input_types=("sdi-input", "sdi-input")):
    """Set the diagnostic on the two stopped inputs through the runtime config writer."""
    changes = []
    for node_id, node_type in zip(node_ids, input_types, strict=True):
        canonical_id(node_id)
        config = read_json(node_dir / f"{node_id}.json")
        worker = client.call("status", node_id=node_id)
        if config["id"] != node_id or config["type"] != node_type:
            raise RuntimeError(f"Marker setup expected {node_type} for {node_id}.")
        if worker["state"] != "stopped" or worker["process_alive"] or worker["restart_pending"]:
            raise RuntimeError(f"Stop the input node before configuring markers: {node_id}")
        if config["settings"].get("measure_av", False) != enabled:
            revision = config["revision"]
            config["settings"]["measure_av"] = enabled
            changes.append((config, revision))
    for config, revision in changes:
        client.call("save_config", config={**config, "revision": revision + 1}, expected_revision=revision)


def main():
    """Validate options and query the installed release as the runtime service user."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("output")
    parser.add_argument("loopback")
    parser.add_argument("--fps", type=Fraction, default=Fraction(25), help="Picture rate of the slower route leg.")
    parser.add_argument("--pairs", type=int, default=30)
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--socket", default="/run/ip-media-tool/runtime.sock")
    parser.add_argument("--node-dir", type=Path, default=Path("/etc/ip-media-tool/nodes"))
    parser.add_argument("--configure-markers", choices=("on", "off"), help="Configure the two stopped input nodes and exit.")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("Run on Linux only.")
    node_ids = (args.source, args.output, args.loopback)
    if len(set(node_ids)) != 3 or min(args.fps, args.timeout) <= 0 or args.pairs < 4:
        parser.error("Three distinct nodes, a positive picture rate and timeout, and at least four pairs are required.")
    root = Path(__file__).resolve().parents[1]
    client = RuntimeClient(args.socket, root.name)
    try:
        if args.configure_markers:
            configure_markers(client, args.node_dir, (args.source, args.loopback), args.configure_markers == "on")
        else:
            check_route(client, node_ids, args.pairs, time.monotonic() + args.timeout, float(1_000_000_000 / args.fps))
    except (RuntimeError, ConfigError, OSError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
