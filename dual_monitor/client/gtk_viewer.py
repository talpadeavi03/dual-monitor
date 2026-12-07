"""
Client GTK3 Video Viewer.
Embeds GStreamer pipeline into a native GTK3 fullscreen window with zero lag,
and renders a native hardware cursor from UDP cursor-metadata packets.
"""

import ctypes
import socket
import struct
import threading
import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('Gst', '1.0')
gi.require_version('GstVideo', '1.0')
from gi.repository import Gtk, Gdk, Gst, GstVideo, GLib

Gst.init(None)


class _X11CursorWarper:
    """Thread-safe X11 hardware pointer warper using a dedicated Display*."""

    def __init__(self):
        self._x11 = None
        self._dpy = None
        self._root = 0
        try:
            display = Gdk.Display.get_default()
            if display and "X11" in type(display).__name__:
                x11 = ctypes.CDLL("libX11.so.6")
                x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
                x11.XOpenDisplay.restype = ctypes.c_void_p
                x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
                x11.XDefaultRootWindow.restype = ctypes.c_ulong
                x11.XWarpPointer.argtypes = [
                    ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                    ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_uint,
                    ctypes.c_int, ctypes.c_int,
                ]
                x11.XFlush.argtypes = [ctypes.c_void_p]
                x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
                dpy = x11.XOpenDisplay(None)
                if dpy:
                    self._x11 = x11
                    self._dpy = dpy
                    self._root = x11.XDefaultRootWindow(dpy)
        except Exception:
            self._x11 = None
            self._dpy = None

    @property
    def available(self):
        return self._dpy is not None

    def warp(self, x, y):
        if self._dpy:
            self._x11.XWarpPointer(self._dpy, 0, self._root, 0, 0, 0, 0, int(x), int(y))
            self._x11.XFlush(self._dpy)

    def close(self):
        if self._dpy:
            try:
                self._x11.XCloseDisplay(self._dpy)
            except Exception:
                pass
            self._dpy = None


class _SoftwareCursorSprite(Gtk.DrawingArea):
    """Fallback crisp vector arrow sprite for Wayland clients."""

    def __init__(self):
        super().__init__()
        self.set_size_request(20, 24)
        self.connect("draw", self._on_draw)

    def _on_draw(self, _widget, cr):
        # White pointer with black outline
        pts = [(1, 1), (1, 18), (5, 14), (9, 21), (11, 20), (7, 13), (13, 13)]
        cr.move_to(*pts[0])
        for px, py in pts[1:]:
            cr.line_to(px, py)
        cr.close_path()
        cr.set_source_rgb(1, 1, 1)
        cr.fill_preserve()
        cr.set_source_rgb(0, 0, 0)
        cr.set_line_width(1.5)
        cr.stroke()
        return False


class GTKClientViewer:
    def __init__(
        self,
        port=1234,
        codec="mjpeg",
        fullscreen=True,
        host_ip="192.168.99.1",
        hw_cursor=True,
        src_width=1366,
        src_height=768,
        video_sink="autovideosink",
    ):
        self.port = port
        self.cursor_port = port + 1
        self.codec = codec
        self.is_fullscreen = fullscreen
        self.host_ip = host_ip
        self.hw_cursor = hw_cursor
        self.src_width = src_width
        self.src_height = src_height
        self.video_sink = video_sink

        self._running = True
        self._origin = (0, 0)
        self._alloc_size = (src_width, src_height)
        self._cursor_visible = None
        self._blank_cursor = None
        self._x11_warper = _X11CursorWarper() if hw_cursor else None
        self._ctrl_sock = None
        self._recv_sock = None

        self.win = Gtk.Window(title="Dual-Monitor Screen")
        self.win.connect("destroy", self.on_destroy)
        self.win.connect("key-press-event", self.on_key_press)
        self.win.connect("configure-event", self._on_configure)
        self.win.modify_bg(Gtk.StateType.NORMAL, Gdk.color_parse("black"))

        self.da = Gtk.DrawingArea()
        self.da.connect("size-allocate", self._on_size_allocate)
        self.da.connect("realize", self.on_realize)

        if self.hw_cursor and not (self._x11_warper and self._x11_warper.available):
            overlay = Gtk.Overlay()
            overlay.add(self.da)
            self._fixed = Gtk.Fixed()
            self._fixed.set_sensitive(False)
            self._sprite = _SoftwareCursorSprite()
            self._fixed.put(self._sprite, 0, 0)
            overlay.add_overlay(self._fixed)
            overlay.set_overlay_pass_through(self._fixed, True)
            self.win.add(overlay)
        else:
            self._fixed = None
            self._sprite = None
            self.win.add(self.da)

        self.pipeline = self._create_pipeline()

    def _create_pipeline(self):
        if self.codec == "mjpeg":
            caps = 'application/x-rtp,encoding-name=JPEG,payload=26'
            depay = 'rtpjpegdepay ! jpegdec'
        else:
            caps = 'application/x-rtp,encoding-name=H264,payload=96'
            depay = 'rtph264depay ! h264parse ! avdec_h264 max-threads=2'

        pipeline_str = (
            f"udpsrc port={self.port} buffer-size=32768 caps=\"{caps}\" ! "
            f"{depay} ! queue max-size-buffers=1 leaky=downstream ! "
            f"videoconvert n-threads=2 ! {self.video_sink} sync=false max-lateness=5000000 qos=true"
        )
        return Gst.parse_launch(pipeline_str)

    def _on_configure(self, _widget, _event):
        gdk_win = self.da.get_window()
        if gdk_win:
            _, ox, oy = gdk_win.get_origin()
            self._origin = (ox, oy)
        return False

    def _on_size_allocate(self, _widget, alloc):
        if alloc.width > 0 and alloc.height > 0:
            self._alloc_size = (alloc.width, alloc.height)
        gdk_win = self.da.get_window()
        if gdk_win:
            _, ox, oy = gdk_win.get_origin()
            self._origin = (ox, oy)

    def on_realize(self, widget):
        gdk_win = widget.get_window()
        if gdk_win and hasattr(gdk_win, "get_xid"):
            xid = gdk_win.get_xid()
            self.pipeline.get_bus().set_sync_handler(self.on_sync_message, xid)
        self.pipeline.set_state(Gst.State.PLAYING)

        display = widget.get_display()
        self._blank_cursor = Gdk.Cursor.new_for_display(display, Gdk.CursorType.BLANK_CURSOR)
        if self._sprite is not None:
            self._sprite.hide()

        if self.hw_cursor:
            self._start_hw_cursor_threads()

    def _set_cursor_visible(self, visible):
        gdk_win = self.da.get_window()
        if not gdk_win:
            return False
        if self._sprite is not None:
            gdk_win.set_cursor(self._blank_cursor)
            if visible:
                self._sprite.show()
            else:
                self._sprite.hide()
        else:
            gdk_win.set_cursor(None if visible else self._blank_cursor)
        return False

    def _move_sprite(self, sx, sy):
        if self._fixed and self._sprite:
            if not self._sprite.get_visible():
                self._sprite.show()
            self._fixed.move(self._sprite, int(sx), int(sy))
        return False

    def _start_hw_cursor_threads(self):
        try:
            self._ctrl_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._recv_sock.bind(("0.0.0.0", self.cursor_port))
            self._recv_sock.settimeout(0.5)
        except Exception as e:
            print(f"[Client] Warning: Hardware cursor listener failed on port {self.cursor_port}: {e}")
            return

        def _heartbeat():
            while self._running:
                try:
                    self._ctrl_sock.sendto(b"HW_CURSOR_ON", (self.host_ip, self.cursor_port))
                except Exception:
                    pass
                for _ in range(20):
                    if not self._running:
                        break
                    threading.Event().wait(0.1)

        def _recv_cursor():
            while self._running:
                try:
                    data, _ = self._recv_sock.recvfrom(64)
                    if len(data) < 12:
                        continue
                    x, y, visible = struct.unpack("!iii", data[:12])
                    if visible != self._cursor_visible:
                        self._cursor_visible = visible
                        GLib.idle_add(self._set_cursor_visible, bool(visible))
                    if visible:
                        aw, ah = self._alloc_size
                        sx = x * aw / self.src_width
                        sy = y * ah / self.src_height
                        if self._x11_warper and self._x11_warper.available:
                            ox, oy = self._origin
                            self._x11_warper.warp(ox + sx, oy + sy)
                        elif self._sprite is not None:
                            GLib.idle_add(self._move_sprite, sx, sy)
                except socket.timeout:
                    continue
                except Exception:
                    break

        threading.Thread(target=_heartbeat, daemon=True).start()
        threading.Thread(target=_recv_cursor, daemon=True).start()

    def on_sync_message(self, bus, msg, xid):
        if GstVideo.is_video_overlay_prepare_window_handle_message(msg):
            msg.src.set_window_handle(xid)
        return Gst.BusSyncReply.PASS

    def on_key_press(self, widget, event):
        keyval = event.keyval
        if keyval == Gdk.KEY_F11:
            if self.is_fullscreen:
                self.win.unfullscreen()
                self.is_fullscreen = False
            else:
                self.win.fullscreen()
                self.is_fullscreen = True
            return True
        elif keyval == Gdk.KEY_Escape:
            if self.is_fullscreen:
                self.win.unfullscreen()
                self.is_fullscreen = False
                return True
        elif keyval in (Gdk.KEY_q, Gdk.KEY_Q):
            self.on_destroy(widget)
            return True
        return False

    def on_destroy(self, widget):
        self._running = False
        if self._ctrl_sock:
            try:
                self._ctrl_sock.sendto(b"HW_CURSOR_OFF", (self.host_ip, self.cursor_port))
                self._ctrl_sock.close()
            except Exception:
                pass
            self._ctrl_sock = None
        if self._recv_sock:
            try:
                self._recv_sock.close()
            except Exception:
                pass
            self._recv_sock = None
        if self._x11_warper:
            self._x11_warper.close()
        if self.pipeline:
            self.pipeline.set_state(Gst.State.NULL)
        Gtk.main_quit()

    def run(self):
        if self.is_fullscreen:
            self.win.fullscreen()
        self.win.show_all()
        if self._sprite is not None:
            self._sprite.hide()
        Gtk.main()
