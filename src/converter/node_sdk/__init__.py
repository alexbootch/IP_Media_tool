"""Public node interface; importing the SDK never imports GI or another plugin."""

from converter.platform_layout import add_platform_package

add_platform_package(__path__, __file__)

from converter.config.validation import ConfigError
from converter.node_sdk.media import GenerationRetired
from converter.node_sdk.worker import NodeWorker, WorkerContext, WorkerDiagnostic
from converter.node_sdk.shm import MediaFrame, DISCONT

__all__ = ["ConfigError", "GenerationRetired", "NodeWorker", "WorkerContext", "WorkerDiagnostic", "MediaFrame", "DISCONT"]
