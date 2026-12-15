"""Calculate MPEG-TS capacity from the sender's enabled elementary streams."""

from fractions import Fraction
from math import ceil

from converter.node_sdk import WorkerDiagnostic

from .mpegts_video import JPEGXS_DEFAULT_BPP, output_dimensions

DEFAULT_MUX_RESERVE_PERCENT = 10
MIN_MUX_RESERVE_KBPS = 250
# SMPTE 302M stereo at 48 kHz, 24 bits plus four AES3 bits per sample, rounded up.
PCM_PAIR_KBPS = 2700


def mux_bitrate(settings, video=None):
    """Return the target and minimum planned MPEG-TS rates in kbit/s."""
    mode = settings.get("mux_rate_mode", "variable")
    if mode == "variable":
        return 0, 0
    if settings.get("video_codec") == "jpegxs":
        if video is None and settings["video_mode"] == "source":
            # The selected fixed rate can only be validated once the SHM raster is known.
            return 0, 0
        width, height, n, d = output_dimensions(video, settings["video_mode"])
        bpp = Fraction(str(settings.get("jpegxs", {}).get("bits_per_pixel", JPEGXS_DEFAULT_BPP)))
        video_kbps = ceil(width * height * n * bpp / (d * 1000))
    else:
        if settings.get("rate_control", "bitrate") == "cqp":
            raise WorkerDiagnostic("invalid_config", "Для постійного бітрейту MPEG-TS виберіть відеорежим з обмеженням бітрейту.")
        video_kbps = settings.get("bitrate_kbps", 6000)
        if settings.get("hardware_codec") and settings.get("rate_control") == "vbr":
            video_kbps = settings.get("max_bitrate_kbps", video_kbps)
    audio = sum(PCM_PAIR_KBPS if pair["codec"] == "pcm" else pair.get("bitrate_kbps", 192)
                for pair in settings["audio_pairs"] if pair["enabled"])
    payload = video_kbps + audio
    percent = settings.get("mux_reserve_percent", DEFAULT_MUX_RESERVE_PERCENT)
    reserve = max(MIN_MUX_RESERVE_KBPS, (payload * percent + 99) // 100)
    minimum = ((payload + reserve + 99) // 100) * 100
    target = settings.get("mux_bitrate_kbps", 0) if mode == "manual" else minimum
    if target < minimum:
        raise WorkerDiagnostic("invalid_config", f"Бітрейт MPEG-TS має бути щонайменше {minimum} кбіт/с з урахуванням запасу.")
    return target, minimum
