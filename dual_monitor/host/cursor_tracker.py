"""
Wayland Hardware Cursor Metadata Tracker.
Uses PipeWire (libpipewire-0.3.so.0) SPA_META_Cursor via Mutter ScreenCast
cursor-mode=2 (Metadata) and forwards real-time pointer coordinates over UDP
so the client renders a native hardware cursor with zero video-encode lag.
"""

import ctypes
import socket
import struct
import threading
from gi.repository import Gio, GLib

# PipeWire / SPA constants (verified against libpipewire-0.3.so.0)
_SPA_TYPE_ID = 3
_SPA_TYPE_INT = 4
_SPA_TYPE_OBJECT = 15
_SPA_TYPE_CHOICE = 19

_SPA_CHOICE_RANGE = 1

_SPA_PARAM_ENUM_FORMAT = 3
_SPA_PARAM_BUFFERS = 5
_SPA_PARAM_META = 6

_SPA_TYPE_OBJECT_FORMAT = 0x40003
_SPA_TYPE_OBJECT_PARAM_BUFFERS = 0x40004
_SPA_TYPE_OBJECT_PARAM_META = 0x40005

_SPA_MEDIA_TYPE_VIDEO = 2
_SPA_MEDIA_SUBTYPE_RAW = 1
_SPA_VIDEO_FORMAT_BGRX = 8

_SPA_META_CURSOR = 5

_PW_DIRECTION_INPUT = 0
_PW_STREAM_FLAG_AUTOCONNECT = 1
_PW_STREAM_FLAG_MAP_BUFFERS = 4
_PW_VERSION_STREAM_EVENTS = 2


def _pod(typ, body):
    pad = (-len(body)) & 7
    return struct.pack("<II", len(body), typ) + body + (b"\x00" * pad)


def _pod_prop(key, typ, body):
    return struct.pack("<II", key, 0) + _pod(typ, body)


def _pod_object(obj_type, obj_id, props_bytes):
    return _pod(_SPA_TYPE_OBJECT, struct.pack("<II", obj_type, obj_id) + props_bytes)


class _SpaPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int32), ("y", ctypes.c_int32)]


class _SpaMetaCursor(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("position", _SpaPoint),
        ("hotspot", _SpaPoint),
        ("bitmap_offset", ctypes.c_uint32),
    ]


class _SpaMeta(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]


class _SpaBuffer(ctypes.Structure):
    _fields_ = [
        ("n_metas", ctypes.c_uint32),
        ("n_datas", ctypes.c_uint32),
        ("metas", ctypes.POINTER(_SpaMeta)),
        ("datas", ctypes.c_void_p),
    ]


class _PwBuffer(ctypes.Structure):
    _fields_ = [
        ("buffer", ctypes.POINTER(_SpaBuffer)),
        ("user_data", ctypes.c_void_p),
        ("size", ctypes.c_uint64),
        ("requested", ctypes.c_uint64),
    ]


_CB_VOID = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
_CB_STATE = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_char_p)
_CB_CTRL = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p)
_CB_IO = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32)
_CB_PARAM = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p)
_CB_BUF = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)
_CB_CMD = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)


class _PwStreamEvents(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("destroy", _CB_VOID),
        ("state_changed", _CB_STATE),
        ("control_info", _CB_CTRL),
        ("io_changed", _CB_IO),
        ("param_changed", _CB_PARAM),
        ("add_buffer", _CB_BUF),
        ("remove_buffer", _CB_BUF),
        ("process", _CB_VOID),
        ("drained", _CB_VOID),
        ("command", _CB_CMD),
        ("trigger_done", _CB_VOID),
    ]


def _load_pipewire():
    pw = ctypes.CDLL("libpipewire-0.3.so.0")
    pw.pw_init(0, None)
    pw.pw_thread_loop_new.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
    pw.pw_thread_loop_new.restype = ctypes.c_void_p
    pw.pw_thread_loop_get_loop.argtypes = [ctypes.c_void_p]
    pw.pw_thread_loop_get_loop.restype = ctypes.c_void_p
    pw.pw_thread_loop_start.argtypes = [ctypes.c_void_p]
    pw.pw_thread_loop_start.restype = ctypes.c_int
    pw.pw_thread_loop_stop.argtypes = [ctypes.c_void_p]
    pw.pw_thread_loop_lock.argtypes = [ctypes.c_void_p]
    pw.pw_thread_loop_unlock.argtypes = [ctypes.c_void_p]
    pw.pw_thread_loop_destroy.argtypes = [ctypes.c_void_p]
    pw.pw_properties_new.restype = ctypes.c_void_p
    pw.pw_stream_new_simple.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.POINTER(_PwStreamEvents),
        ctypes.c_void_p,
    ]
    pw.pw_stream_new_simple.restype = ctypes.c_void_p
    pw.pw_stream_connect.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_uint32,
    ]
    pw.pw_stream_connect.restype = ctypes.c_int
    pw.pw_stream_update_params.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_uint32,
    ]
    pw.pw_stream_update_params.restype = ctypes.c_int
    pw.pw_stream_dequeue_buffer.argtypes = [ctypes.c_void_p]
    pw.pw_stream_dequeue_buffer.restype = ctypes.POINTER(_PwBuffer)
    pw.pw_stream_queue_buffer.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PwBuffer)]
    pw.pw_stream_destroy.argtypes = [ctypes.c_void_p]
    return pw


class PipeWireCursorTracker:
    """Streams Mutter ScreenCast cursor metadata over UDP to the client."""

    def __init__(self, monitor_name="Virtual-1", target_ip="192.168.99.2", cursor_port=1235):
        self.monitor_name = monitor_name
        self.target_ip = target_ip
        self.cursor_port = cursor_port
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._pw = _load_pipewire()
        self._tl = None
        self._stream = None
        self._session = None
        self._running = False
        self._last_visible = False
        self._last_pos = None
        self._lock = threading.Lock()
        # Keep ctypes callbacks and pod buffers alive for the lifetime of the stream
        self._keepalive = []

    def start(self):
        with self._lock:
            if self._running:
                return True
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            screencast = Gio.DBusProxy.new_sync(
                bus,
                Gio.DBusProxyFlags.NONE,
                None,
                "org.gnome.Mutter.ScreenCast",
                "/org/gnome/Mutter/ScreenCast",
                "org.gnome.Mutter.ScreenCast",
                None,
            )
            session_path = screencast.call_sync(
                "CreateSession", GLib.Variant("(a{sv})", ({},)), Gio.DBusCallFlags.NONE, -1, None
            ).unpack()[0]
            self._session = Gio.DBusProxy.new_sync(
                bus,
                Gio.DBusProxyFlags.NONE,
                None,
                "org.gnome.Mutter.ScreenCast",
                session_path,
                "org.gnome.Mutter.ScreenCast.Session",
                None,
            )
            stream_path = self._session.call_sync(
                "RecordMonitor",
                GLib.Variant("(sa{sv})", (self.monitor_name, {"cursor-mode": GLib.Variant("u", 2)})),
                Gio.DBusCallFlags.NONE,
                -1,
                None,
            ).unpack()[0]

            loop = GLib.MainLoop()
            node_ids = []

            def on_stream_added(_conn, _sender, _path, _iface, _sig, params):
                node_ids.append(params.unpack()[0])
                loop.quit()

            sub_id = bus.signal_subscribe(
                "org.gnome.Mutter.ScreenCast",
                "org.gnome.Mutter.ScreenCast.Stream",
                "PipeWireStreamAdded",
                stream_path,
                None,
                Gio.DBusSignalFlags.NONE,
                on_stream_added,
            )
            try:
                self._session.call_sync("Start", None, Gio.DBusCallFlags.NONE, -1, None)
                loop.run()
            finally:
                bus.signal_unsubscribe(sub_id)

            if not node_ids:
                self.stop()
                return False

            node_id = node_ids[0]
            self._start_pipewire_stream(node_id)
            self._running = True
            return True

    def _start_pipewire_stream(self, node_id):
        pw = self._pw
        enum_fmt_pod = _pod_object(
            _SPA_TYPE_OBJECT_FORMAT,
            _SPA_PARAM_ENUM_FORMAT,
            _pod_prop(1, _SPA_TYPE_ID, struct.pack("<I", _SPA_MEDIA_TYPE_VIDEO))
            + _pod_prop(2, _SPA_TYPE_ID, struct.pack("<I", _SPA_MEDIA_SUBTYPE_RAW))
            + _pod_prop(0x20001, _SPA_TYPE_ID, struct.pack("<I", _SPA_VIDEO_FORMAT_BGRX)),
        )
        buffers_pod = _pod_object(
            _SPA_TYPE_OBJECT_PARAM_BUFFERS,
            _SPA_PARAM_BUFFERS,
            _pod_prop(1, _SPA_TYPE_CHOICE, struct.pack("<IIIIiii", _SPA_CHOICE_RANGE, 0, 4, _SPA_TYPE_INT, 4, 2, 16))
            + _pod_prop(6, _SPA_TYPE_INT, struct.pack("<i", 3)),
        )
        meta_cursor_pod = _pod_object(
            _SPA_TYPE_OBJECT_PARAM_META,
            _SPA_PARAM_META,
            _pod_prop(1, _SPA_TYPE_ID, struct.pack("<I", _SPA_META_CURSOR))
            + _pod_prop(2, _SPA_TYPE_CHOICE, struct.pack("<IIIIiii", _SPA_CHOICE_RANGE, 0, 4, _SPA_TYPE_INT, 65536, 28, 1048576)),
        )

        fmt_buf = ctypes.create_string_buffer(enum_fmt_pod, len(enum_fmt_pod))
        bufs_buf = ctypes.create_string_buffer(buffers_pod, len(buffers_pod))
        mc_buf = ctypes.create_string_buffer(meta_cursor_pod, len(meta_cursor_pod))

        def on_param(_data, pid, param):
            if pid == 4 and param and self._stream:
                arr = (ctypes.c_void_p * 2)(ctypes.addressof(bufs_buf), ctypes.addressof(mc_buf))
                pw.pw_stream_update_params(self._stream, arr, 2)

        def on_proc(_data):
            if not self._stream:
                return
            b = pw.pw_stream_dequeue_buffer(self._stream)
            if not b:
                return
            try:
                sb = b.contents.buffer.contents
                for i in range(sb.n_metas):
                    m = sb.metas[i]
                    if m.type == _SPA_META_CURSOR and m.data:
                        c = ctypes.cast(m.data, ctypes.POINTER(_SpaMetaCursor)).contents
                        if c.id != 0:
                            pos = (c.position.x, c.position.y)
                            if not self._last_visible or pos != self._last_pos:
                                self._last_visible = True
                                self._last_pos = pos
                                pkt = struct.pack("!iii", pos[0], pos[1], 1)
                                self._sock.sendto(pkt, (self.target_ip, self.cursor_port))
                        elif self._last_visible:
                            self._last_visible = False
                            self._last_pos = None
                            pkt = struct.pack("!iii", 0, 0, 0)
                            self._sock.sendto(pkt, (self.target_ip, self.cursor_port))
                        break
            finally:
                pw.pw_stream_queue_buffer(self._stream, b)

        cb_param = _CB_PARAM(on_param)
        cb_proc = _CB_VOID(on_proc)
        events = _PwStreamEvents(version=_PW_VERSION_STREAM_EVENTS, param_changed=cb_param, process=cb_proc)
        self._keepalive = [fmt_buf, bufs_buf, mc_buf, cb_param, cb_proc, events]

        self._tl = pw.pw_thread_loop_new(b"dual-monitor-cursor", None)
        loop_ptr = pw.pw_thread_loop_get_loop(self._tl)
        props = pw.pw_properties_new(b"media.type", b"Video", b"media.category", b"Capture", b"media.role", b"Screen", None)

        pw.pw_thread_loop_lock(self._tl)
        try:
            self._stream = pw.pw_stream_new_simple(loop_ptr, b"dual-monitor-cursor", props, ctypes.byref(events), None)
            params = (ctypes.c_void_p * 1)(ctypes.addressof(fmt_buf))
            pw.pw_stream_connect(
                self._stream,
                _PW_DIRECTION_INPUT,
                node_id,
                _PW_STREAM_FLAG_AUTOCONNECT | _PW_STREAM_FLAG_MAP_BUFFERS,
                params,
                1,
            )
        finally:
            pw.pw_thread_loop_unlock(self._tl)

        pw.pw_thread_loop_start(self._tl)

    def stop(self):
        with self._lock:
            self._running = False
            if self._tl:
                pw = self._pw
                pw.pw_thread_loop_stop(self._tl)
                if self._stream:
                    pw.pw_stream_destroy(self._stream)
                    self._stream = None
                pw.pw_thread_loop_destroy(self._tl)
                self._tl = None
            if self._session:
                try:
                    self._session.call_sync("Stop", None, Gio.DBusCallFlags.NONE, -1, None)
                except Exception:
                    pass
                self._session = None
            self._keepalive = []
