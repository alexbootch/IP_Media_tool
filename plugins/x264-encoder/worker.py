"""Encode H.264 via x264 and publish the multiplexed TS."""

from converter.node_sdk.mpegts_encoder import MpegTsEncoderWorker


class Worker(MpegTsEncoderWorker):
    """Select x264 for this independent encoder instance."""

    video_codec = "h264"
