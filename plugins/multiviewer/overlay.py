"""Draw only small label and meter images, then composite them over the CUDA canvas."""

from converter.node_sdk import WorkerDiagnostic
from converter.node_sdk.gst_pipeline import link_chain, make, set_enum

from .video import link_tile


OVERLAY_FPS = 10


def renderer_bindings():
    """Load the text renderer and name the failing dependency in the worker log."""
    component = "PyCairo (python3-cairo)"
    try:
        import cairo

        component = "PyGObject Cairo bridge (python3-gi-cairo)"
        import gi

        gi.require_foreign("cairo")
        component = "Pango and PangoCairo typelibs (gir1.2-pango-1.0)"
        gi.require_version("Pango", "1.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Pango, PangoCairo
    except (ImportError, ValueError) as error:
        raise WorkerDiagnostic("dependency_unavailable", f"Cannot load {component} for multiviewer tile labels.") from error
    return cairo, Pango, PangoCairo


class TileOverlay:
    """Cache a tile's overlay pixels until its name, audio selection or levels change."""

    def __init__(self, Gst, pipeline, compositor, bounds):
        """Prepare the text surface and a bounded CUDA upload branch above the tile."""
        cairo, Pango, self.PangoCairo = renderer_bindings()
        x, y, width, height = bounds
        self.width = width
        self.height = max(20, min(32, height // 10 // 2 * 2))
        self.meter_width = max(34, min(120, width // 4))
        self.surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, self.height)
        self.context = cairo.Context(self.surface)
        self.layout = self.PangoCairo.create_layout(self.context)
        font = Pango.FontDescription.from_string("Sans Medium")
        font.set_absolute_size((self.height - 7) * Pango.SCALE)
        self.layout.set_font_description(font)
        self.layout.set_single_paragraph_mode(True)
        self.layout.set_ellipsize(Pango.EllipsizeMode.END)
        self.layout.set_width((width - self.meter_width - 24) * Pango.SCALE)
        self.key = self.pixels = None
        caps = Gst.Caps.from_string(
            f"video/x-raw,format=BGRA,width={width},height={self.height},"
            f"framerate={OVERLAY_FPS}/1,pixel-aspect-ratio=1/1,colorimetry=sRGB"
        )
        self.app = make(Gst, "appsrc", caps=caps, is_live=True, format=Gst.Format.TIME,
                        block=False, max_buffers=1, max_bytes=0, max_time=0)
        set_enum(self.app, "leaky-type", "downstream")
        upload = make(Gst, "cudaupload")
        link_chain(pipeline, self.app, upload)
        link_tile(Gst, compositor, upload.get_static_pad("src"), (x, y, width, self.height), layer=2)

    def draw(self, name, levels, selected):
        """Paint the source name and two peak bars using an opaque BGRA strip."""
        ctx = self.context
        ctx.set_source_rgb(0.05, 0.08, 0.11)
        ctx.paint()
        if selected:
            ctx.set_source_rgb(0.15, 0.79, 0.66)
            ctx.rectangle(0, 0, 3, self.height)
            ctx.fill()
        self.layout.set_text(" ".join(name.split()), -1)
        _, text_height = self.layout.get_pixel_size()
        ctx.move_to(8, max(0, (self.height - text_height) // 2))
        ctx.set_source_rgb(0.87, 0.93, 0.98)
        self.PangoCairo.show_layout(ctx, self.layout)
        left = self.width - self.meter_width - 8
        height = max(3, self.height // 6)
        for top, level in zip((self.height // 2 - height - 2, self.height // 2 + 2), levels):
            ctx.set_source_rgb(0.18, 0.23, 0.28)
            ctx.rectangle(left, top, self.meter_width, height)
            ctx.fill()
            for start, end, color in ((0, 18, (0.15, 0.78, 0.47)), (18, 22, (0.95, 0.75, 0.25)),
                                      (22, 24, (0.96, 0.32, 0.32))):
                if level > start:
                    ctx.set_source_rgb(*color)
                    ctx.rectangle(left + self.meter_width * start / 24, top,
                                  self.meter_width * (min(level, end) - start) / 24, height)
                    ctx.fill()
        self.surface.flush()
        return bytes(self.surface.get_data())

    def push(self, Gst, pts, duration, name, levels, selected):
        """Submit a fresh timestamp while reusing the pixels between meter changes."""
        key = (name, levels, selected)
        if key != self.key:
            self.pixels = self.draw(*key)
            self.key = key
        buffer = Gst.Buffer.new_wrapped(self.pixels)
        buffer.pts, buffer.duration = pts, duration
        if self.app.emit("push-buffer", buffer) != Gst.FlowReturn.OK:
            raise WorkerDiagnostic("pipeline_error", "The CUDA compositor rejected a tile overlay.")
