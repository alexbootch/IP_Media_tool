"""Mark MPEG-2 AAC-LC access units for MPEG-TS after GStreamer's ADTS framing."""

import gi

gi.require_version("GstBase", "1.0")
from gi.repository import Gst, GstBase


ADTS_CAPS = "audio/mpeg,mpegversion={version},stream-format=adts,framed=true,base-profile=lc"


class Mpeg2Adts(GstBase.BaseTransform):
    """Set the MPEG ID in caps and in each CRC-free ADTS header."""

    __gtype_name__ = "IpMediaSrtMpeg2Adts"
    __gstmetadata__ = ("MPEG-2 AAC-LC ADTS", "Filter/Audio", "Select MPEG-2 signaling for AAC-LC", "IP Media Tool")
    __gsttemplates__ = tuple(
        Gst.PadTemplate.new(name, direction, Gst.PadPresence.ALWAYS,
                            Gst.Caps.from_string(ADTS_CAPS.format(version=version)))
        for name, direction, version in (("sink", Gst.PadDirection.SINK, 4), ("src", Gst.PadDirection.SRC, 2))
    )

    def __init__(self):
        """Preserve the original buffer timestamps and metadata on the edited buffer."""
        super().__init__()
        self.set_in_place(True)

    def do_transform_caps(self, direction, caps, filter_caps):
        """Map the MPEG version while retaining rate and channel constraints."""
        sink, src = self.__gsttemplates__
        origin, target = (sink, src) if direction == Gst.PadDirection.SINK else (src, sink)
        mapped = caps.intersect(origin.get_caps())
        mapped.set_value("mpegversion", target.get_caps().get_structure(0).get_int("mpegversion")[1])
        return mapped if filter_caps is None else filter_caps.intersect(mapped)

    def do_transform_ip(self, buffer):
        """Change the ID only on an intact Layer 0, CRC-free AAC-LC header."""
        header = buffer.extract_dup(0, min(7, buffer.get_size()))
        if len(header) != 7 or header[0] != 0xff or (header[1] & 0xf7) != 0xf1 or header[2] >> 6 != 1:
            return Gst.FlowReturn.ERROR
        if buffer.fill(1, bytes([header[1] | 0x08])) != 1:
            return Gst.FlowReturn.ERROR
        return Gst.FlowReturn.OK
