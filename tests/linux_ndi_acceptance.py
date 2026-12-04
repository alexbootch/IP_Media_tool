"""Verify sender visibility and compare physical SDI and received NDI flash/click timing."""

import argparse
from fractions import Fraction
from pathlib import Path
import re
import sys
import time

from converter.config.validation import ConfigError, canonical_id, read_json
from converter.ndi.discovery import discover_sources
from converter.runtime.client import RuntimeClient

from linux_sdi_acceptance import check_route, configure_markers, snapshot


NDI_ROUTE = ("sdi-input", "ndi-output", "ndi-input")


def source_matches(advertised, name):
    """Match an exact discovery name or its short NDI sender name."""
    return advertised == name or advertised.endswith(f" ({name})")


def find(name, groups, servers):
    """Find this sender from a fresh isolated receiver context."""
    result = discover_sources({
        "discovery_server_enabled": bool(servers), "discovery_servers": servers, "receive_groups": groups,
    })
    if result["truncated"]:
        raise RuntimeError("Discovery is truncated. Use a test group with fewer sources.")
    return [item for item in result["sources"] if source_matches(item["ndi_name"], name)]


def check_visibility(args):
    """Verify matching groups, isolation from a different group, and server-only visibility."""
    if set(args.group) & set(args.other_group):
        raise RuntimeError("Expected and control groups must be distinct.")
    matches = find(args.name, args.group, args.server)
    if len(matches) != 1:
        raise RuntimeError(f"Expected one matching NDI source, found {len(matches)}. Check its name and allow registry propagation.")
    if find(matches[0]["ndi_name"], args.other_group, args.server):
        raise RuntimeError("The sender was visible from a different NDI group.")
    if args.server and find(matches[0]["ndi_name"], args.group, []):
        raise RuntimeError("The Discovery Server sender was also visible to an mDNS-only finder.")
    mode = "Discovery Server" if args.server else "mDNS"
    print(f"{mode}, groups {', '.join(args.group)}: visible as {matches[0]['ndi_name']}")


def audio_channels(metrics):
    """Read the embedded channel count from a negotiated capture caps string."""
    match = re.search(r"\bchannels=\(int\)([0-9]+)", metrics.get("audio_caps", ""))
    if match is None:
        raise RuntimeError("Capture audio caps do not report a channel count.")
    return int(match[1])


def check_media(args):
    """Verify the SDI → NDI route before comparing marker offsets and drift."""
    node_ids = tuple(canonical_id(item) for item in (args.source, args.output, args.receiver))
    if len(set(node_ids)) != 3 or min(args.fps, args.timeout) <= 0 or args.pairs < 4:
        raise RuntimeError("Use three distinct nodes, a positive frame rate and timeout, and at least four pairs.")
    root = Path(__file__).resolve().parents[1]
    client = RuntimeClient(args.socket, root.name)
    if args.configure_markers:
        configure_markers(client, args.node_dir, (node_ids[0], node_ids[2]), args.configure_markers == "on",
                          input_types=(NDI_ROUTE[0], NDI_ROUTE[2]))
        return
    output = read_json(args.node_dir / f"{node_ids[1]}.json")
    receiver = read_json(args.node_dir / f"{node_ids[2]}.json")
    if not source_matches(receiver["settings"]["ndi_name"], output["settings"]["ndi_name"].strip()):
        raise RuntimeError("Select this NDI Output's advertised stream in the NDI Input used for measurement.")
    source_metrics, output_metrics, receive_metrics = snapshot(client, node_ids, NDI_ROUTE)
    channel_counts = (audio_channels(source_metrics), output_metrics.get("audio_output_channels"),
                      audio_channels(receive_metrics))
    if len(set(channel_counts)) != 1 or not channel_counts[0]:
        raise RuntimeError(f"Channel counts differ across capture, sender and receiver: {channel_counts}")
    print(f"Embedded channels preserved: {channel_counts[0]}")
    check_route(client, node_ids, args.pairs, time.monotonic() + args.timeout,
                float(1_000_000_000 / args.fps), NDI_ROUTE)


def main():
    """Run the selected read-only measurement or configure stopped marker inputs."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    visibility = commands.add_parser("visibility")
    visibility.add_argument("name")
    visibility.add_argument("--group", action="append", required=True)
    visibility.add_argument("--other-group", action="append", required=True)
    visibility.add_argument("--server", action="append", default=[])
    media = commands.add_parser("media")
    media.add_argument("source")
    media.add_argument("output")
    media.add_argument("receiver")
    media.add_argument("--fps", type=Fraction, default=Fraction(25))
    media.add_argument("--pairs", type=int, default=30)
    media.add_argument("--timeout", type=int, default=90)
    media.add_argument("--socket", default="/run/ip-media-tool/runtime.sock")
    media.add_argument("--node-dir", type=Path, default=Path("/etc/ip-media-tool/nodes"))
    media.add_argument("--configure-markers", choices=("on", "off"))
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("Run on Linux only.")
    try:
        if args.command == "visibility":
            check_visibility(args)
        else:
            check_media(args)
    except (RuntimeError, ConfigError, OSError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
