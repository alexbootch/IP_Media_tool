"""Route ordered SHM channel slots to one MPEG-TS audio PID per enabled pair."""

from collections import defaultdict

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import link_chain, make, set_enum


PCM_BYTES = {"S16LE": 2, "S32LE": 4, "F32LE": 4}


def add_audio(worker, tracks, mux):
    """Build the enabled branches and return fan-out destinations by SHM endpoint."""
    Gst = worker.Gst
    channels = [(track["endpoint_id"], channel) for track in tracks for channel in range(track["channels"])]
    descriptions = {track["endpoint_id"]: track for track in tracks}
    sources = defaultdict(list)
    active = silence = 0
    for index, pair in enumerate(worker.settings["audio_pairs"]):
        if not pair["enabled"]:
            continue
        first = (pair["source_pair"] - 1) * 2
        left, right = (channels[first:first + 2] + [None, None])[:2]
        mode = pair["mode"]
        if mode == "left_both":
            right = left
        elif mode == "right_both":
            left = right
        silence += int(left is None) + int(right is None)
        routes = defaultdict(lambda: [None, None])
        for slot, channel in enumerate((left, right)):
            if channel is not None:
                endpoint, source_slot = channel
                routes[endpoint][slot] = source_slot
        encoder, *encoded = audio_encoder(Gst, pair)
        sink_caps = encoder.get_static_pad("sink").query_caps(None)
        preferred = [descriptions[endpoint]["format"] for endpoint in routes]
        # A split PCM pair uses one common depth to mix its disjoint slots.
        if len(routes) > 1 and len(set(preferred)) > 1 and pair["codec"] == "pcm":
            preferred.insert(0, "S32LE")
        rates = {descriptions[endpoint]["sample_rate"] for endpoint in routes}
        source_rate = rates.pop() if len(rates) == 1 else 48000
        fmt, target_rate = next(((candidate, rate) for rate in dict.fromkeys((source_rate, 48000))
                                for candidate in dict.fromkeys((*preferred, "S32LE", "S16LE", "F32LE"))
                                if sink_caps.can_intersect(pcm_caps(Gst, candidate, rate))), (None, None))
        if fmt is None:
            raise WorkerDiagnostic("unsupported_format", "The MPEG-TS audio codec cannot accept the selected stereo pair.")
        target = pcm_caps(Gst, fmt, target_rate)
        tail = [make(Gst, "capsfilter", caps=target), encoder, *encoded, queue(Gst)]
        if len(routes) > 1:
            mixer = make(Gst, "audiomixer", ignore_inactive_pads=True)
            set_enum(mixer, "start-time-selection", "first")
            worker.link_mux_branch(mux, 257 + index, [mixer, *tail])
        elif not routes:
            source = make(Gst, "audiotestsrc", is_live=True)
            set_enum(source, "wave", "silence")
            worker.link_mux_branch(mux, 257 + index, [source, *tail])
        for branch_index, (endpoint, slots) in enumerate(routes.items(), 1):
            track = descriptions[endpoint]
            original, rate = track["format"], track["sample_rate"]
            if original not in PCM_BYTES:
                raise WorkerDiagnostic("unsupported_format", "MPEG-TS audio encoding needs interleaved S16LE, S32LE or F32LE PCM.")
            app = worker.make_source(pcm_caps(Gst, original, rate), 12,
                                     name=f"nvenc-audio-source-{257 + index}-{branch_index}")
            branch = [app]
            if original != fmt:
                convert = make(Gst, "audioconvert")
                set_enum(convert, "dithering", "none")
                branch.append(convert)
            if rate != target_rate:
                branch.append(make(Gst, "audioresample"))
            if len(routes) > 1:
                last = make(Gst, "capsfilter", caps=target)
                link_chain(worker.pipeline, *branch, last)
                pad = mixer.request_pad_simple("sink_%u")
                if pad is None or last.get_static_pad("src").link(pad) != Gst.PadLinkReturn.OK:
                    raise WorkerDiagnostic("unsupported_format", "Cannot align the selected audio pair by timestamp.")
            else:
                worker.link_mux_branch(mux, 257 + index, [*branch, *tail])
            sources[endpoint].append((app, PCM_BYTES[original], track["channels"], tuple(slots)))
        active += 1
    worker.metrics.update(mpegts_audio_pairs=active, mpegts_silent_channels=silence)
    return sources


def audio_encoder(Gst, pair):
    """Select MPEG audio or PCM framing for one stereo PID."""
    codec = pair["codec"]
    bitrate = pair.get("bitrate_kbps", 192)
    if codec == "pcm":
        encoder = make(Gst, "avenc_s302m")
        set_enum(encoder, "strict", "experimental")
        return [encoder]
    if codec == "mp2":
        if Gst.ElementFactory.find("twolamemp2enc") is not None:
            encoder = make(Gst, "twolamemp2enc", bitrate=bitrate)
            set_enum(encoder, "mode", "dual" if pair["mode"] == "dual_mono" else "stereo")
        elif pair["mode"] == "stereo":
            encoder = make(Gst, "avenc_mp2", bitrate=bitrate * 1000)
        else:
            raise WorkerDiagnostic("dependency_unavailable", "MP2 Dual Mono requires GStreamer twolamemp2enc.")
        return [encoder, make(Gst, "mpegaudioparse"), make(Gst, "capsfilter", caps=Gst.Caps.from_string(
            "audio/mpeg,mpegversion=1,layer=2,parsed=true"))]
    mpeg2 = codec == "aac-mpeg2"
    encoder = make(Gst, "avenc_aac", bitrate=bitrate * 1000, aac_pns=not mpeg2)
    chain = [encoder, make(Gst, "aacparse"), make(Gst, "capsfilter", caps=Gst.Caps.from_string(
        "audio/mpeg,mpegversion=4,base-profile=lc,stream-format=adts,framed=true"))]
    if mpeg2:
        # Retain the LC profile bits already written by aacparse when selecting the MPEG-2 ID.
        from .mpegts_adts import Mpeg2Adts

        if Gst.ElementFactory.find("ipmediasrtmpeg2adts") is None:
            if not Gst.Element.register(None, "ipmediasrtmpeg2adts", Gst.Rank.NONE, Mpeg2Adts):
                raise WorkerDiagnostic("dependency_unavailable", "Cannot register the MPEG-2 AAC framer.")
        chain.append(make(Gst, "ipmediasrtmpeg2adts"))
    return chain


def pcm_caps(Gst, fmt, rate):
    """Describe a two-slot audio stream in explicit left/right order."""
    return Gst.Caps.from_string(
        f"audio/x-raw,format={fmt},rate={rate},channels=2,layout=interleaved,channel-mask=(bitmask)0x3")


def queue(Gst):
    """Bound encoded branch buffering before the MPEG-TS aggregator."""
    return make(Gst, "queue", max_size_buffers=0, max_size_bytes=4_194_304, max_size_time=500_000_000)


def select_pcm(data, sample_bytes, channel_count, slots):
    """Copy selected sample bytes exactly and zero-fill missing slots."""
    if channel_count == 2 and slots == (0, 1):
        return data
    stride = sample_bytes * channel_count
    pair_stride = sample_bytes * 2
    output = bytearray(len(data) // stride * pair_stride)
    for target, source in enumerate(slots):
        if source is not None:
            for offset in range(sample_bytes):
                output[target * sample_bytes + offset::pair_stride] = data[source * sample_bytes + offset::stride]
    return bytes(output)
