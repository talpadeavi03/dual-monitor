"""
Client Receiver CLI runner.
Supports GTK3 fullscreen window (with native hardware cursor forwarding)
or pure bare-metal Kernel Mode Setting (KMS / DRM).
"""

import sys
import signal
import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gst, GLib
from .gtk_viewer import GTKClientViewer

Gst.init(None)


class ClientReceiver:
    def __init__(
        self,
        port=1234,
        codec="mjpeg",
        fullscreen=True,
        kms=False,
        host_ip="192.168.99.1",
        hw_cursor=True,
        src_width=1366,
        src_height=768,
        video_sink="autovideosink",
    ):
        self.port = port
        self.codec = codec
        self.fullscreen = fullscreen
        self.kms = kms
        self.host_ip = host_ip
        self.hw_cursor = hw_cursor
        self.src_width = src_width
        self.src_height = src_height
        self.video_sink = video_sink

    def run_kms(self):
        print(f"[Client] Dual-Monitor Bare-Metal KMS Client starting on port {self.port}...")
        print("[Client] Writing directly to Linux DRM/KMS scanout plane (/dev/dri/card0)...")
        print("[Client] Press Ctrl+C to quit.")

        if self.codec == "mjpeg":
            caps = 'application/x-rtp,encoding-name=JPEG,payload=26'
            depay = 'rtpjpegdepay ! jpegdec'
        else:
            caps = 'application/x-rtp,encoding-name=H264,payload=96'
            depay = 'rtph264depay ! h264parse ! avdec_h264 max-threads=2'

        pipeline_str = (
            f"udpsrc port={self.port} buffer-size=32768 caps=\"{caps}\" ! "
            f"{depay} ! queue max-size-buffers=1 leaky=downstream ! "
            "kmssink sync=false max-lateness=5000000 qos=true"
        )
        pipe = Gst.parse_launch(pipeline_str)
        pipe.set_state(Gst.State.PLAYING)

        loop = GLib.MainLoop()

        def sig_handler(_sig, _frame):
            print("\n[Client] Stopping KMS receiver...")
            pipe.set_state(Gst.State.NULL)
            loop.quit()
            sys.exit(0)

        signal.signal(signal.SIGINT, sig_handler)
        signal.signal(signal.SIGTERM, sig_handler)

        try:
            loop.run()
        except KeyboardInterrupt:
            sig_handler(None, None)

    def start(self):
        if self.kms:
            self.run_kms()
        else:
            print(f"[Client] Dual-Monitor Client starting on port {self.port} (Codec: {self.codec.upper()}, hw-cursor={self.hw_cursor})...")
            print("[Client] Press 'F11' to toggle Fullscreen, 'Esc' to exit Fullscreen, 'q' to Quit.")
            viewer = GTKClientViewer(
                port=self.port,
                codec=self.codec,
                fullscreen=self.fullscreen,
                host_ip=self.host_ip,
                hw_cursor=self.hw_cursor,
                src_width=self.src_width,
                src_height=self.src_height,
                video_sink=self.video_sink,
            )
            viewer.run()
