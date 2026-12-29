"""Linux-only SDK/lifecycle regression source; never executed in the Windows workspace."""

import ast
import asyncio
import copy
from contextlib import ExitStack, nullcontext
from importlib import import_module
import json
from pathlib import Path
import re
import struct
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from converter.config.modules import ModuleRegistry, configured_ports, live_input_ports, node_entry_path
from converter.config.presets import capture_preset
from converter.config.store import NodeConfigStore
from converter.config.validation import ConfigError, SchemaRegistry
from converter.control.preview import PreviewPool
from converter.node_sdk.capture_wakeup import CaptureWakeup
from converter.node_sdk.gst_shm import BorrowedVideo, describe_caps, gst, to_gst_buffer, video_slot_wrapper
from converter.node_sdk.media import validate_contract
from converter.node_sdk.runner import load_worker
from converter.node_sdk.shm import (
    DISCONT, RESERVED_RING_ABI, RESERVED_RING_VERSION, RING_ABI, RING_VERSION, MediaFrame, PlanarRows, Ring,
)
from converter.node_sdk.shm_wakeup import ShmCommitEvents, ShmWakeup
from converter.node_sdk.worker import WorkerContext, WorkerDiagnostic
from converter.runtime.protocol import MAX_FRAME, encode_frame
from converter.runtime.supervisor import Supervisor, WorkerEntry


ROOT = Path(__file__).resolve().parents[1]
NODE_ID = "10000000-0000-4000-8000-000000000001"
INSTANCE_ID = "20000000-0000-4000-8000-000000000001"


def node_module(node_type, name=None):
    """Resolve the selected plugin's own worker or helper for its regression checks."""
    module = load_worker(ROOT, node_type).__module__
    return import_module(f"{module}.{name}") if name else sys.modules[module]


class NodeModuleIsolationTests(unittest.TestCase):
    def test_node_sources_only_import_platform_services_or_their_own_implementation(self):
        """Catch protocol code or a node form being shared through a common import again."""
        platform = {
            "converter.config.validation",
            "converter.hardware.gpu.probe",
            "converter.hardware.windows",
            "converter.control.preview",
            "converter.runtime.client",
            "converter.runtime.protocol",
            "converter.runtime.windows_ipc",
            "converter.node_sdk",
            "converter.node_sdk.capture_wakeup",
            "converter.node_sdk.gst_pipeline",
            "converter.node_sdk.gst_shm",
            "converter.node_sdk.media",
            "converter.node_sdk.shm",
            "converter.node_sdk.shm_wakeup",
        }
        for manifest in sorted((ROOT / "plugins").glob("*/manifest.json")):
            with self.subTest(node_type=manifest.parent.name):
                roots = (manifest.parent, *(ROOT / name / "plugins" / manifest.parent.name for name in ("Linux", "Windows")))
                for source in (source for root in roots for source in root.glob("*.py")):
                    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
                    for statement in ast.walk(tree):
                        if isinstance(statement, ast.ImportFrom) and statement.level == 1:
                            self.assertTrue(any((root / f"{statement.module}.py").is_file()
                                                for root in (source.parent, manifest.parent)), source)
                        elif isinstance(statement, (ast.Import, ast.ImportFrom)):
                            names = ([alias.name for alias in statement.names] if isinstance(statement, ast.Import)
                                     else [statement.module or ""])
                            for name in names:
                                if name == "converter" or name.startswith("converter."):
                                    self.assertIn(name, platform, source)
                                self.assertFalse(name.startswith("ip_media_plugin_"), source)
                            if isinstance(statement, ast.ImportFrom):
                                self.assertEqual(statement.level, 0, source)
                script = (manifest.parent / "ui.js").read_text(encoding="utf-8")
                for asset in re.findall(r'\bfrom\s+["\'](/assets/[^"\']+)["\']', script):
                    self.assertEqual(asset, "/assets/node-fields.js", manifest)


class PreviewLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_last_viewer_expires_while_mjpeg_iterator_is_suspended(self):
        """Keep the shared encoder for the other viewer and release it even during a stalled send."""
        pool = PreviewPool(ROOT, "unused.sock")
        worker_path = node_entry_path(ROOT / "plugins" / "sdi-input", "preview_worker.py", platform_scoped=True)
        first_key = (NODE_ID, "viewer", "1" * 32)
        last_key = (NODE_ID, "viewer", "2" * 32)

        async def run_preview(node_id, session):
            """Publish one thumbnail and stand in for the preview subprocess."""
            session.update("running", [-10], b"jpeg")
            await asyncio.Event().wait()

        with patch.object(pool, "_run", side_effect=run_preview):
            first = pool.stream(first_key, AsyncMock(return_value=True), worker_path=worker_path)
            last = pool.stream(last_key, AsyncMock(return_value=True), worker_path=worker_path)
            try:
                self.assertIn(b"jpeg", await anext(first))
                self.assertIn(b"jpeg", await anext(last))
                session = pool.sessions[NODE_ID]
                pool.stop_viewer(first_key)
                self.assertEqual(session.viewers, 1)
                self.assertFalse(session.task.done())
                with patch("converter.control.preview.VIEWER_TIMEOUT", 0):
                    self.assertEqual(pool.levels(last_key)["peaks"], [-10])
                await asyncio.wait_for(asyncio.gather(session.task, return_exceptions=True), 1)
                self.assertEqual(session.viewers, 0)
                self.assertNotIn(NODE_ID, pool.sessions)
            finally:
                await first.aclose()
                await last.aclose()
                await pool.close()


class AudioDemuxTests(unittest.IsolatedAsyncioTestCase):
    def test_audio_demux_registers_stable_generated_ports(self):
        """Allow saved routes to numbered audio ports before the worker publishes them."""
        schemas = SchemaRegistry(ROOT / "schemas" / "v1")
        modules = ModuleRegistry(ROOT / "plugins", schemas)
        modules.scan()
        demux = modules.get("audio-demux")
        self.assertEqual(demux["ports"]["audio-01"]["name"], "Audio 1")
        self.assertEqual(demux["ports"]["audio-01"]["collapse_group"]["name"], "Audio")
        self.assertEqual(demux["ports"]["audio-256"]["contract_type"], "raw_av")
        self.assertFalse(demux["ports"]["audio-256"]["required"])
        source, target = "capture", "consumer"
        configs = {
            source: {"type": "sdi-input", "connections": {}},
            NODE_ID: {"type": "audio-demux", "connections": {
                "in": {"source_node_id": source, "source_port_id": "out"},
            }},
            target: {"type": "webrtc-output", "connections": {
                "in": {"source_node_id": NODE_ID, "source_port_id": "audio-02"},
            }},
        }
        self.assertEqual(modules.validate_graph(configs), [])

    async def test_audio_demux_publishes_and_withdraws_only_endpoint_references(self):
        """Use the declared channel order and withdraw old aliases on signal loss."""
        context = Mock()
        context.set_state = AsyncMock()
        generations = [SimpleNamespace(publish=AsyncMock(), close=AsyncMock()) for _ in range(3)]
        context.create_shm_reference_generation.side_effect = generations
        worker = load_worker(ROOT, "audio-demux")(context)
        contract = {"video": {"endpoint_id": "picture"}, "audio": [
            {"endpoint_id": "right", "channels": 1},
            {"endpoint_id": "left", "channels": 1},
        ]}
        await worker.start()
        await worker.on_contract("in", contract)
        self.assertEqual(context.create_shm_reference_generation.call_args_list, [
            call("video", {"video": ("in", contract, "picture")}),
            call("audio-01", {"audio-01": ("in", contract, "right")}),
            call("audio-02", {"audio-02": ("in", contract, "left")}),
        ])
        context.open_shm.assert_not_called()
        context.create_shm_generation.assert_not_called()
        context.set_state.assert_awaited_with("running")
        await worker.on_contract("in", None)
        context.set_state.assert_awaited_with("waiting_source")
        for generation in generations:
            generation.publish.assert_awaited_once()
            generation.close.assert_awaited_once()


class AudioMuxTests(unittest.IsolatedAsyncioTestCase):
    def test_video_is_required_and_enabled_audio_inputs_are_optional(self):
        """Allow empty audio handles while still rejecting connections to disabled handles."""
        modules = ModuleRegistry(ROOT / "plugins", SchemaRegistry(ROOT / "schemas" / "v1"))
        modules.scan()
        module = modules.get("audio-mux")
        config = {"schema_version": 1, "id": NODE_ID, "type": "audio-mux", "revision": 1,
                  "settings_version": 1, "name": "Mux", "position": {"x": 0, "y": 0},
                  "settings": {}, "connections": {}, "secret_refs": {}}
        modules.validate_config(config)
        self.assertEqual(list(configured_ports(module, config)), ["video", "out", "audio-01", "audio-02"])
        self.assertEqual(configured_ports(module, config)["audio-01"]["collapse_group"]["name"], "Audio")
        self.assertEqual([item["path"].rsplit("/", 1)[-1] for item in modules.validate_graph({NODE_ID: config})],
                         ["video"])
        config["settings"]["active_channels"] = [2]
        modules.validate_config(config)
        self.assertEqual(live_input_ports(module, config), {"audio-01", "audio-02"})
        config["settings"]["audio_channels"] = 0
        modules.validate_config(config)
        self.assertEqual(live_input_ports(module, config), set())
        self.assertEqual(list(configured_ports(module, config)), ["video", "out"])
        config["connections"]["audio-01"] = {"source_node_id": INSTANCE_ID, "source_port_id": "audio-02"}
        with self.assertRaises(ConfigError) as error:
            modules.validate_config(config)
        self.assertEqual(error.exception.code, "invalid_connection")

    async def test_audio_switch_preserves_generation_and_other_slots(self):
        """Preserve holes and retire only the reader of the audio input being changed."""
        audio = node_module("audio-mux", "audio")
        worker_type = load_worker(ROOT, "audio-mux")
        context = Mock(ports=[{"id": f"audio-{index:02d}", "direction": "input", "name": f"Audio {index}"}
                              for index in (1, 2, 3, 4)])
        context.set_state = AsyncMock()
        rings = dict.fromkeys(("audio-01", "audio-02", "audio-03", "audio-04"))
        output = Mock(publish=AsyncMock(), close=AsyncMock(), rings=rings)
        context.create_shm_reference_generation.return_value = output
        first_reader, fourth_reader, new_reader = Mock(), Mock(), Mock()
        context.open_shm.side_effect = [first_reader, fourth_reader, new_reader]
        video = {"video": {"endpoint_id": "picture"}, "timing": {"clock_domain_id": "first"}}
        first = {"audio": [audio.audio_description("first")], "timing": video["timing"]}
        fourth = {"audio": [audio.audio_description("fourth")], "timing": video["timing"]}
        translated = {"audio": [audio.audio_description("translated")], "timing": {"clock_domain_id": "second"}}
        worker = worker_type(context)
        worker.open_video_clock = Mock()
        await worker.start()
        self.addAsyncCleanup(worker.stop)
        await worker.on_contract("audio-01", first)
        await worker.on_contract("audio-04", fourth)
        await worker.on_contract("video", video)
        call_args = context.create_shm_reference_generation.call_args
        self.assertEqual(list(call_args.args[1]), ["video"])
        self.assertEqual(call_args.kwargs["audio_order"], ("audio-01", "audio-02", "audio-03", "audio-04"))
        self.assertEqual(list(call_args.kwargs["buffers"]), list(rings))
        output.publish.assert_awaited_once()
        worker.next_sample = 0
        worker.write_audio(audio.BLOCK)
        output.write.assert_any_call("audio-02", MediaFrame(audio.SILENCE, 0, 10_000_000))
        output.write.assert_any_call("audio-03", MediaFrame(audio.SILENCE, 0, 10_000_000))
        await worker.on_contract("audio-03", translated)
        self.assertFalse(worker.sources["audio-03"].same_clock)
        await worker.on_contract("audio-03", None)
        new_reader.close.assert_called_once()
        first_reader.close.assert_not_called()
        fourth_reader.close.assert_not_called()
        self.assertEqual(context.create_shm_reference_generation.call_count, 1)
        await worker.on_contract("video", None)
        output.close.assert_awaited_once()

    def test_independent_pcm_primes_corrects_and_returns_to_silence(self):
        """Copy at nominal speed, correct a sustained high fill, then re-prime after loss."""
        audio = node_module("audio-mux", "audio")
        source = audio.PcmSource(Mock(), "channel", False)
        self.assertEqual(source.independent(), audio.SILENCE)
        sample = struct.pack("<f", 0.25)
        source.pcm.extend(sample * audio.TARGET)
        self.assertEqual(source.independent(), sample * audio.BLOCK)
        self.assertEqual(source.correction, 0)
        for _ in range(2 * audio.MEASURE_BLOCKS):
            source.track_drift(audio.TARGET + audio.BLOCK)
        self.assertGreater(source.correction, 0)
        self.assertEqual(source.independent(), sample * audio.BLOCK)
        source.pcm.clear()
        self.assertEqual(source.independent(), audio.SILENCE)
        self.assertFalse(source.primed)

    async def test_live_route_commit_targets_only_declared_active_input(self):
        """Persist and queue a single hot route without replacing the worker's bootstrap revision."""
        modules = ModuleRegistry(ROOT / "plugins", SchemaRegistry(ROOT / "schemas" / "v1"))
        modules.scan()
        config = {**node_config(), "type": "audio-mux"}
        source = {"source_node_id": INSTANCE_ID, "source_port_id": "audio-01"}
        store = Mock()
        store.get.return_value = config
        supervisor = Supervisor(ROOT, modules, store)
        entry = WorkerEntry(config=config, instance_id=INSTANCE_ID, media_changed=asyncio.Event())
        snapshot = {"instance_id": INSTANCE_ID}
        supervisor.contracts[(INSTANCE_ID, "audio-01")] = snapshot
        proposed = {**config, "revision": config["revision"] + 1, "connections": {"audio-02": source}}
        store.save.return_value = {"node": proposed, "restart_required": True}
        result = await supervisor._save_live_connections(entry, proposed, config["revision"])
        self.assertFalse(result["restart_required"])
        self.assertEqual(entry.config["revision"], config["revision"])
        self.assertEqual(entry.route_revisions, {"audio-02": proposed["revision"]})
        self.assertEqual(entry.media_pending, {"audio-02": snapshot})
        store.get.return_value = proposed
        with self.assertRaisesRegex(ConfigError, "changing this connection"):
            await supervisor._save_live_connections(entry, {**proposed, "connections": {"video": source}}, proposed["revision"])
        store.save.assert_called_once()

    async def test_live_tile_name_save_preserves_the_worker_revision(self):
        """Publish the saved alias alone and keep encoder settings protected while running."""
        modules = ModuleRegistry(ROOT / "plugins", SchemaRegistry(ROOT / "schemas" / "v1"))
        modules.scan()
        config = {**node_config(), "type": "multiviewer"}
        proposed = {**config, "revision": config["revision"] + 1, "settings": {"tile_names": {"source-01": "Камера"}}}
        store = Mock()
        store.get.return_value = config
        store.save.return_value = {"node": proposed}
        supervisor = Supervisor(ROOT, modules, store)
        entry = WorkerEntry(config=config, instance_id=INSTANCE_ID, media_changed=asyncio.Event())

        result = await supervisor._save_live_connections(entry, proposed, config["revision"])

        self.assertFalse(result["restart_required"])
        self.assertEqual(entry.config["revision"], config["revision"])
        self.assertEqual(entry.config["settings"], proposed["settings"])
        self.assertEqual(entry.settings_pending, proposed["settings"])
        self.assertTrue(entry.media_changed.is_set())
        self.assertFalse(entry.media_pending)
        store.get.return_value = proposed
        invalid = {**proposed, "revision": proposed["revision"] + 1,
                   "settings": {**proposed["settings"], "fps": 25}}
        with self.assertRaisesRegex(ConfigError, "settings that require a restart"):
            await supervisor._save_live_connections(entry, invalid, proposed["revision"])
        store.save.assert_called_once()


class ShmWakeupTests(unittest.IsolatedAsyncioTestCase):
    def test_preview_waits_only_for_audio_commits_or_its_deadline(self):
        """Keep video publications from waking the preview between thumbnails."""
        from contextlib import closing
        wait_for_audio = node_module("sdi-input", "preview_worker").wait_for_audio

        with TemporaryDirectory() as directory:
            audio_path = Path(directory) / "audio.ring"
            video_path = Path(directory) / "video.ring"
            with (
                closing(Ring(audio_path, 2, 16, create=True)) as audio,
                closing(Ring(audio_path, 2, 16)) as reader,
                closing(Ring(video_path, 2, 16, create=True)) as video,
                closing(ShmCommitEvents((reader,))) as events,
            ):
                self.assertTrue(video.write(MediaFrame(b"picture", 100, 20)))
                self.assertFalse(wait_for_audio(events, monotonic()))
                self.assertTrue(audio.write(MediaFrame(b"pcm", 100, 20)))
                self.assertTrue(wait_for_audio(events, monotonic() + 1))
                self.assertEqual(reader.read().data, b"pcm")
                self.assertFalse(wait_for_audio(events, monotonic()))

    async def test_shm_commit_wakes_the_reader_of_both_ring_types(self):
        """Wake on a single publication, then read it without another write or a retry."""
        from contextlib import closing

        for reserved in (False, True):
            with self.subTest(reserved=reserved), TemporaryDirectory() as directory:
                path = Path(directory) / "video.ring"
                with (
                    closing(Ring(path, 2, 16, create=True, reserved=reserved)) as writer,
                    closing(Ring(path, 2, 16, reserved=reserved)) as reader,
                ):
                    ready = asyncio.Event()
                    with closing(ShmWakeup((reader,), ready.set)):
                        self.assertIsNone(reader.read())
                        self.assertTrue(await asyncio.to_thread(writer.write, MediaFrame(b"picture", 100, 20)))
                        await asyncio.wait_for(ready.wait(), 1)
                        self.assertEqual(reader.read().data, b"picture")


class WebRtcOutputTests(unittest.IsolatedAsyncioTestCase):
    def test_mono_rings_align_samples_and_switch_without_replaying_old_audio(self):
        """Combine two differently bounded mono rings and keep the next PTS after a pair switch."""
        audio = node_module("webrtc-output", "audio")
        tracks = [{"endpoint_id": f"audio-{index}", "channels": 1, "sample_rate": 48_000,
                   "format": "F32LE", "layout": "interleaved"} for index in range(1, 5)]
        pairs = audio.AudioPairs(tracks)
        pairs.select(1)
        samples = {
            "audio-1": [MediaFrame(struct.pack("<3f", 0.125, 0.25, 0.5), 0, 62_500)],
            "audio-2": [MediaFrame(struct.pack("<2f", -0.25, -0.5), 20_833, 41_667)],
            "audio-3": [MediaFrame(struct.pack("<4f", 0, 0, 0, 0.75), 0, 83_333)],
            "audio-4": [MediaFrame(struct.pack("<4f", 0, 0, 0, -0.75), 0, 83_333)],
        }

        def read(endpoint, *, newest):
            """Return the fixture's next block for one input ring."""
            return samples[endpoint].pop(0) if samples[endpoint] else None

        reader = Mock(read=Mock(side_effect=read))
        first = pairs.read(reader)
        self.assertEqual(first.pts, 20_833)
        self.assertEqual(struct.unpack("<4f", first.data), (0.25, -0.25, 0.5, -0.5))
        pairs.select(2)
        second = pairs.read(reader)
        self.assertEqual(second.pts, 62_500)
        self.assertEqual(struct.unpack("<2f", second.data), (0.75, -0.75))

    async def test_hot_audio_pair_repoints_reader_only(self):
        """Keep the live encoder and existing peers when the operator changes the source pair."""
        worker = load_worker(ROOT, "webrtc-output")(Mock())
        worker.context.status_snapshot.return_value = {"state": "running"}
        worker.pipeline = Mock()
        worker.peers = {"viewer": Mock()}
        worker.audio = Mock(pair=1, options={1: [], 2: []})
        worker.audio_revision = 1
        worker.feed_ready = Mock()
        worker.metrics = {}
        self.assertEqual((await worker.signal({"operation": "audio-pair", "pair": 3}))["status"], 409)
        result = await worker.signal({"operation": "audio-pair", "pair": 2})
        self.assertEqual((result["status"], result["pair"], result["revision"]), (200, 2, 2))
        worker.audio.select.assert_called_once_with(2)
        worker.feed_ready.set.assert_called_once()
        worker.pipeline.set_state.assert_not_called()
        worker.peers["viewer"].close.assert_not_called()

    async def test_viewer_lease_is_scoped_to_the_private_viewer_key(self):
        """Another public viewer cannot renew or close an existing transport."""
        worker = load_worker(ROOT, "webrtc-output")(Mock())
        worker.context.status_snapshot.return_value = {"state": "running"}
        worker.pipeline = Mock()
        peer = SimpleNamespace(owner="first-session", closed=False, close=Mock())
        worker.peers = {"peer": peer}
        worker.renew_peer = Mock()
        request = {"peer_id": "peer", "owner": "another-session"}
        for operation in ("answer", "keepalive", "close"):
            result = await worker.signal({**request, "operation": operation})
            self.assertEqual(result["status"], 404)
        worker.renew_peer.assert_not_called()
        peer.close.assert_not_called()
        request["owner"] = peer.owner
        self.assertEqual((await worker.signal({**request, "operation": "keepalive"}))["status"], 200)
        worker.renew_peer.assert_called_once_with("peer", peer)
        self.assertEqual((await worker.signal({**request, "operation": "close"}))["status"], 200)
        peer.close.assert_called_once()
        self.assertFalse(worker.peers)

    def test_webrtc_output_registers_as_shm_consumer_without_a_configured_port(self):
        """Require a raw A/V connection and reject a manually specified TCP or UDP port."""
        schemas = SchemaRegistry(ROOT / "schemas" / "v1")
        modules = ModuleRegistry(ROOT / "plugins", schemas)
        modules.scan()
        module = modules.get("webrtc-output")
        self.assertEqual(module["ports"]["in"]["contract_type"], "raw_av")
        self.assertTrue(module["ports"]["in"]["required"])
        schema, uri, store = (module[name] for name in ("schema", "uri", "store"))
        schemas.validate_schema(schema, uri, store, {"bitrate_kbps": 4000, "video_mode": "720p", "preset": "p1"})
        for key, value in {
            "port": 8081, "video_profile": "constrained-baseline", "pixel_format": "NV12",
            "b_frames": 0, "video_bitrate_kbps": 4000, "max_viewers": 8, "gop_frames": 25,
            "spatial_aq": False, "temporal_aq": False,
        }.items():
            with self.subTest(key=key), self.assertRaises(ConfigError):
                schemas.validate_schema(schema, uri, store, {key: value})

    async def test_worker_socket_requires_a_declaration_and_running_worker(self):
        """Resolve a declared Unix socket only while the owning worker is running."""
        import socket

        schemas = SchemaRegistry(ROOT / "schemas" / "v1")
        modules = ModuleRegistry(ROOT / "plugins", schemas)
        modules.scan()
        endpoint = "webrtc-signalling"
        filename = modules.get_worker_socket("webrtc-output", endpoint)
        self.assertIsNotNone(filename)
        with TemporaryDirectory() as media_root:
            supervisor = Supervisor(ROOT, modules, None, media_root)
            entry = WorkerEntry(config={**node_config(), "type": "webrtc-output"}, instance_id=INSTANCE_ID,
                                status={"state": "running"}, process=SimpleNamespace(returncode=None))
            supervisor.entries[NODE_ID] = entry
            directory = Path(media_root) / INSTANCE_ID
            directory.mkdir()
            path = directory / filename
            path.touch()
            arguments = {"node_id": NODE_ID, "endpoint": endpoint}
            self.assertEqual(await supervisor.dispatch("worker_socket", arguments), {"socket": None})
            path.unlink()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                self.assertEqual(await supervisor.dispatch("worker_socket", arguments), {"socket": str(path)})
                self.assertEqual(await supervisor.dispatch("worker_socket", {**arguments, "endpoint": "undeclared"}),
                                 {"socket": None})
                entry.status["state"] = "waiting_source"
                self.assertEqual(await supervisor.dispatch("worker_socket", arguments), {"socket": None})

    def test_webrtc_uses_fixed_browser_profile_with_nvenc_defaults(self):
        """Keep the configured bitrate and enforce the browser profile and pixel format."""
        worker = load_worker(ROOT, "webrtc-output")(Mock())
        worker.settings = {"bitrate_kbps": 4500}
        settings = worker.video_settings()
        self.assertEqual(settings["bitrate_kbps"], 4500)
        self.assertEqual((settings["video_profile"], settings["pixel_format"]), ("constrained-baseline", "NV12"))
        self.assertEqual((settings["hardware_codec"], settings["preset"], settings["tune"]),
                         ("h264", "p1", "ultra-low-latency"))
        self.assertTrue(settings["zerolatency"])


def node_config():
    """Return inert config data; this fixture is never registered as a real plugin."""
    return {"schema_version": 1, "id": NODE_ID, "type": "fixture-input", "revision": 1, "settings_version": 1, "name": "Fixture", "enabled": True, "position": {"x": 0, "y": 0}, "settings": {}, "connections": {}, "secret_refs": {}}


class MemoryWriter:
    """Capture framed bytes without opening sockets or starting a subprocess."""

    def __init__(self):
        """Initialize an empty sequence of serialized writes."""
        self.frames = []

    def write(self, value):
        """Store a detached immutable frame."""
        self.frames.append(bytes(value))

    async def drain(self):
        """Complete immediately to isolate SDK lifecycle behavior."""
        return None


class MemoryStore:
    """Supply one config snapshot for cancellation tests, with no filesystem writes."""

    def get(self, node_id):
        """Return a detached fixture document for the expected node."""
        if node_id != NODE_ID:
            raise AssertionError("Unexpected fixture node")
        return node_config()


class NodeDeletionTests(unittest.TestCase):
    def test_delete_prunes_consumer_routes_and_rejects_reconnecting_deleted_source(self):
        """Preserve unrelated inputs and record backups for every rewritten config."""
        modules = ModuleRegistry(ROOT / "plugins", SchemaRegistry(ROOT / "schemas" / "v1"))
        modules.scan()
        consumer_id = INSTANCE_ID
        other_id = "10000000-0000-4000-8000-000000000003"
        dependent = {"source_node_id": NODE_ID, "source_port_id": "audio-01"}
        unrelated = {"source_node_id": other_id, "source_port_id": "out"}
        consumer = {**node_config(), "id": consumer_id, "type": "audio-mux", "revision": 4,
                    "connections": {"video": unrelated, "audio-01": dependent, "audio-02": dependent}}
        with TemporaryDirectory() as root:
            store = NodeConfigStore(root, modules)
            store.initialize()
            for config in (node_config(), consumer, {**node_config(), "id": other_id}):
                store._atomic_write(store.directory, f"{config['id']}.json", config)
            self.assertEqual(store.delete(NODE_ID, 1), {"deleted": NODE_ID, "consumers": (consumer_id,)})
            updated = store.get(consumer_id)
            self.assertEqual(updated["connections"], {"video": unrelated})
            self.assertEqual(updated["revision"], 5)
            self.assertEqual(store.get(other_id)["revision"], 1)
            backup = (store.backups / f"{consumer_id}.json").read_text(encoding="utf-8")
            self.assertEqual(json.loads(backup), consumer)
            self.assertFalse((store.directory / f"{NODE_ID}.json").exists())
            with self.assertRaises(ConfigError) as error:
                store.save({**updated, "revision": 6, "connections": consumer["connections"]}, 5)
            self.assertEqual(error.exception.code, "invalid_connection")


class GraphPresetTests(unittest.TestCase):
    """Cover scoped permissions, stale confirmations and recovery of graph writes."""

    def setUp(self):
        """Set up two saved configurations without launching a worker."""
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        modules = ModuleRegistry(ROOT / "plugins", SchemaRegistry(ROOT / "schemas" / "v1"))
        modules.scan()
        self.store = NodeConfigStore(temporary.name, modules)
        self.store.initialize()
        self.first = {**node_config(), "type": "audio-mux", "created_by": "a" * 24}
        self.second = {**self.first, "id": INSTANCE_ID}
        for config in (self.first, self.second):
            self.store.save(config, 0)
        self.viewer = {"role": "viewer", "id": "b" * 24, "allowed_node_types": []}
        self.admin = {"role": "admin", "id": "a" * 24, "allowed_node_types": []}

    def test_viewer_can_move_running_node_but_cannot_remove_or_edit_it(self):
        """Allow layout-only changes even when a worker is active."""
        moved = {**self.first, "position": {"x": 10, "y": 20}}
        document = capture_preset("Layout", [moved, self.second])
        preview = self.store.preview_preset(document, self.viewer)
        self.store.apply_preset(document, self.viewer, preview["token"], {NODE_ID})
        self.assertEqual(self.store.get(NODE_ID)["position"], moved["position"])
        with self.assertRaises(ConfigError) as stale:
            self.store.apply_preset(document, self.viewer, preview["token"], set())
        self.assertEqual(stale.exception.code, "revision_conflict")
        for invalid in ([moved], [{**moved, "name": "New name"}, self.second]):
            with self.assertRaises(ConfigError) as denied:
                self.store.preview_preset(capture_preset("Denied", invalid), self.viewer)
            self.assertEqual(denied.exception.status, 403)

    def test_partial_write_restores_nodes_with_their_original_revisions(self):
        """Fail on the second config write and verify the original graph survives."""
        document = capture_preset("Replacement", [{**self.first, "name": "First"}, {**self.second, "name": "Second"}])
        preview = self.store.preview_preset(document, self.admin)
        original_write = self.store._atomic_write

        def fail_on_second(directory, name, config):
            """Fail only for the new config, allowing its original to be restored."""
            if directory == self.store.directory and name == f"{INSTANCE_ID}.json" and config["revision"] == 2:
                raise OSError("simulated write failure")
            original_write(directory, name, config)

        with patch.object(self.store, "_atomic_write", side_effect=fail_on_second):
            with self.assertRaises(ConfigError) as failure:
                self.store.apply_preset(document, self.admin, preview["token"], set())
        self.assertEqual(failure.exception.code, "storage_uncertain")
        self.assertEqual(self.store.get(NODE_ID), self.first)
        self.assertEqual(self.store.get(INSTANCE_ID), self.second)
        self.assertFalse(self.store.preset_transaction.exists())


class WorkerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """Verify ownership, invalid transitions, transport gating and stop cancellation."""

    async def asyncSetUp(self):
        """Load the bundled schemas and a memory-only worker context."""
        self.schemas = SchemaRegistry(ROOT / "schemas" / "v1")
        self.writer = MemoryWriter()
        self.context = WorkerContext(node_config(), INSTANCE_ID, [], self.writer, self.schemas)

    async def test_context_config_is_detached(self):
        """Plugin edits cannot alter the SDK's applied config snapshot."""
        config = self.context.config
        config["settings"]["changed"] = True
        self.assertEqual(self.context.config["settings"], {})

    async def test_status_identity_is_immutable(self):
        """Reject a forged worker instance before emitting any bytes."""
        status = self.context.status_snapshot()
        status["instance_id"] = NODE_ID
        with self.assertRaises(ConfigError):
            await self.context.publish_status(status)
        self.assertEqual(self.writer.frames, [])

    async def test_invalid_transition_is_rejected(self):
        """A stopped worker cannot skip directly to running."""
        with self.assertRaises(ConfigError):
            await self.context.set_state("running")
        self.assertEqual(self.context.status_snapshot()["state"], "stopped")

    async def test_heartbeat_increases_revision_without_mutating_old_snapshot(self):
        """Published revisions advance even when the state does not change."""
        await self.context.set_state("starting")
        snapshot = self.context.status_snapshot()
        original = copy.deepcopy(snapshot)
        await self.context.publish_status(snapshot)
        self.assertEqual(snapshot, original)
        self.assertEqual(self.context.status_snapshot()["status_revision"], original["status_revision"] + 1)

    async def test_required_media_port_cannot_claim_readiness(self):
        """A producer cannot report running before a verified transport exists."""
        self.context.ports = [{"id": "media_out", "direction": "output", "required": True}]
        await self.context.set_state("starting")
        with self.assertRaises(ConfigError):
            await self.context.set_state("running")

    async def test_sdi_output_waits_for_the_next_frame_feed_deadline(self):
        """Keep an early frame pending and arm its existing play-ahead threshold."""
        worker = load_worker(ROOT, "sdi-output")(SimpleNamespace(set_state=AsyncMock()))
        worker.Gst = SimpleNamespace(SECOND=1_000_000_000, MSECOND=1_000_000)
        worker.settings = {"mode": "1080p50"}
        worker.preroll = 40_000_000
        worker.wrap_video_slot = Mock()
        worker.metrics = {"startup_drops": 0, "shm_skipped": 0}
        worker.pipeline = Mock()
        worker.sink_pads = [Mock(), Mock()]
        worker.sink_caps_dirty = True
        worker.running_time = Mock(side_effect=[0, 10_000_000])
        worker.push = Mock()
        worker.reader = Mock()
        worker.reader.read.side_effect = [MediaFrame(b"a", 0, 20_000_000),
                                          MediaFrame(b"b", 200_000_000, 20_000_000)]
        wakeup = SimpleNamespace(ready=Mock(), wait=AsyncMock(side_effect=[None, asyncio.CancelledError()]))
        app = Mock()
        app.get_property.return_value = 0
        loop = asyncio.get_running_loop()
        before = loop.time()
        plugin = sys.modules[type(worker).__module__]
        with patch.object(plugin, "check_bus"), self.assertRaises(asyncio.CancelledError):
            await worker.playout({"video": ("video", app, 8)}, wakeup)
        worker.push.assert_called_once()
        self.assertEqual(worker.push.call_args.args[4], worker.preroll)
        self.assertEqual(worker.reader.read.call_args_list, [
            call("video", newest=True, wrap_video=worker.wrap_video_slot),
            call("video", newest=False, wrap_video=worker.wrap_video_slot),
        ])
        feed_at = wakeup.wait.await_args.args[0]
        self.assertGreaterEqual(feed_at, before + 0.115)
        self.assertLessEqual(feed_at, loop.time() + 0.115)

    async def test_ndi_output_waits_for_first_render_and_future_frame(self):
        """Check the first render at its scheduled time and hold an early frame until it can be fed."""
        worker = load_worker(ROOT, "ndi-output")(SimpleNamespace(set_state=AsyncMock()))
        worker.Gst = SimpleNamespace(SECOND=1_000_000_000, CLOCK_TIME_NONE=-1)
        worker.metrics = {"shm_skipped": 0}
        worker.pipeline = Mock()
        worker.pipeline.get_base_time.return_value = 1
        worker.pipeline.get_clock.return_value.get_time.side_effect = [1, 10_000_001]
        worker.sink = Mock()
        worker.sink.get_property.return_value.get_value.side_effect = [0, 1]
        worker.wrap_video_slot = None
        worker.push = Mock()
        worker.reader = Mock()
        worker.reader.read.side_effect = [MediaFrame(b"a", 0, 20_000_000),
                                          MediaFrame(b"b", 200_000_000, 20_000_000)]
        wakeup = SimpleNamespace(ready=Mock(), wait=AsyncMock(side_effect=[None, asyncio.CancelledError()]))
        app = Mock()
        app.get_property.return_value = 0
        loop = asyncio.get_running_loop()
        before = loop.time()
        plugin = sys.modules[type(worker).__module__]
        with patch.object(plugin, "check_bus"), self.assertRaises(asyncio.CancelledError):
            await worker.playout({"video": ("video", app, 4)}, wakeup, 0.02)
        after = loop.time()
        worker.push.assert_called_once()
        worker.context.set_state.assert_awaited_once_with("running")
        render_at, feed_at = (item.args[0] for item in wakeup.wait.await_args_list)
        self.assertGreaterEqual(render_at, before + 0.04)
        self.assertLessEqual(render_at, after + 0.04)
        self.assertGreaterEqual(feed_at, before + 0.19)
        self.assertLessEqual(feed_at, after + 0.19)

    def test_sdi_and_ndi_outputs_count_only_submitted_borrowed_video(self):
        """Send borrowed and copied frames through the same timestamps while keeping PCM on its own path."""
        for node_type in ("sdi-output", "ndi-output"):
            with self.subTest(node_type=node_type):
                worker = load_worker(ROOT, node_type)(self.context)
                worker.Gst = SimpleNamespace(FlowReturn=SimpleNamespace(OK=0), CLOCK_TIME_NONE=-1)
                worker.audio_padding = {}
                worker.flags = ()
                worker.metrics = dict.fromkeys(("video_buffers", "audio_buffers", "shm_borrowed_video"), 0)
                app = Mock()
                app.emit.return_value = worker.Gst.FlowReturn.OK
                borrowed = MediaFrame(BorrowedVideo(object(), 8), 110, 20)
                copied = MediaFrame(b"abcdefgh", 120, 20)
                buffer = SimpleNamespace(pts=10, dts=worker.Gst.CLOCK_TIME_NONE)
                plugin = sys.modules[type(worker).__module__]
                with patch.object(plugin, "to_gst_buffer", return_value=buffer) as wrap:
                    worker.push("video", app, borrowed, 100, 1000)
                    wrap.assert_called_once_with(worker.Gst, borrowed, base=100, video_flags=0)
                    self.assertEqual(buffer.pts, 1010)
                    worker.push("video", app, copied, 100, 1000)
                    worker.push("audio", app, copied, 100, 1000)
                self.assertEqual(worker.metrics, {"video_buffers": 2, "audio_buffers": 1, "shm_borrowed_video": 1})

    def test_sdi_output_selects_smallest_supported_pcm_bank(self):
        """Choose the smallest hardware bank for a single or grouped PCM stream."""
        plugin = sys.modules[load_worker(ROOT, "sdi-output").__module__]
        for banks, expected in (([], (0, 2)), ([1], (1, 2)), ([2], (2, 2)),
                                ([4], (4, 8)), ([1, 1, 1, 1], (4, 8)),
                                ([8], (8, 8)), ([5, 4], (9, 16)), ([16], (16, 16))):
            with self.subTest(banks=banks):
                tracks = [{"channels": count, "sample_rate": 48000, "format": "F32LE", "layout": "interleaved"} for count in banks]
                self.assertEqual(plugin.audio_channel_counts(tracks), expected)
        with self.assertRaises(WorkerDiagnostic):
            plugin.audio_channel_counts([{"channels": 17, "sample_rate": 48000, "format": "F32LE", "layout": "interleaved"}])

    def test_sdi_output_pcm_padding_preserves_channel_order(self):
        """Verify padding on successive PCM frames and the offset of a second bank."""
        plugin = sys.modules[load_worker(ROOT, "sdi-output").__module__]
        stereo = struct.pack("<4h", 1000, -2000, 3000, -4000)
        for offset, expected in (
            (0, (1000, -2000, 0, 0, 0, 0, 0, 0, 3000, -4000, 0, 0, 0, 0, 0, 0)),
            (2, (0, 0, 1000, -2000, 0, 0, 0, 0, 0, 0, 3000, -4000, 0, 0, 0, 0)),
        ):
            with self.subTest(offset=offset):
                self.assertEqual(plugin.pad_pcm(stereo, 2, 2, 8, offset), struct.pack("<16h", *expected))

    def test_sdi_output_gstreamer_pads_four_channels_with_digital_silence(self):
        """Check the NDI float-to-SDI path, including silent slots and playout PTS."""
        from converter.node_sdk.gst_pipeline import check_bus, make, play
        from converter.node_sdk.gst_shm import gst

        worker = load_worker(ROOT, "sdi-output")(self.context)
        Gst = worker.Gst = gst()
        worker.pipeline = Gst.Pipeline.new("sdi-audio-padding-test")
        worker.metrics = {"audio_buffers": 0}
        sink = make(Gst, "appsink", caps=worker.pcm_caps(8, "S32LE"), sync=False, **{"async": False})
        track = {
            "channels": 4, "format": "F32LE", "endpoint_id": "audio",
            "caps": "audio/x-raw,format=F32LE,rate=48000,channels=4,layout=interleaved,channel-mask=(bitmask)0",
        }
        try:
            _, source, _ = worker.add_audio([track], sink, 8)["audio:0"]
            play(Gst, worker.pipeline)
            duration = Gst.SECOND // 48000
            frame = MediaFrame(struct.pack("<4f", 0.25, -0.25, 0.5, -0.5), pts=120, duration=duration)
            worker.push("audio:0", source, frame, origin=100, anchor=1000)
            sample = sink.emit("try-pull-sample", 2 * Gst.SECOND)
            check_bus(Gst, worker.pipeline)
            self.assertIsNotNone(sample)
            self.assertEqual(sample.get_caps().get_structure(0).get_int("channels"), (True, 8))
            buffer = sample.get_buffer()
            self.assertEqual((buffer.pts, buffer.duration), (1020, duration))
            pcm = struct.unpack("<8i", buffer.extract_dup(0, buffer.get_size()))
            for actual, expected in zip(pcm[:4], (1 << 29, -(1 << 29), 1 << 30, -(1 << 30))):
                self.assertAlmostEqual(actual, expected, delta=1)
            self.assertEqual(pcm[4:], (0, 0, 0, 0))
        finally:
            worker.pipeline.set_state(Gst.State.NULL)

    def test_srt_input_preserves_native_planar_video_with_padded_strides(self):
        """Write native planes in canonical order through both SHM copy paths."""
        from converter.node_sdk.gst_shm import gst

        worker = load_worker(ROOT, "srt-input")(self.context)
        Gst = worker.Gst = gst()
        import gi

        gi.require_version("GstVideo", "1.0")
        from gi.repository import GstVideo

        worker.GstVideo = GstVideo
        worker.metrics = {"video_frames": 0, "shm_drops": 0}
        frame = MediaFrame(b"", 0, 20_000_000)
        for fmt, planes, chroma_height in (
            ("NV12", (4, 4), 2), ("I420", (4, 2, 2), 2), ("P010_10LE", (8, 8), 2),
            ("I422_10LE", (8, 4, 4), 4),
        ):
            with self.subTest(format=fmt):
                caps = Gst.Caps.from_string(f"video/x-raw,format={fmt},width=4,height=4,framerate=50/1")
                info = worker.video_info = GstVideo.VideoInfo.new_from_caps(caps)
                worker.video_layout = worker.describe_video_layout()

                offsets = [4, 96, 176, 0]
                strides = [16, info.stride[1], 16, 0]
                padded = bytearray([255] * 240)
                expected = bytearray(info.size)
                for plane, width in enumerate(planes):
                    for row in range(4 if plane == 0 else chroma_height):
                        data = bytes(range(32 * plane + width * row, 32 * plane + width * (row + 1)))
                        source = offsets[plane] + row * strides[plane]
                        target = info.offset[plane] + row * info.stride[plane]
                        padded[source:source + width] = data
                        expected[target:target + width] = data
                buffer = Gst.Buffer.new_allocate(None, len(padded), None)
                buffer.fill(0, bytes(padded))
                meta = GstVideo.buffer_add_video_meta_full(
                    buffer, GstVideo.VideoFrameFlags.NONE, info.finfo.format, 4, 4, len(planes), offsets, strides)
                self.assertIsNotNone(meta)
                sample = Gst.Sample.new(buffer, caps, None, None)
                result = bytearray([255] * info.size)

                def write_direct(endpoint, written_frame, payload):
                    """Copy borrowed planes before the GStreamer mapping closes."""
                    self.assertIsInstance(payload, PlanarRows)
                    payload.copy_into(result, 0)
                    return True

                with (
                    patch.object(worker, "commit_frame", side_effect=write_direct) as commit,
                    patch.object(worker, "canonical_video_buffer", wraps=worker.canonical_video_buffer) as repack,
                ):
                    worker.write("video", frame, sample)
                    commit.assert_called_once()
                    repack.assert_not_called()
                self.assertEqual(result, expected)

                def write_repacked(endpoint, written_frame, payload):
                    """Compare the fallback bytes while the repacked buffer is mapped."""
                    self.assertEqual(bytes(payload), bytes(expected))
                    return True

                worker.video_layout = ()
                with patch.object(worker, "commit_frame", side_effect=write_repacked) as commit:
                    worker.write("video", frame, sample)
                    commit.assert_called_once()

    def test_nvenc_readers_borrow_one_slot_without_blocking_the_writer(self):
        """Hold one frame in two GstBuffers while SHM advances and a reader closes."""
        from contextlib import closing

        Gst = gst()
        wrap = video_slot_wrapper()
        self.assertIsNotNone(wrap, "GstAllocators GI is required for the SHM borrowing check")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "video.ring"
            with (
                closing(Ring(path, 2, 16, create=True, reserved=True)) as writer,
                closing(Ring(path, 2, 16, reserved=True)) as first,
                closing(Ring(path, 2, 16, reserved=True)) as second,
            ):
                self.assertTrue(writer.write(MediaFrame(b"original", 100, 20)))
                samples = first.read(wrap=wrap), second.read(wrap=wrap)
                for sample in samples:
                    self.assertIsInstance(sample.data, BorrowedVideo)
                del sample
                self.assertEqual(samples[0].data.memory.offset, samples[1].data.memory.offset)
                a, b = (to_gst_buffer(Gst, sample) for sample in samples)
                del samples

                self.assertTrue(writer.write(MediaFrame(b"second", 120, 20)))
                limit_sample = first.read(wrap=wrap)
                self.assertEqual(limit_sample.data, b"second")
                self.assertTrue(writer.write(MediaFrame(b"third", 140, 20)))
                first.close()
                self.assertEqual(a.extract_dup(0, a.get_size()), b"original")
                del a
                self.assertEqual(b.extract_dup(0, b.get_size()), b"original")
                del b

                resumed = second.read(newest=True, wrap=wrap)
                self.assertIsInstance(resumed.data, BorrowedVideo)
                current = to_gst_buffer(Gst, resumed)
                self.assertEqual(current.extract_dup(0, current.get_size()), b"third")

    def test_mpegts_budget_includes_enabled_pairs_and_headroom(self):
        """Allow legacy variable TS and validate automatic and manual TS bitrate budgets."""
        mux_bitrate = node_module("x264-encoder", "mpegts_mux").mux_bitrate
        settings = {"bitrate_kbps": 6000, "rate_control": "cbr", "audio_pairs": [
            {"enabled": True, "codec": "aac-mpeg4", "bitrate_kbps": 192},
            {"enabled": False, "codec": "pcm"},
        ]}
        self.assertEqual(mux_bitrate(settings), (0, 0))
        settings["mux_rate_mode"] = "auto"
        self.assertEqual(mux_bitrate(settings), (6900, 6900))
        settings["audio_pairs"][1]["enabled"] = True
        self.assertEqual(mux_bitrate(settings), (9800, 9800))
        settings.update(mux_rate_mode="manual", mux_bitrate_kbps=9700)
        with self.assertRaisesRegex(WorkerDiagnostic, "9800"):
            mux_bitrate(settings)
        settings["mux_bitrate_kbps"] = 10000
        self.assertEqual(mux_bitrate(settings), (10000, 9800))
        settings["rate_control"] = "cqp"
        with self.assertRaises(WorkerDiagnostic):
            mux_bitrate(settings)

    def test_srt_input_decodes_audio_by_demux_caps(self):
        """Select MPEG Layer II and PCM independently of AAC on each track."""
        from converter.node_sdk.gst_shm import gst

        worker = load_worker(ROOT, "srt-input")(self.context)
        Gst = worker.Gst = gst()
        for media_caps, factories in (
            ("audio/mpeg,mpegversion=4", ["aacparse", "avdec_aac"]),
            ("audio/mpeg,mpegversion=1", ["mpegaudioparse", "avdec_mp2float"]),
            ("audio/x-smpte-302m", ["avdec_s302m"]),
        ):
            with self.subTest(caps=media_caps), patch.object(sys.modules[type(worker).__module__], "make") as make:
                caps = Gst.Caps.from_string(media_caps)
                worker.audio_chain(caps.get_structure(0))
                self.assertEqual([call.args[1] for call in make.call_args_list],
                                 [*factories, "audioconvert", "audioresample", "capsfilter"])

    def test_network_inputs_keep_mono_bindings_to_the_decoded_tracks(self):
        """Check per-channel provenance, ordering, timestamps and ring-local discontinuities."""
        old_tracks = ("audio-0101", "audio-0102")
        for node_type in ("srt-input", "udp-ts-input"):
            with self.subTest(node_type=node_type):
                worker = load_worker(ROOT, node_type)(self.context)
                worker.Gst = Mock()
                worker.streams = {key: (None, {"channels": 2}) for key in old_tracks}
                worker.audio_endpoints = {}
                worker.generation = Mock()
                worker.discontinuous = {old_tracks[0]}
                worker.generation.write.side_effect = [True, False, True, True, True, True]
                plugin = sys.modules[type(worker).__module__]
                with patch.object(plugin, "describe_caps", side_effect=lambda caps, endpoint, video: {"endpoint_id": endpoint}):
                    audio, buffers = worker.build_mono_outputs(old_tracks)

                endpoints = [f"{track}-ch-{index:02d}" for track in old_tracks for index in (1, 2)]
                self.assertEqual(list(buffers), endpoints)
                self.assertEqual([stream["endpoint_id"] for stream in audio], endpoints)
                self.assertEqual([stream["source_track"] for stream in audio], [
                    {"track_id": track, "channel_index": index, "channel_count": 2}
                    for track in old_tracks for index in (1, 2)
                ])
                worker.Gst.Caps.from_string.assert_called_once_with(
                    "audio/x-raw,format=F32LE,rate=48000,channels=1,layout=interleaved")
                payload = struct.pack("<4f", 0.25, -0.5, 0.75, -1.0)
                self.assertFalse(worker.write_audio(old_tracks[0], MediaFrame(b"", 100, 100, 90), payload))
                self.assertTrue(worker.write_audio(old_tracks[1], MediaFrame(b"", 100, 100, 90), payload))
                self.assertTrue(worker.write_audio(old_tracks[0], MediaFrame(b"", 200, 100, 190), payload))
                first, second, other_left, other_right, next_left, next_right = [
                    item.args for item in worker.generation.write.call_args_list
                ]
                self.assertEqual([first[0], second[0], other_left[0], other_right[0]], endpoints)
                self.assertEqual(first[1].data, struct.pack("<2f", 0.25, 0.75))
                self.assertEqual(second[1].data, struct.pack("<2f", -0.5, -1.0))
                self.assertTrue(first[1].flags & DISCONT)
                self.assertTrue(second[1].flags & DISCONT)
                self.assertFalse(other_left[1].flags & DISCONT)
                self.assertFalse(next_left[1].flags & DISCONT)
                self.assertTrue(next_right[1].flags & DISCONT)
                self.assertEqual((next_right[1].pts, next_right[1].dts, next_right[1].duration), (200, 190, 100))

    def test_srt_mpegts_links_the_socket_directly_to_the_decode_pipeline(self):
        """Use native transport buffers for TS and retain an appsrc for Matroska."""
        worker_class = load_worker(ROOT, "srt-input")
        worker = worker_class(self.context)
        worker.Gst = Mock()
        worker.make_source = Mock()
        worker.wakeup = Mock()
        plugin = sys.modules[worker_class.__module__]
        with patch.object(plugin, "make") as make:
            worker.matroska = False
            elements = worker.input_elements()
            self.assertIs(elements[0], worker.make_source.return_value)
            self.assertEqual([call.args[1] for call in make.call_args_list], ["queue", "capsfilter"])
            self.assertFalse(worker.packet_received)
            make.reset_mock()

            worker.matroska = True
            self.assertEqual(worker.input_elements(), [worker.app])
            self.assertEqual(make.call_args.args[1], "appsrc")

    async def test_srt_mpegts_audio_stall_waits_before_rebuilding(self):
        """Withdraw stale A/V and give the existing pipeline a chance to resume."""
        worker = load_worker(ROOT, "srt-input")(self.context)
        worker.matroska = worker.hardware = False
        worker.sinks = {}
        worker.wakeup = CaptureWakeup(Mock())
        worker.frames = {"video": object()}
        worker.discontinuous = set()
        worker.startup_video_queue = None
        worker.generation = object()
        worker.signal_timeout = 3
        worker.last_sample = {"video": 24, "audio-101": 20}
        worker.open_generation = AsyncMock()

        async def withdraw(reason):
            """Simulate the withdrawal without opening IPC or SHM."""
            worker.generation = None

        worker.reset = AsyncMock(side_effect=withdraw)
        self.assertIsNone(await worker.drain_decoder(24, 20))
        worker.reset.assert_awaited_once_with("audio_timeout")
        self.assertEqual(worker.frames, {})
        self.assertEqual(worker.generation_wait_since, 24)

        worker.last_sample["video"] = 35
        reason = await worker.drain_decoder(35, 20)
        self.assertEqual(reason, "av_timeline_timeout")
        self.assertNotIn(reason, worker.transport_end_reasons)

    async def test_capture_wakeup_drains_audio_bursts_without_monopolizing_the_loop(self):
        """Bound video and audio independently and rearm when either queue may have more."""
        wakeup = CaptureWakeup(Mock())
        sinks = (("video", Mock()), ("audio", Mock()))
        ingest = AsyncMock(return_value=True)
        self.assertTrue(await node_module("ndi-input").drain_capture(wakeup, sinks, ingest, 0))
        endpoints = [call.args[0] for call in ingest.await_args_list]
        self.assertEqual(endpoints[:8], ["video", "audio"] * 4)
        self.assertEqual(endpoints[8:], ["audio"] * 12)
        self.assertTrue(wakeup.ready.is_set())
        await wakeup.wait()
        self.assertFalse(wakeup.ready.is_set())

    async def test_mpegts_input_retries_a_jpegxs_decode_failure_once(self):
        """Rebuild after a damaged JPEG XS frame and surface a repeat failure."""
        error = WorkerDiagnostic("pipeline_error", "GStreamer svtjpegxsdec: gst-stream-error-quark/7.")
        for node_type in ("srt-input", "udp-ts-input"):
            with self.subTest(node_type=node_type):
                worker = load_worker(ROOT, node_type)(self.context)
                worker.matroska = worker.hardware = False
                worker.decoder = "svtjpegxsdec"
                worker.metrics = {}
                worker.rejected_decoders, worker.software_fallbacks, worker.hardware_failures = set(), set(), {}
                worker.build_pipeline = Mock()
                worker.close_pipeline = Mock()
                worker.forward = AsyncMock(side_effect=(error, error))
                worker.reset = AsyncMock()

                with self.assertRaises(WorkerDiagnostic):
                    await worker.receive()

                self.assertEqual(worker.build_pipeline.call_count, 2)
                self.assertEqual(worker.reset.await_args_list[0].args, ("jpegxs_decode_error",))

    def test_nvenc_deinterlaces_source_before_converting_to_encoder_format(self):
        """Build a progressive branch at field cadence or the configured output rate."""
        from converter.node_sdk.gst_shm import gst

        Gst = gst()
        from converter.node_sdk.gst_pipeline import make as make_element

        def make_encoder_or_filter(Gst, factory, **properties):
            """Use an identity in place of the hardware encoder for this branch check."""
            return make_element(Gst, "identity" if factory == "nvenc-test" else factory, **properties)

        for codec, source_format, target_format, source_rate, mode, expected_rate in (
            ("h264", "v210", "NV12", (25, 1), "source", (50, 1)),
            ("hevc", "v210", "P010_10LE", (30000, 1001), "source", (60000, 1001)),
            ("hevc", "P010_10LE", "P010_10LE", (25, 1), "1080p25", (25, 1)),
        ):
            with self.subTest(codec=codec, source_format=source_format, mode=mode):
                mpegts_video = node_module("nvh264-encoder" if codec == "h264" else "nvh265-encoder", "mpegts_video")
                n, d = source_rate
                description = {"width": 1920, "height": 1080, "format": source_format,
                               "framerate": {"fps_num": n, "fps_den": d}, "interlace_mode": "interleaved",
                               "field_order": "top-field-first",
                               "caps": f"video/x-raw,format={source_format},width=1920,height=1080,framerate={n}/{d},"
                                       "interlace-mode=interleaved,field-order=top-field-first"}
                settings = {"video_codec": codec, "hardware_codec": codec, "video_mode": mode,
                            "pixel_format": target_format, "video_profile": "main"}
                with (
                    patch.object(mpegts_video, "make", side_effect=make_encoder_or_filter),
                    patch.object(mpegts_video, "profile_sink_caps", return_value=Gst.Caps.from_string(
                        f"video/x-raw,format={target_format},interlace-mode=progressive")),
                    patch.object(mpegts_video, "configure_nvenc") as configure,
                ):
                    elements = mpegts_video.build_video(Gst, description, settings, nvenc_factory="nvenc-test")
                names = [element.get_factory().get_name() for element in elements]
                position = names.index("identity")
                self.assertEqual(names[:4], ["videoconvert", "capsfilter", "deinterlace", "videoconvert"])
                self.assertEqual("videorate" in names[:position], mode == "1080p25")
                caps = elements[position - 1].get_property("caps").get_structure(0)
                self.assertEqual(caps.get_string("format"), target_format)
                self.assertEqual(caps.get_string("interlace-mode"), "progressive")
                self.assertEqual(caps.get_fraction("framerate"), (True, *expected_rate))
                self.assertEqual(configure.call_args.args[2], expected_rate)

    def test_webrtc_1080p50_caps_accept_interlaced_1080i50_input(self):
        """Check upstream caps queries through a linked field-rate conversion chain."""
        from converter.node_sdk.gst_pipeline import link_chain, make

        Gst = gst()
        video = node_module("webrtc-output", "video")
        for pixel_format in ("UYVY", "v210"):
            with self.subTest(pixel_format=pixel_format):
                raw = Gst.Caps.from_string(
                    f"video/x-raw,format={pixel_format},width=1920,height=1080,framerate=25/1,"
                    "interlace-mode=interleaved,field-order=top-field-first"
                )
                source = {"format": pixel_format, "width": 1920, "height": 1080,
                          "framerate": {"fps_num": 25, "fps_den": 1}, "interlace_mode": "interleaved",
                          "caps": raw.to_string()}
                settings = {"video_mode": "source", "pixel_format": "NV12", "video_profile": "constrained-baseline"}
                with patch.object(video, "profile_sink_caps", return_value=Gst.Caps.new_any()), patch.object(video, "configure_nvenc"):
                    branch = video.build_video(Gst, source, settings, nvenc_factory="identity")[:-4]
                pipeline = Gst.Pipeline.new(None)
                link_chain(pipeline, *branch, make(Gst, "fakesink"))
                offered = branch[0].get_static_pad("sink").query_caps(raw)
                self.assertFalse(offered.is_empty(), f"1080i50 {pixel_format} rejected by the 1080p50 branch")

    def test_jpegxs_encoder_interlaced_signals_field_height_to_mux(self):
        """Use the full raster at the encoder input and the codestream field height at the mux."""
        from converter.node_sdk.gst_shm import gst

        video = node_module("jpegxs-encoder", "mpegts_video")
        Gst = gst()
        settings = {"video_codec": "jpegxs", "video_mode": "source", "pixel_format": "I422_10LE"}
        caps = "video/x-raw,format=I422_10LE,width=1920,height=1080,framerate=25/1"
        description = {"width": 1920, "height": 1080, "format": "I422_10LE",
                       "framerate": {"fps_num": 25, "fps_den": 1}, "interlace_mode": "interleaved",
                       "field_order": "top-field-first",
                       "caps": caps + ",interlace-mode=interleaved,field-order=top-field-first"}
        chain = video.build_video(Gst, description, settings)
        self.assertEqual([element.get_factory().get_name() for element in chain],
                         ["svtjpegxsenc", "capsfilter", "capssetter"])
        self.assertEqual(chain[-1].get_property("caps").get_structure(0).get_int("height"), (True, 540))
        description.update(interlace_mode="progressive", field_order=None, caps=caps + ",interlace-mode=progressive")
        chain = video.build_video(Gst, description, settings)
        self.assertEqual([element.get_factory().get_name() for element in chain], ["svtjpegxsenc", "capsfilter"])

    def test_x264_encoder_cbr_sets_vbv_and_hrd(self):
        """Apply the H.264 CBR configuration to the interlaced encoder as well."""
        video = node_module("x264-encoder", "mpegts_video")
        encoder = Mock()
        settings = {"bitrate_kbps": 8000, "b_frames": 0, "rate_control": "cbr"}
        with patch.object(video, "set_enum") as set_enum:
            video.configure_encoder(Mock(), encoder, settings, True)
        encoder.set_property.assert_any_call("interlaced", True)
        encoder.set_property.assert_any_call("vbv-buf-capacity", 1000)
        set_enum.assert_any_call(encoder, "pass", "cbr")
        set_enum.assert_any_call(encoder, "nal-hrd", "cbr")

    def test_jpegxs_encoder_validates_pixel_format(self):
        """Accept 12-bit 4:2:2 but reject 4:2:0 in the JPEG XS encoder settings."""
        schema, uri, store = self.schemas.plugin_schema(ROOT / "plugins" / "jpegxs-encoder")
        settings = {"video_mode": "source", "pixel_format": "I422_12LE", "jpegxs": {"bits_per_pixel": 3.75},
                    "audio_pairs": [{"enabled": True, "source_pair": 1, "codec": "aac-mpeg4", "mode": "stereo"}]}
        self.schemas.validate_schema(schema, uri, store, settings)
        with self.assertRaises(ConfigError):
            self.schemas.validate_schema(schema, uri, store, dict(settings, pixel_format="I420"))

    def test_jpegxs_mux_uses_frame_rate_and_source_caps(self):
        """Budget two interlaced fields as one frame and defer source-mode validation until caps arrive."""
        mux_bitrate = node_module("jpegxs-encoder", "mpegts_mux").mux_bitrate
        settings = {"video_codec": "jpegxs", "video_mode": "1080i50", "mux_rate_mode": "auto",
                    "jpegxs": {"bits_per_pixel": 3}, "audio_pairs": [{"enabled": True, "codec": "aac-mpeg4"}]}
        self.assertEqual(mux_bitrate(settings), (171300, 171300))
        settings.update(video_mode="source", mux_rate_mode="manual", mux_bitrate_kbps=170000)
        self.assertEqual(mux_bitrate(settings), (0, 0))
        video = {"width": 1920, "height": 1080, "framerate": {"fps_num": 25, "fps_den": 1}}
        with self.assertRaisesRegex(WorkerDiagnostic, "171300"):
            mux_bitrate(settings, video)

    def test_encoder_keyframe_seconds_follow_output_frame_rate(self):
        """Use frame rate rather than field rate and keep existing frame-count settings."""
        video = node_module("x264-encoder", "mpegts_video")
        for mode, expected in (("1080p50", 50), ("1080i50", 25), ("1080i5994", 30), ("1080p2398", 24)):
            with self.subTest(mode=mode):
                self.assertEqual(video.key_interval_frames({}, *video.MODES[mode][2:]), expected)
        self.assertEqual(video.key_interval_frames({"gop_seconds": 0.5}, 50, 1), 25)
        self.assertEqual(video.key_interval_frames({"gop_seconds": 0.02}, 25, 1), 1)
        self.assertEqual(video.key_interval_frames({"gop_frames": 50}, 25, 1), 50)

    async def test_encoders_wait_for_queue_space_and_the_next_frame_deadline(self):
        """Wait on a full queue without spinning and preserve the existing push-ahead window."""
        for node_type in ("nvh264-encoder", "nvh265-encoder", "x264-encoder", "jpegxs-encoder"):
            with self.subTest(node_type=node_type):
                worker = load_worker(ROOT, node_type)(self.context)
                worker.Gst = SimpleNamespace(SECOND=1_000_000_000, CLOCK_TIME_NONE=-1)
                worker.pipeline = Mock()
                worker.pipeline.get_base_time.return_value = 1
                worker.pipeline.get_clock.return_value.get_time.side_effect = [400_000_001, 420_000_001, 430_000_001]
                worker.reader = Mock()
                worker.reader.read.return_value = MediaFrame(b"next", 200_000_000, 20_000_000)
                worker.metrics = {"shm_skipped": 0}
                worker.push = Mock()
                worker.drain_mux = AsyncMock(return_value=False)
                app = Mock()
                app.get_property.side_effect = [4, 4, 0, 4]
                wakeup = SimpleNamespace(ready=Mock(), wait=AsyncMock(side_effect=[None, None, asyncio.CancelledError()]))
                first_frame = MediaFrame(b"first", 0, 20_000_000)
                loop = asyncio.get_running_loop()
                before = worker.last_output = loop.time()
                with patch.object(sys.modules[type(worker).__module__], "check_bus"), self.assertRaises(asyncio.CancelledError):
                    await worker.feed("video", app, {}, first_frame, wakeup=wakeup)
                after = loop.time()
                worker.push.assert_called_once()
                wakeup.ready.set.assert_called_once()
                retry_at, _, feed_at = (item.args[0] for item in wakeup.wait.await_args_list)
                self.assertGreaterEqual(retry_at, before + 0.1)
                self.assertLessEqual(retry_at, after + 0.1)
                self.assertGreaterEqual(feed_at, before + 0.17)
                self.assertLessEqual(feed_at, after + 0.17)

    async def test_jpegxs_startup_waits_for_caps_notification(self):
        """Wait on the encoder wakeup until the JPEG XS input caps become current."""
        worker = load_worker(ROOT, "jpegxs-encoder")(self.context)
        worker.Gst, worker.pipeline = Mock(), Mock()
        sink = Mock()
        sink.get_current_caps.side_effect = [None, Mock()]
        wakeup = SimpleNamespace(wait=AsyncMock())
        with patch.object(sys.modules[type(worker).__module__], "check_bus") as check_bus:
            await worker.wait_encoder_caps(sink, wakeup)
        wakeup.wait.assert_awaited_once()
        check_bus.assert_called_once_with(worker.Gst, worker.pipeline)

    async def test_encoder_retries_full_appsrc_until_the_frame_expires(self):
        """Send after transient queue pressure and count a drop only after the deadline."""
        worker_class = load_worker(ROOT, "x264-encoder")
        first_frame = MediaFrame(b"video", pts=0, duration=20_000_000)
        cases = ((420_000_000, 0, False), (500_000_000, 4, True), (810_000_000, 4, True))
        for now, queue_level, expires in cases:
            with self.subTest(now=now):
                worker = worker_class(self.context)
                worker.Gst = SimpleNamespace(CLOCK_TIME_NONE=-1, SECOND=1_000_000_000)
                clock = Mock()
                clock.get_time.side_effect = [400_000_001, now + 1, EOFError]
                worker.pipeline = Mock()
                worker.pipeline.get_clock.return_value = clock
                worker.pipeline.get_base_time.return_value = 1
                worker.reader = Mock()
                worker.reader.read.return_value = None
                worker.last_output = asyncio.get_running_loop().time()
                worker.drain_mux = AsyncMock(return_value=False)
                wakeup = SimpleNamespace(ready=Mock(), wait=AsyncMock())
                worker.push = Mock(side_effect=EOFError)
                worker.metrics = dict.fromkeys(("late_drops", "encoder_backpressure_drops",
                                                "encoder_video_backpressure_drops"), 0)
                app = Mock()
                app.get_property.side_effect = (4, 4, queue_level, 4)
                with patch.object(sys.modules[worker_class.__module__], "check_bus"), self.assertRaises(EOFError):
                    await worker.feed("video", app, {}, first_frame, wakeup=wakeup)
                if expires:
                    worker.push.assert_not_called()
                else:
                    worker.push.assert_called_once_with(
                        [(app,)], MediaFrame(b"video", 0, 20_000_000, flags=DISCONT), 0, 500_000_000, video=True)
                self.assertEqual(worker.metrics["encoder_backpressure_drops"], int(expires))
                self.assertEqual(worker.metrics["encoder_video_backpressure_drops"], int(expires))
                self.assertEqual(worker.metrics["late_drops"], 0)

    def test_srt_ts_output_requires_an_encoder_edge(self):
        """Accept either encoder while rejecting raw video on the MPEG-TS SRT input."""
        modules = ModuleRegistry(ROOT / "plugins", self.schemas)
        modules.scan()
        self.assertIn("srt-ts-output", modules.modules)
        for encoder in ("x264-encoder", "jpegxs-encoder"):
            with self.subTest(encoder=encoder):
                self.assertIn(encoder, modules.modules)
                nodes = {NODE_ID: {"type": encoder, "connections": {}}, INSTANCE_ID: {
                    "type": "srt-ts-output", "connections": {"in": {"source_node_id": NODE_ID, "source_port_id": "out"}}}}
                self.assertFalse(any(issue["severity"] == "error" for issue in modules.validate_graph(nodes)))
                nodes[NODE_ID]["type"] = "sdi-input"
                self.assertTrue(any(issue["code"] == "invalid_connection" for issue in modules.validate_graph(nodes)))

    def test_srt_ts_output_hands_full_blocks_to_the_srt_sink(self):
        """Keep the packetizer in srtsink and size the socket for high-bitrate TS."""
        worker_class = load_worker(ROOT, "srt-ts-output")
        worker = worker_class(self.context)
        worker.Gst = Mock()
        worker.settings = {"mode": "caller", "address": "127.0.0.1", "port": 15008, "latency_ms": 500}
        worker.listener = False
        plugin = sys.modules[worker_class.__module__]
        with patch.object(plugin, "make", side_effect=(Mock(), Mock())) as make, patch.object(plugin, "link_chain") as link:
            app = worker.build_pipeline()

        source, sink = make.call_args_list
        self.assertEqual((source.args[1], sink.args[1]), ("appsrc", "srtsink"))
        self.assertIn("payloadsize=1316", sink.kwargs["uri"])
        self.assertFalse(sink.kwargs["sync"])
        link.assert_called_once_with(worker.pipeline, app, worker.sink)
        socket_buffer_query = node_module("srt-input").socket_buffer_query
        receive_options = dict(part.split("=") for part in socket_buffer_query(500, sending=False).split("&"))
        self.assertGreaterEqual(int(receive_options["rcvbuf"]), 300_000_000 // 8 // 2)
        self.assertGreaterEqual(int(receive_options["fc"]) * 1316, int(receive_options["rcvbuf"]))

    def test_udp_ts_output_packetizes_without_a_per_datagram_clock_wait(self):
        """Build UDP and RTP packetizers from the live SHM source timestamps."""
        worker_class = load_worker(ROOT, "udp-ts-output")
        plugin = sys.modules[worker_class.__module__]
        for mode, packetizer, options in (
            ("udp", "tsparse", {"alignment": 7, "set_timestamps": False}),
            ("rtp", "rtpmp2tpay", {"pt": 33, "mtu": 1328}),
        ):
            with self.subTest(mode=mode), patch.object(plugin, "make") as make, patch.object(plugin, "link_chain"):
                worker = worker_class(self.context)
                worker.Gst = Mock()
                worker.settings = {"mode": mode, "address": "127.0.0.1", "port": 1234}
                worker.build_pipeline(Mock())
                source, packetize, sink = make.call_args_list
                self.assertEqual([call.args[1] for call in (source, packetize, sink)],
                                 ["appsrc", packetizer, "udpsink"])
                self.assertTrue(source.kwargs["do_timestamp"])
                self.assertEqual(packetize.kwargs, options)
                self.assertFalse(sink.kwargs["sync"])

    def test_udp_ts_output_retains_the_first_block_of_a_fresh_generation(self):
        """Start at the initial tables on a restart and join live when the initial block is stale."""
        worker_class = load_worker(ROOT, "udp-ts-output")
        worker = worker_class(self.context)
        worker.reader = Mock()
        now = 1_000_000_000
        first = MediaFrame(b"tables", now - 10_000_000, 1, sequence=1)
        stale = MediaFrame(b"tables", now - 500_000_000, 1, sequence=1)
        live = MediaFrame(b"live", now - 1_000_000, 1, sequence=40)
        with patch.object(sys.modules[worker_class.__module__], "monotonic_ns", return_value=now):
            worker.reader.read.side_effect = (first, stale, live)
            self.assertIs(worker.read_start("ts"), first)
            worker.reader.read.assert_called_once_with("ts")
            self.assertIs(worker.read_start("ts"), live)
            worker.reader.read.assert_called_with("ts", newest=True)

    async def test_srt_ts_output_pushes_blocks_after_shm_discontinuities(self):
        """Forward both types of SHM gaps through the same appsrc as the initial block."""
        worker_class = load_worker(ROOT, "srt-ts-output")
        worker = worker_class(None)
        worker.Gst = Mock()
        worker.pipeline = Mock()
        worker.metrics = {"shm_skipped": 0}
        worker.reader = Mock()
        frames = (
            MediaFrame(b"\x47" * 188, pts=0, duration=1, skipped=10),
            MediaFrame(b"\x47" * 188, pts=4, duration=1, skipped=3),
            MediaFrame(b"\x47" * 188, pts=5, duration=1, flags=DISCONT),
            MediaFrame(b"\x47" * 188, pts=6, duration=1),
        )
        buffers = [Mock() for _ in frames]
        worker.reader.read.side_effect = (*frames, EOFError)
        worker.Gst.Buffer.new_wrapped.side_effect = buffers
        app = Mock()
        app.get_property.return_value = 0
        app.emit.return_value = worker.Gst.FlowReturn.OK

        with patch.object(sys.modules[worker_class.__module__], "check_bus"), self.assertRaises(EOFError):
            await worker.feed("ts", app, SimpleNamespace(ready=Mock(), wait=AsyncMock()))

        self.assertEqual([call.args for call in app.emit.call_args_list], [("push-buffer", buf) for buf in buffers])
        buffers[0].set_flags.assert_not_called()
        buffers[1].set_flags.assert_called_once_with(worker.Gst.BufferFlags.DISCONT)
        buffers[2].set_flags.assert_called_once_with(worker.Gst.BufferFlags.DISCONT)
        buffers[3].set_flags.assert_not_called()
        self.assertEqual(worker.metrics["shm_skipped"], 4)

    async def test_ts_outputs_wait_for_capacity_without_polling(self):
        """Wait at a full queue and send the first block when a capacity event arrives."""
        for node_type in ("srt-ts-output", "udp-ts-output"):
            with self.subTest(node_type=node_type):
                worker_class = load_worker(ROOT, node_type)
                worker = worker_class(self.context)
                worker.Gst, worker.pipeline = Mock(), Mock()
                worker.reader = Mock()
                worker.report_progress = AsyncMock(return_value=(0, 0))
                frame = MediaFrame(b"\x47" * 188, pts=0, duration=1)
                worker.reader.read.side_effect = (frame, None) if node_type == "srt-ts-output" else (None,)
                if node_type == "udp-ts-output":
                    worker.read_start = Mock(return_value=frame)
                app = Mock()
                app.get_property.side_effect = (8, 0)
                app.emit.return_value = worker.Gst.FlowReturn.OK
                ready = Mock()
                deadlines = []

                async def wait(deadline):
                    """Simulate the first capacity event and stop after the next block is submitted."""
                    deadlines.append(deadline)
                    if len(deadlines) == 1:
                        worker.reader.read.assert_not_called()
                        ready.set.assert_not_called()
                        return
                    raise asyncio.CancelledError

                wakeup = SimpleNamespace(ready=ready, wait=wait)
                loop = asyncio.get_running_loop()
                before = loop.time()
                with patch.object(sys.modules[worker_class.__module__], "check_bus"), self.assertRaises(asyncio.CancelledError):
                    if node_type == "srt-ts-output":
                        await worker.feed("ts", app, wakeup)
                    else:
                        await worker.feed("ts", worker.pipeline, app, Mock(), wakeup)
                self.assertGreaterEqual(deadlines[0], before + 0.25)
                self.assertLessEqual(deadlines[0], loop.time() + 0.25)
                app.emit.assert_called_once()
                ready.set.assert_called_once()

    def test_mpegts_contract_has_one_packet_endpoint(self):
        """Accept an opaque TS endpoint and reject a declaration mixing raw A/V and TS."""
        generation = "30000000-0000-4000-8000-000000000001"
        contract = {"schema_version": 1, "source_node_id": NODE_ID, "source_port_id": "out",
                    "instance_id": INSTANCE_ID, "contract_revision": 1, "transport_generation": generation,
                    "state": "ready", "video": None, "audio": [], "mpeg_ts": {"endpoint_id": "ts", "packet_size": 188},
                    "endpoints": [{"endpoint_id": "ts", "transport": "shm", "descriptor_version": RING_VERSION,
                                   "descriptor": {"abi": RING_ABI, "slots": 64, "slot_bytes": 1316}}],
                    "timing": {"model_version": 1, "clock_domain_id": generation, "timestamp_unit": "ns"}}
        validate_contract(self.schemas, ROOT, contract)
        endpoint = contract["endpoints"][0]
        reserved = {**contract, "endpoints": [{**endpoint, "descriptor_version": RESERVED_RING_VERSION,
                                             "descriptor": {**endpoint["descriptor"], "abi": RESERVED_RING_ABI}}]}
        validate_contract(self.schemas, ROOT, reserved)
        with self.assertRaises(ConfigError):
            validate_contract(self.schemas, ROOT, {**contract, "audio": [{}]})

    async def test_shm_references_verify_the_owner_and_retire_across_a_chain(self):
        """Read a physical ring through two aliases, then reject retired or forged references."""
        output = {"id": "out", "direction": "output", "contract_type": "mpeg_ts"}
        modules = Mock()
        modules.schemas = self.schemas
        modules.get.return_value = {"manifest": {"ports": [output]}, "ports": {"out": output}}

        with TemporaryDirectory() as root, ExitStack() as cleanup:
            supervisor = Supervisor(ROOT, modules, None, root)

            def add_worker(suffix, upstream=None):
                """Register a fixture instance with at most one configured input."""
                config = {**node_config(), "id": NODE_ID[:-1] + suffix}
                if upstream is not None:
                    config["connections"] = {"in": {"source_node_id": upstream.node_id, "source_port_id": "out"}}
                context = WorkerContext(config, INSTANCE_ID[:-1] + suffix, [], MemoryWriter(), self.schemas)
                context.media_root = Path(root)
                context.ports = [output]
                (context.media_root / context.instance_id).mkdir()
                supervisor.entries[context.node_id] = WorkerEntry(
                    config=config, instance_id=context.instance_id, writer=MemoryWriter())
                cleanup.callback(context.close_media)
                return context

            async def publish(context, contract):
                """Return the runtime acknowledgement without spawning a worker."""
                entry = supervisor.entries[context.node_id]
                await supervisor._media_event(entry, {"kind": "contract", "request_id": NODE_ID, "payload": contract})
                return json.loads(entry.writer.frames[-1][4:])["payload"]["accepted"]

            owner = add_worker("1")
            first = add_worker("2", owner)
            second = add_worker("3", first)
            unconnected = add_worker("4")
            generation = owner.create_shm_generation("out", mpeg_ts={"endpoint_id": "ts", "packet_size": 188},
                                                     buffers={"ts": (2, 188)})
            source = generation._contract
            self.assertTrue(await publish(owner, source))
            first_alias = first.create_shm_reference_generation("out", {"relay": ("in", source, "ts")})._contract
            forged = copy.deepcopy(first_alias)
            forged["endpoints"][0]["reference"]["owner"]["instance_id"] = second.instance_id
            with self.assertRaisesRegex(ConfigError, "differs from the active source"):
                await publish(first, forged)
            with self.assertRaisesRegex(ConfigError, "requires a connected input"):
                await publish(unconnected, {**first_alias, "source_node_id": unconnected.node_id,
                                            "instance_id": unconnected.instance_id})
            self.assertTrue(await publish(first, first_alias))
            second_alias = second.create_shm_reference_generation("out", {"relay2": ("in", first_alias, "relay")})._contract
            self.assertTrue(await publish(second, second_alias))

            self.assertTrue(generation.write("ts", MediaFrame(b"\x47" + bytes(187), 1, 1)))
            reader = second.open_shm(second_alias)
            try:
                self.assertEqual(reader.read("relay2").data, b"\x47" + bytes(187))
            finally:
                reader.close()

            supervisor._revoke_media(supervisor.entries[owner.node_id])
            self.assertFalse(supervisor.contracts)
            self.assertFalse(supervisor.contract_dependencies)
            self.assertFalse(await publish(first, {**first_alias, "contract_revision": 2}))
            self.assertEqual(supervisor.entries[first.node_id].contract_revisions["out"], 1)

    async def test_mixed_generation_validates_and_lends_video_without_owning_its_ring(self):
        """Verify the video dependency and the locally allocated silent audio independently."""
        audio = node_module("audio-mux", "audio")
        schemas = self.schemas
        output = {"id": "out", "direction": "output", "contract_type": "raw_av"}
        modules = Mock(schemas=schemas)
        modules.get.return_value = {"ports": {"out": output}}
        caps = gst().Caps.from_string("video/x-raw,format=UYVY,width=4,height=4,framerate=50/1")
        video = describe_caps(caps, "picture", video=True)
        with TemporaryDirectory() as root, ExitStack() as cleanup:
            supervisor = Supervisor(ROOT, modules, None, root)
            owner = self.context
            mux_config = {**node_config(), "id": INSTANCE_ID, "type": "audio-mux",
                          "connections": {"video": {"source_node_id": owner.node_id, "source_port_id": "out"}}}
            mux = WorkerContext(mux_config, "20000000-0000-4000-8000-000000000002", [], MemoryWriter(), schemas)
            for context in (owner, mux):
                context.ports = (output,)
                context.media_root = Path(root)
                (context.media_root / context.instance_id).mkdir()
                cleanup.callback(context.close_media)
            source = owner.create_shm_generation("out", video=video, buffers={"picture": (2, 32)})
            supervisor.contracts[(owner.node_id, "out")] = source._contract
            mixed = mux.create_shm_reference_generation("out", {"video": ("video", source._contract, "picture")},
                                                       owned_audio=[audio.audio_description("audio-01")],
                                                       buffers={"audio-01": (2, len(audio.SILENCE))}, audio_order=("audio-01",))
            entry = WorkerEntry(config=mux_config, instance_id=mux.instance_id, writer=MemoryWriter())
            await supervisor._media_event(entry, {"kind": "contract", "request_id": NODE_ID, "payload": mixed._contract})
            self.assertEqual(supervisor.contract_dependencies[(mux.node_id, "out")], {(owner.node_id, "out")})
            self.assertEqual(set(mixed.rings), {"audio-01"})
            source.write("picture", MediaFrame(bytes(32), 10, 20_000_000))
            mixed.write("audio-01", MediaFrame(audio.SILENCE, 10, 10_000_000))
            reader = mux.open_shm(mixed._contract)
            cleanup.callback(reader.close)
            self.assertEqual(reader.read_timing("video").data, b"")
            self.assertEqual(reader.read("audio-01").data, audio.SILENCE)
            supervisor._withdraw_media((owner.node_id, "out"))
            self.assertFalse(supervisor.contracts)

    async def test_live_media_withdrawal_has_a_correlated_request(self):
        """Withdraw a published generation while the worker is still running."""
        generation = SimpleNamespace(
            _contract={
                "source_node_id": NODE_ID,
                "source_port_id": "out",
                "instance_id": INSTANCE_ID,
                "transport_generation": "30000000-0000-4000-8000-000000000001",
            },
            _close=Mock(),
        )
        self.context.ports = [{"id": "out", "direction": "output", "required": True}]
        self.context.live_generations["out"] = generation
        self.context.contract_revisions["out"] = 1
        await self.context.set_state("starting")
        await self.context.set_state("running")

        async def acknowledge():
            """Acknowledge the request read from the actual outgoing frame."""
            message = json.loads(self.writer.frames[-1][4:])
            self.schemas.validate("ipc-message", message)
            self.assertEqual(message["kind"], "contract_withdrawn")
            self.assertEqual(message["payload"]["contract_revision"], 2)
            self.context.acknowledge_media(message["request_id"])

        self.writer.drain = acknowledge
        await self.context.withdraw_contract("out", "generation_closed")
        self.assertEqual(self.context.contract_revisions["out"], 2)
        self.assertEqual(self.context.status_snapshot()["state"], "running")
        self.assertNotIn("out", self.context.live_generations)
        generation._close.assert_called_once_with()

    async def test_error_requires_a_structured_reason(self):
        """Reject an error status that lacks its required nonsecret error object."""
        await self.context.set_state("starting")
        with self.assertRaises(ConfigError):
            await self.context.set_state("error")

    def test_sdi_input_splits_pcm_without_changing_mono_timing_or_order(self):
        """Retain PCM words and timing, with discontinuity scoped to a blocked channel."""
        worker = load_worker(ROOT, "sdi-input")(self.context)
        channels = ("audio-01", "audio-02")
        worker.audio_endpoints = channels
        worker.generation = Mock()
        worker.generation.write.side_effect = [True, False, True, True]
        worker.metrics = {"audio_buffers": 0, "shm_drops": 0}
        worker.discontinuous = set()
        worker.markers = Mock()

        payload = struct.pack("<4f", 0.25, -0.5, 0.75, -1.0)
        for pts in (100, 200):
            worker.write_audio(MediaFrame(b"", pts, 100, pts - 10), payload, False)

        first, second, next_first, next_second = [item.args for item in worker.generation.write.call_args_list]
        self.assertEqual([item[0] for item in (first, second, next_first, next_second)], [*channels, *channels])
        self.assertEqual(first[1].data, struct.pack("<2f", 0.25, 0.75))
        self.assertEqual(second[1].data, struct.pack("<2f", -0.5, -1.0))
        self.assertEqual((first[1].pts, first[1].dts, first[1].duration), (100, 90, 100))
        self.assertEqual((next_second[1].pts, next_second[1].dts, next_second[1].duration), (200, 190, 100))
        self.assertFalse(next_first[1].flags & DISCONT)
        self.assertTrue(next_second[1].flags & DISCONT)
        self.assertEqual(worker.metrics, {"audio_buffers": 1, "shm_drops": 1})
        self.assertEqual(worker.markers.observe.call_args_list, [call("audio", first[1]), call("audio", next_first[1])])

    async def test_ndi_short_caps_change_keeps_the_published_generation(self):
        """Require consistent new caps before withdrawing the active NDI contract."""
        worker = load_worker(ROOT, "ndi-input")(self.context)
        old_caps, new_caps = Mock(), Mock()
        old_caps.is_equal.side_effect = lambda caps: caps is old_caps
        new_caps.is_equal.side_effect = lambda caps: caps is new_caps
        worker.caps, worker.pending_caps = {"video": old_caps}, {}
        worker.generation, worker.discontinuous = object(), set()
        worker.metrics = {"format_drops": 0}
        worker.reset = AsyncMock()
        self.assertFalse(await worker.accept_caps("video", new_caps, 1.0))
        self.assertTrue(await worker.accept_caps("video", old_caps, 1.05))
        self.assertFalse(await worker.accept_caps("video", new_caps, 1.1))
        worker.reset.assert_not_awaited()
        self.assertTrue(await worker.accept_caps("video", new_caps, 1.4))
        worker.reset.assert_awaited_once_with("video_format_changed")

    async def test_ndi_switches_clock_only_after_a_sustained_timestamp_stall(self):
        """Mark a rewind on every mono channel and reopen both branches for a sustained stall."""
        worker = load_worker(ROOT, "ndi-input")(self.context)
        caps = Mock()
        caps.is_equal.return_value = True
        worker.caps, worker.pending_caps = {"audio": caps}, {}
        worker.generation, worker.audio_active = Mock(), True
        worker.generation.write.return_value = True
        worker.audio_endpoints = ("audio-01", "audio-02")
        worker.markers = None
        worker.Gst = SimpleNamespace(BufferFlags=SimpleNamespace(GAP=1), MapFlags=SimpleNamespace(READ=1))
        worker.last_sample, worker.last_timing = {"audio": 0.9}, {"audio": (100, 10)}
        worker.metrics = {"timestamp_drops": 0, "audio_buffers": 0}
        worker.rewind_since, worker.discontinuous = {}, set()
        worker.timestamp_mode, worker.reconnect_reason = "auto", None
        worker.reset = AsyncMock()
        sample = Mock()
        sample.get_buffer.return_value.has_flags.return_value = False
        sample.get_buffer.return_value.map.return_value = nullcontext(SimpleNamespace(data=struct.pack("<2f", 0.25, -0.5)))
        sample.get_caps.return_value = caps
        with patch(f"{type(worker).__module__}.from_gst_buffer",
                   side_effect=[MediaFrame(b"", 95, 10), MediaFrame(b"", 110, 10)]):
            await worker.ingest("audio", sample, 1.0)
            worker.generation.write.assert_not_called()
            await worker.ingest("audio", sample, 1.1)
        worker.reset.assert_not_awaited()
        self.assertEqual(worker.metrics["timestamp_drops"], 1)
        self.assertNotIn("audio", worker.discontinuous)
        self.assertEqual(worker.generation.write.call_args_list, [
            call("audio-01", MediaFrame(struct.pack("<f", 0.25), 110, 10, flags=DISCONT)),
            call("audio-02", MediaFrame(struct.pack("<f", -0.5), 110, 10, flags=DISCONT)),
        ])
        self.assertEqual(worker.metrics["audio_buffers"], 1)
        self.assertEqual(worker.timestamp_mode, "auto")
        with patch(f"{type(worker).__module__}.from_gst_buffer", return_value=MediaFrame(b"pcm", 110, 10)):
            await worker.ingest("audio", sample, 2.0)
            self.assertIsNone(worker.reconnect_reason)
            await worker.ingest("audio", sample, 2.6)
        self.assertEqual(worker.timestamp_mode, "receive-time")
        self.assertEqual(worker.reconnect_reason, "audio_receive_time")
        worker.reset.assert_not_awaited()

    async def test_stop_cancels_pending_start_without_a_process(self):
        """A long dependency preflight must not delay a manual stop until it times out."""
        supervisor = Supervisor(ROOT, None, MemoryStore())
        entered = asyncio.Event()

        async def pending_preflight(entry):
            """Wait until the stop operation cancels this startup attempt."""
            entered.set()
            await asyncio.Event().wait()

        supervisor._preflight = pending_preflight
        supervisor._spawn = AsyncMock()
        startup = asyncio.create_task(supervisor.dispatch("start", {"node_id": NODE_ID, "expected_revision": 1}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            result = await asyncio.wait_for(supervisor.dispatch("stop", {"node_id": NODE_ID}), 1)
            self.assertEqual(result["state"], "stopped")
            self.assertFalse(result["process_alive"])
            supervisor._spawn.assert_not_awaited()
            with self.assertRaises(asyncio.CancelledError):
                await startup
        finally:
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)

    async def test_decklink_saved_assignments_do_not_block_manifest_profile_or_port_lease(self):
        """Only live leases prevent a second node from starting on the same connector."""
        binding = {"provider": "decklink", "setting": "connector", "direction": "input",
                   "profile": {"setting": "duplex", "default": "two-sub-devices-half"}}
        modules = SimpleNamespace(modules={"fixture-input": {"manifest": {"resource_bindings": [binding]}}})
        supervisor = Supervisor(ROOT, modules, MemoryStore())
        supervisor._apply_decklink_profile = AsyncMock()
        supervisor._probe = AsyncMock(return_value={"ports": [
            {"persistent_id": "17", "identity_status": "persistent", "has_input": True},
        ]})
        config = {**node_config(), "settings": {"connector": "17", "duplex": "one-sub-device-half"}}
        other = {**config, "id": INSTANCE_ID, "name": "Other"}
        supervisor._index_decklink_settings(config)
        supervisor._index_decklink_settings(other)
        self.assertEqual(supervisor.decklink_port_usage(NODE_ID, ["17", "18"]), {"17": "assigned", "18": "free"})
        owner = supervisor.entries[NODE_ID] = WorkerEntry(config=config)
        await supervisor._reserve_decklink(owner, [binding])
        supervisor._apply_decklink_profile.assert_awaited_once_with(owner, "17", "one-sub-device-half")
        self.assertEqual(supervisor.decklink_port_usage(INSTANCE_ID, ["17"]), {"17": "active"})
        with self.assertRaises(ConfigError) as failure:
            await supervisor._reserve_decklink(WorkerEntry(config=other), [binding])
        self.assertEqual(failure.exception.code, "resource_busy")
        self.assertIn("Fixture", str(failure.exception))
        supervisor._release(owner)
        self.assertEqual(supervisor.decklink_port_usage(INSTANCE_ID, ["17"]), {"17": "assigned"})

    async def test_stop_cancels_recovery_and_releases_own_lease(self):
        """A queued retry cannot resurrect a manually stopped worker."""
        supervisor = Supervisor(ROOT, None, MemoryStore())
        await self.context.set_state("starting")
        await self.context.set_state("error", {"code": "pipeline_error", "message": "Fixture failure", "retryable": True})
        entry = WorkerEntry(config=node_config(), instance_id=INSTANCE_ID, status=self.context.status_snapshot(), leases=[{"provider": "decklink", "resource_id": "fixture", "direction": "input"}])
        entry.restart_task = asyncio.create_task(asyncio.sleep(60))
        supervisor.entries[NODE_ID] = entry
        supervisor.resource_owners["decklink:fixture"] = NODE_ID
        await supervisor.dispatch("stop", {"node_id": NODE_ID})
        self.assertTrue(entry.restart_task.cancelled())
        self.assertFalse(entry.desired_running)
        self.assertEqual(entry.status["state"], "stopped")
        self.assertEqual(supervisor.resource_owners, {})

    async def test_frame_size_is_bounded(self):
        """Refuse an oversize message before sending it to another process."""
        with self.assertRaises(ConfigError):
            encode_frame({"data": "x" * MAX_FRAME})

    async def test_clean_stop_socket_eof_can_precede_process_exit(self):
        """A stopped worker must get a chance to exit normally after closing IPC."""
        supervisor = Supervisor(ROOT, None, MemoryStore())
        socket_closed = asyncio.Event()
        process = SimpleNamespace(returncode=None)
        status = self.context.status_snapshot()
        status["state"] = "stopping"
        entry = WorkerEntry(config=node_config(), instance_id=INSTANCE_ID, status=status, process=process,
                            writer=Mock(), desired_running=False, media_changed=asyncio.Event())

        async def clean_eof(entry, reader):
            """Deliver terminal status and close the stream before the process exit."""
            entry.status["state"] = "stopped"
            socket_closed.set()
            raise asyncio.IncompleteReadError(b"", 4)

        async def exit_after_eof():
            """Model Python teardown finishing after the IPC close was observed."""
            await socket_closed.wait()
            await asyncio.sleep(0.025)
            if process.returncode is None:
                process.returncode = 0
            return process.returncode

        async def terminate_early(child):
            """Simulate the spurious SIGTERM from the old supervisor."""
            child.returncode = -15

        async def idle_watchdog(entry):
            """Leave the shutdown ordering independent of heartbeat deadlines."""
            await asyncio.Event().wait()

        process.wait = exit_after_eof
        supervisor._events = clean_eof
        supervisor._watchdog = idle_watchdog
        supervisor._signal = Mock()
        supervisor._terminate = AsyncMock(side_effect=terminate_early)
        await asyncio.wait_for(supervisor._watch(entry, None), 1)
        supervisor._terminate.assert_not_awaited()
        self.assertEqual(entry.status["state"], "stopped")
        self.assertEqual(entry.last_exit_code, 0)
