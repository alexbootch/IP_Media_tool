"""Windows hardware probe support without loading drivers in the web process."""

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path


PROBE_PYTHON_FLAGS = ("-S", "-B", "-u")


@contextmanager
def gst_dll_directories():
    """Keep the configured GStreamer DLL directories registered during a Windows probe."""
    with ExitStack() as stack:
        if os.name == "nt":
            for value in os.environ.get("PYGI_DLL_DIRS", "").split(os.pathsep):
                if value and Path(value).is_dir():
                    stack.enter_context(os.add_dll_directory(value))
        yield


def nvidia_smi_path():
    """Find NVIDIA's Windows tool in the system or conventional driver directory."""
    for variable, relative in (
        ("SystemRoot", "System32/nvidia-smi.exe"),
        ("ProgramFiles", "NVIDIA Corporation/NVSMI/nvidia-smi.exe"),
    ):
        if (root := os.environ.get(variable)) and (path := Path(root) / relative).is_file():
            return str(path)
    return "nvidia-smi.exe"
