"""Small GStreamer helpers shared by workers that bridge hardware and SHM."""

import re

from converter.node_sdk.worker import WorkerDiagnostic


def make(Gst, factory, **properties):
    """Create an element and set its properties before any pipeline transition."""
    element = Gst.ElementFactory.make(factory, None)
    if element is None:
        raise WorkerDiagnostic("dependency_unavailable", f"GStreamer element {factory} is unavailable.")
    for name, value in properties.items():
        element.set_property(name.replace("_", "-"), value)
    return element


def set_enum(element, name, nick):
    """Set a GStreamer enum by validated nick, including nicks with punctuation."""
    from gi.repository import Gst

    if element.find_property(name) is None:
        raise WorkerDiagnostic("dependency_unavailable", f"GStreamer element lacks property {name}.")
    Gst.util_set_object_arg(element, name, nick)
    if element.get_property(name).value_nick != nick:
        raise WorkerDiagnostic("unsupported_format", f"GStreamer rejected the value of {name}.")


def enum_values(element, name):
    """Read property enum nicks from either PyGObject representation of GEnumClass."""
    enum_class = getattr(element.find_property(name), "enum_class", None)
    if enum_class is None:
        return set()
    values = getattr(enum_class, "__enum_values__", None)
    if values is not None:
        return {value.value_nick for value in values.values()}

    from gi.repository import GObject

    minimum, maximum = enum_class.minimum, enum_class.maximum
    if not 0 <= maximum - minimum <= 4096:
        raise ValueError(f"GStreamer enum {name} exceeds the supported range.")
    return {value.value_nick for number in range(minimum, maximum + 1)
            if (value := GObject.enum_get_value(enum_class, number)) is not None}


def link_chain(pipeline, *elements):
    """Add and link one branch without letting GStreamer silently skip a link."""
    for element in elements:
        pipeline.add(element)
    for upstream, downstream in zip(elements, elements[1:]):
        if not upstream.link(downstream):
            raise WorkerDiagnostic("unsupported_format", f"Cannot link {upstream.get_factory().get_name()} to {downstream.get_factory().get_name()}.")


def play(Gst, pipeline):
    """Request live playback or fail immediately on a rejected state change."""
    if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
        check_bus(Gst, pipeline)
        raise WorkerDiagnostic("pipeline_error", "GStreamer could not switch the media pipeline to PLAYING.")


def check_bus(Gst, pipeline, *, allow_eos=False, handle_error=None):
    """Handle latency and errors, optionally returning true at EOS for a reconnecting source."""
    mask = Gst.MessageType.ERROR | Gst.MessageType.EOS | Gst.MessageType.LATENCY
    bus = pipeline.get_bus()
    while (message := bus.pop_filtered(mask)) is not None:
        if message.type == Gst.MessageType.LATENCY:
            pipeline.recalculate_latency()
        elif message.type == Gst.MessageType.ERROR:
            if handle_error is not None and handle_error(message.src):
                continue
            error, debug = message.parse_error()
            source = message.src
            factory = source.get_factory() if isinstance(source, Gst.Element) else None
            name = factory.get_name() if factory is not None else "pipeline"
            if name == "appsrc" and re.fullmatch(
                r"(?:sdi-(?:video-source|audio-source-[0-9]{1,2})|webrtc-(?:video|audio)-source"
                r"|nvenc-(?:video-source|audio-source-[0-9]{3}-[12]))", source.get_name(),
            ):
                name = f"{name} ({source.get_name()})"
            detail = message.parse_error_details()
            reason = ""
            if detail is not None:
                found, flow = detail.get_int("flow-return")
                if found:
                    try:
                        reason = f" · {Gst.FlowReturn(flow).value_nick} ({flow})"
                    except ValueError:
                        reason = f" · flow-return {flow}"
            if name == "decklinkvideosink" and debug:
                # Report the hardware operation without exposing arbitrary GStreamer debug text.
                operation = debug.rstrip().rsplit("\n", 1)[-1].strip()
                if re.fullmatch(
                    r"Failed to (?:create video frame|schedule frame|start scheduled playback|stop scheduled playback): "
                    r"0x[0-9a-fA-F]{1,16}|Need a clock to go to PLAYING",
                    operation,
                ):
                    reason += f" · {operation}"
            if name == "svtjpegxsdec" and debug:
                operation = debug.rstrip().rsplit("\n", 1)[-1].strip()
                if re.fullmatch(
                    r"(?:Couldn't probe input frame headers|Decoder failed to initialise), error code: 0x[0-9a-fA-F]{8}"
                    r"|Input frame size smaller than expected size, [0-9]+ < [0-9]+",
                    operation,
                ):
                    reason += f" · {operation}"
            raise WorkerDiagnostic("pipeline_error", f"GStreamer {name}: {error.domain}/{error.code}{reason}.")
        elif allow_eos:
            return True
        else:
            raise WorkerDiagnostic("pipeline_error", "GStreamer ended the live media stream.")
    return False


def decklink_id(context, direction):
    """Resolve the numeric GStreamer identity from this worker's DeckLink lease."""
    for lease in context.leases:
        if lease["provider"] == "decklink" and lease["direction"] == direction:
            return int(lease["resource_id"], 10)
    raise WorkerDiagnostic("hardware_unavailable", "No DeckLink lease was assigned to this worker.")
