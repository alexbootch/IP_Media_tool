"""Encode H.265 on the configured NVIDIA GPU and publish the multiplexed TS."""

from converter.node_sdk.mpegts_encoder import MpegTsEncoderWorker


class Worker(MpegTsEncoderWorker):
    """Select the device-bound NVIDIA H.265 encoder for this instance."""

    video_codec = "hevc"
    hardware_codec = "hevc"
