"""Background, cached GPU capability inventory adapted from StreamMachine.

Only the child process loads CUDA/GStreamer. A probe failure never becomes an
empty successful inventory or blocks the authentication/control event loop.
"""

import copy
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread


LOGGER = logging.getLogger("ip-media-tool.encoder-capabilities")
CACHE_SCHEMA = 2
MAX_OUTPUT_BYTES = 2_000_000


class EncoderCapabilityManager:
    probe_module = "converter.hardware.gpu.probe"
    probe_label = "GPU"
    items_key = "adapters"
    max_items = 64

    def __init__(self, cache_path):
        self.cache_path = Path(cache_path)
        self._lock = Lock()
        self._stop = Event()
        self._thread = None
        self._process = None
        self._state = {
            "query_running": False, "initialized": False, "last_error": None,
            "queried_at": None, "from_cache": False, "stale": False,
            "fingerprint": None, "gstreamer_version": None, "adapters": [],
        }

    def initialize(self):
        # Even discovery/nvidia-smi/cache validation run outside the web startup path.
        self.start_query(force=False)

    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self._state)

    def start_query(self, force=True):
        with self._lock:
            if self._stop.is_set() or self._state["query_running"]:
                return False
            self._state.update(query_running=True, last_error=None)
            self._thread = Thread(target=self._run, args=(force,), name=f"{self.probe_label.lower()}-capability-query", daemon=True)
            self._thread.start()
        return True

    def close(self):
        self._stop.set()
        with self._lock:
            process = self._process
            thread = self._thread
        if process is not None:
            self._kill(process)
        if thread is not None:
            thread.join(timeout=3)

    @staticmethod
    def _kill(process):
        """Terminate a Windows probe or the Linux probe's isolated process group."""
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def _probe(self, inventory=False, windows_scan=False):
        """Run a bounded probe with the application and its platform bindings on the import path."""
        arguments = [sys.executable, "-m", self.probe_module]
        if inventory:
            arguments.append("--inventory")
        if windows_scan:
            arguments.append("--windows-capabilities")
        environment = os.environ.copy()
        # Set explicitly: do not depend on the current working directory/module search side effects.
        source = Path(__file__).resolve().parents[2]
        imports = [source]
        options = {"start_new_session": True}
        if os.name == "nt":
            imports.append(source.parent / "vendor")
            if gstreamer := environment.get("IP_MEDIA_TOOL_GSTREAMER"):
                imports.append(Path(gstreamer) / "python-gi")
            options = {"creationflags": subprocess.CREATE_NO_WINDOW}
            if windows_scan:
                # Use the same startup as the working standalone Windows inventory.
                arguments[1:1] = ["-S", "-B", "-u"]
                environment["PYTHONIOENCODING"] = "utf-8"
                options["stdin"] = subprocess.DEVNULL
        environment["PYTHONPATH"] = os.pathsep.join(map(str, imports))
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            process = subprocess.Popen(arguments, stdout=stdout, stderr=stderr, env=environment, **options)
            with self._lock:
                self._process = process
            try:
                if self._stop.is_set():
                    self._kill(process)
                try:
                    process.wait(timeout=25 if inventory else 60)
                except subprocess.TimeoutExpired:
                    self._kill(process)
                    if os.name == "nt":
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            LOGGER.warning("%s probe has not exited after termination", self.probe_label)
                        if windows_scan:
                            self._retain_windows_inventory(stdout)
                        stderr.seek(0)
                        stages = stderr.read(2000).decode("utf-8", errors="replace").strip().splitlines()
                        operation = "inventory" if inventory else "capability probe"
                        last_stage = (f" Last diagnostic: {stages[-1]}" if stages
                                      else " The child did not reach its first diagnostic.")
                        raise RuntimeError(f"{self.probe_label} {operation} timed out.{last_stage}") from None
                    process.wait()
                    raise RuntimeError(f"{self.probe_label} capability probe timed out; no media pipeline was started.") from None
                stderr.seek(0)
                details = stderr.read(2000).decode("utf-8", errors="replace").strip()
                if os.fstat(stdout.fileno()).st_size > MAX_OUTPUT_BYTES:
                    raise RuntimeError(f"{self.probe_label} probe output exceeds the supported size.")
                stdout.seek(0)
                if windows_scan:
                    self._retain_windows_inventory(stdout)
                if process.returncode:
                    raise RuntimeError(f"{self.probe_label} probe failed: " + (details or f"exit {process.returncode}"))
                payload = json.load(stdout)
                if payload.get("schema_version") != 1 or not isinstance(payload.get(self.items_key), list):
                    raise RuntimeError(f"{self.probe_label} probe returned unsupported data.")
                if len(payload[self.items_key]) > self.max_items or not isinstance(payload.get("fingerprint"), str):
                    raise RuntimeError(f"{self.probe_label} probe returned invalid inventory.")
                if details:
                    LOGGER.debug("%s probe diagnostics: %s", self.probe_label, details)
                return payload
            finally:
                with self._lock:
                    self._process = None

    def _retain_windows_inventory(self, output):
        """Keep the first GPU identity record even if the driver probe fails later."""
        output.seek(0)
        try:
            inventory = json.loads(output.readline(MAX_OUTPUT_BYTES))
        except ValueError:
            return
        if not isinstance(inventory, dict):
            return
        adapters = inventory.get("adapters")
        if (inventory.get("schema_version") != 1 or not isinstance(adapters, list)
                or len(adapters) > self.max_items or not isinstance(inventory.get("fingerprint"), str)):
            return
        with self._lock:
            if self._state["from_cache"] and self._state["fingerprint"] == inventory["fingerprint"]:
                return
            self._state.update(adapters=adapters, fingerprint=inventory["fingerprint"], from_cache=False, stale=True)

    def _load_cache(self):
        try:
            if self.cache_path.stat().st_size > MAX_OUTPUT_BYTES:
                return None
            with self.cache_path.open(encoding="utf-8") as source:
                payload = json.load(source)
            if payload.get("cache_schema") != CACHE_SCHEMA or not isinstance(payload.get("state"), dict):
                return None
            state = payload["state"]
            if not isinstance(state.get("adapters"), list) or state.get("stale"):
                return None
            if any(adapter.get("query_status") in {"failed", "partial", "pending", "unavailable"} for adapter in state["adapters"]):
                return None
            return state
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, AttributeError):
            LOGGER.warning("GPU cache is unavailable or invalid; a new query will run.", exc_info=True)
            return None

    def _save_cache(self):
        """Flush a complete snapshot and replace the cache atomically on the host OS."""
        state = self.snapshot()
        state["query_running"] = False
        state["from_cache"] = False
        self.cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = None
        try:
            descriptor, name = tempfile.mkstemp(prefix=".encoder-capabilities-", dir=self.cache_path.parent)
            with os.fdopen(descriptor, "w", encoding="utf-8") as target:
                json.dump({"cache_schema": CACHE_SCHEMA, "state": state}, target, ensure_ascii=False, indent=2)
                target.flush()
                os.fsync(target.fileno())
            if os.name == "nt":
                from converter.node_sdk.windows_shm import replace_file

                replace_file(name, self.cache_path)
            else:
                os.replace(name, self.cache_path)
                directory_fd = os.open(self.cache_path.parent, os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if name is not None and os.path.exists(name):
                os.unlink(name)

    def _discover(self, force):
        """Run Windows discovery once or use the existing Linux cache-first scan."""
        if os.name == "nt":
            cached = None if force else self._load_cache()
            if cached:
                with self._lock:
                    self._state.update(cached, query_running=True, from_cache=True, last_error=None, stale=True, initialized=True)
            return self._probe(windows_scan=True)
        inventory = self._probe(inventory=True)
        cached = None if force else self._load_cache()
        if cached and cached.get("fingerprint") == inventory["fingerprint"]:
            with self._lock:
                self._state.update(cached, query_running=True, from_cache=True, last_error=None, stale=False, initialized=True)
            return None
        with self._lock:
            previous = {adapter["adapter_id"]: adapter for adapter in self._state["adapters"]}
            retained = False
            for adapter in inventory["adapters"]:
                old = previous.get(adapter["adapter_id"])
                if old and old.get("codecs"):
                    adapter["codecs"] = old["codecs"]
                    retained = True
            self._state.update(adapters=inventory["adapters"], fingerprint=inventory["fingerprint"], from_cache=False, stale=retained)
        return None if self._stop.is_set() else self._probe()

    def _run(self, force):
        """Publish and cache the completed capability scan."""
        try:
            payload = self._discover(force)
            if payload is None or self._stop.is_set():
                return
            with self._lock:
                self._state.update(
                    adapters=payload["adapters"], fingerprint=payload["fingerprint"],
                    gstreamer_version=payload.get("gstreamer_version"),
                    queried_at=datetime.now(timezone.utc).isoformat(), initialized=True,
                    stale=False, from_cache=False,
                )
            try:
                self._save_cache()
            except OSError:
                LOGGER.warning("GPU capability result is available, but its cache could not be saved.", exc_info=True)
                with self._lock:
                    self._state["last_error"] = "Результат отримано, але запис кешу недоступний."
        except Exception as error:
            if not self._stop.is_set():
                LOGGER.exception("GPU capability query failed")
                with self._lock:
                    self._state.update(last_error=str(error)[:2000], stale=bool(self._state["adapters"]), initialized=True)
        finally:
            with self._lock:
                self._state["query_running"] = False
