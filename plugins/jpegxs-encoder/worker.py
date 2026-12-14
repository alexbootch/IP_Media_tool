"""Encode JPEG XS and publish the multiplexed TS."""

from converter.node_sdk.mpegts_encoder import MpegTsEncoderWorker


class Worker(MpegTsEncoderWorker):
    """Select JPEG XS for this independent encoder instance."""

    video_codec = "jpegxs"
