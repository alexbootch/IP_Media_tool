"""Draw a small BGRA meter patch for each tile before CUDA composition."""

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import link_chain, make, set_enum

from .video import canvas_upload, link_tile


OVERLAY_FPS = 10
BACKGROUND = bytes((28, 20, 13, 255))
TRACK = bytes((71, 59, 46, 255))
SELECTED = bytes((168, 201, 38, 255))
SEGMENTS = ((0, 18, bytes((120, 199, 38, 255))), (18, 22, bytes((64, 191, 242, 255))),
            (22, 24, bytes((82, 82, 245, 255))))


def meter_bounds(bounds):
    """Return the small even rectangle at the upper right of a tile."""
    x, y, width, height = bounds
    meter_width = 2 * (max(34, min(120, width // 4)) // 2) + 16
    meter_height = max(20, min(32, height // 10 // 2 * 2))
    return x + width - meter_width, y, meter_width, meter_height


class TileOverlay:
    """Cache and upload the video meter patch whenever its levels or selection change."""

    def __init__(self, Gst, pipeline, compositor, bounds):
        """Create one bounded GPU input for the meter patch above the tile."""
        x, y, self.width, self.height = meter_bounds(bounds)
        self.key = self.pixels = None
        caps = Gst.Caps.from_string(
            f"video/x-raw,format=BGRA,width={self.width},height={self.height},"
            f"framerate={OVERLAY_FPS}/1,pixel-aspect-ratio=1/1,colorimetry=sRGB"
        )
        self.app = make(Gst, "appsrc", caps=caps, is_live=True, format=Gst.Format.TIME,
                        block=False, max_buffers=1, max_bytes=0, max_time=0)
        set_enum(self.app, "leaky-type", "downstream")
        upload = canvas_upload(Gst, compositor)
        link_chain(pipeline, self.app, upload)
        link_tile(Gst, compositor, upload.get_static_pad("src"), (x, y, self.width, self.height), layer=2)

    def draw(self, levels, selected):
        """Paint each channel as a quantized three-color bar on an opaque patch."""
        edge = SELECTED * 3 if selected else BACKGROUND * 3
        padding = BACKGROUND * 5
        track_width = self.width - 16
        empty_row = edge + BACKGROUND * (self.width - 3)
        pixels = bytearray(empty_row * self.height)
        bar_height = max(3, self.height // 6)
        stride = self.width * 4
        for top, level in zip((self.height // 2 - bar_height - 2, self.height // 2 + 2), levels):
            track = bytearray(TRACK * track_width)
            for start, stop, color in SEGMENTS:
                if level > start:
                    left = track_width * start // 24
                    right = track_width * min(level, stop) // 24
                    track[left * 4:right * 4] = color * (right - left)
            row = edge + padding + bytes(track) + BACKGROUND * 8
            pixels[top * stride:(top + bar_height) * stride] = row * bar_height
        return bytes(pixels)

    def push(self, Gst, pts, duration, levels, selected):
        """Submit the meter patch on the mosaic's video timeline."""
        key = levels, selected
        if key != self.key:
            self.pixels = self.draw(*key)
            self.key = key
        buffer = Gst.Buffer.new_wrapped(self.pixels)
        buffer.pts, buffer.duration = pts, duration
        if self.app.emit("push-buffer", buffer) != Gst.FlowReturn.OK:
            raise WorkerDiagnostic("pipeline_error", "The CUDA compositor rejected a tile meter patch.")
