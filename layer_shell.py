"""Linux, Wayland: the frame around every output and the message at its top, drawn as layer-shell surfaces
(zwlr_layer_shell_v1, overlay layer) by a client of its own on the raw Wayland socket, in a thread of its own.

Windows would be tiled by sway, river, niri and Hyprland (niri's X server, xwayland-satellite, makes ordinary
windows of them too). Layer surfaces stay above every window, anchored to the edges of each output's work area
(exclusive zone 0: panels stay visible and windows are not pushed), with an empty input region, so clicks go
through. Every desktop but GNOME offers the protocol (sway, labwc, river, niri, Hyprland, KDE). Qt draws the
message into an image; the pulse rewrites the edges' pixels with less or more alpha, which works where Qt cannot
set a window's opacity (native Wayland)."""

import array
import math
import mmap
import os
import select
import socket
import struct
import threading
import time

from backend_linux import _wl, _wl_string

TOP, BOTTOM, LEFT, RIGHT = 1, 2, 4, 8  # zwlr_layer_surface_v1 anchors
OVERLAY = 3  # zwlr_layer_shell_v1 layer: above every window, full-screen ones included


def edges(t):
    """(anchor, width, height, margin top, right, bottom, left) of the four edges, t pixels thick; a width or height of
    0 spans the work area. The left and right edges stop short of the others: corners drawn twice would pulse darker."""
    return [(TOP | LEFT | RIGHT, 0, t, 0, 0, 0, 0), (BOTTOM | LEFT | RIGHT, 0, t, 0, 0, 0, 0),
            (LEFT | TOP | BOTTOM, t, 0, t, 0, t, 0), (RIGHT | TOP | BOTTOM, t, 0, t, 0, t, 0)]


def pixel(rgb, alpha):
    """One ARGB8888 pixel, premultiplied, in wl_shm's byte order (little-endian: blue first)."""
    return bytes([*(round(c * alpha) for c in reversed(rgb)), round(255 * alpha)])


class Client:
    """Raises OSError when there is no Wayland compositor or it offers no layer-shell. show() may be called from any
    thread; every message to the compositor goes from the client's own thread. problem: why it stopped, if it did."""

    def __init__(self):
        name = os.environ["WAYLAND_DISPLAY"]
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(2)
        self.sock.connect(name if name.startswith("/") else os.path.join(os.environ["XDG_RUNTIME_DIR"], name))
        self.ids, self.buf = iter(range(3, 1 << 24)), b""  # 1 wl_display, 2 wl_registry
        self.globals, self.outputs, self.surfaces = {}, {}, []  # globals: name -> (interface, version)
        self.shell, self.state, self.want, self.dirty, self.problem = None, None, None, False, None
        self.scales, self.lock = frozenset({1}), threading.Lock()
        self.send(_wl(1, 1, 2))  # get_registry
        self.roundtrip()
        if not any(i == "zwlr_layer_shell_v1" for i, _ in self.globals.values()):
            self.sock.close()
            raise OSError("the compositor offers no zwlr_layer_shell_v1")
        self.compositor, self.version = self.bind("wl_compositor", 4)
        self.shm, _ = self.bind("wl_shm", 1)
        self.shell, _ = self.bind("zwlr_layer_shell_v1", 1)
        for gname, (interface, _) in list(self.globals.items()):
            if interface == "wl_output":
                self.add_output(gname)
        self.region = next(self.ids)
        self.send(_wl(self.compositor, 1, self.region))  # create_region, left empty: the input region, clicks pass
        self.roundtrip()  # the outputs' scales
        self.sock.settimeout(None)
        self.wake_r, self.wake_w = socket.socketpair()
        threading.Thread(target=self.run, daemon=True).start()

    def show(self, rgb, t, pulse, sides, images):
        """rgb None hides everything; images: {scale: (width, height, premultiplied ARGB32 bytes)} of the message."""
        with self.lock:
            self.want = (rgb, t, pulse, sides, images)
        self.wake_w.send(b"x")

    # the client's thread from here on (and __init__ before it starts)

    def send(self, data, fd=None):
        if fd is None:
            self.sock.sendall(data)
        else:
            self.sock.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))])

    def bind(self, interface, most, gname=None):
        if gname is None:
            gname = next(g for g, (i, _) in self.globals.items() if i == interface)
        oid, version = next(self.ids), min(self.globals[gname][1], most)
        self.send(_wl(2, 0, gname, interface, version, oid))
        return oid, version

    def add_output(self, gname):
        oid, _ = self.bind("wl_output", 2, gname)  # version 2: the scale event
        self.outputs[oid] = [gname, 1]

    def roundtrip(self):
        self.send(_wl(1, 0, cb := next(self.ids)))  # wl_display.sync
        while not any(obj == cb for obj, _, _ in self.read()):
            pass

    def read(self):
        """Receive once and handle each whole message; returns them."""
        if not (data := self.sock.recv(65536)):
            raise OSError("the compositor closed the connection")
        self.buf += data
        out = []
        while len(self.buf) >= 8 and len(self.buf) >= (size := struct.unpack_from("=I", self.buf, 4)[0] >> 16):
            obj, op = struct.unpack_from("=IH", self.buf)
            out.append((obj, op, self.buf[8:size]))
            self.buf = self.buf[size:]
            self.handle(*out[-1])
        return out

    def handle(self, obj, op, args):
        if obj == 1 and op == 0:  # wl_display.error: object, code, message
            raise OSError(f"Wayland error {struct.unpack_from('=I', args, 4)[0]}: {_wl_string(args, 8)[0]}")
        if obj == 2 and op == 0:  # wl_registry.global: name, interface, version
            interface, at = _wl_string(args, 4)
            gname = struct.unpack_from("=I", args)[0]
            self.globals[gname] = (interface, struct.unpack_from("=I", args, at)[0])
            if interface == "wl_output" and self.shell:  # a monitor plugged in
                self.add_output(gname)
                self.dirty = True
        elif obj == 2 and op == 1:  # global_remove: a monitor unplugged (its surfaces get closed)
            gname = struct.unpack_from("=I", args)[0]
            self.outputs = {o: v for o, v in self.outputs.items() if v[0] != gname}
        elif obj in self.outputs and op == 3:  # wl_output.scale
            self.outputs[obj][1] = struct.unpack_from("=i", args)[0]
        for s in self.surfaces:
            if obj == s["ls"] and op == 0:  # configure: serial, width, height
                serial, w, h = struct.unpack_from("=III", args)
                self.send(_wl(s["ls"], 6, serial))  # ack_configure
                self.draw(s, w, h)
            elif obj == s["ls"] and op == 1:  # closed: its output went
                self.destroy(s)
                self.surfaces.remove(s)
                break
            for b in s["bufs"]:
                if obj == b[0] and op == 0:  # wl_buffer.release: ours to write again
                    b[1] = True
        self.scales = frozenset(scale for _, scale in self.outputs.values()) or frozenset({1})

    def run(self):
        try:
            while True:
                pulsing = self.state and self.state[0] and self.state[2] and self.state[3]
                ready = select.select([self.sock, self.wake_r], [], [], 0.04 if pulsing else None)[0]
                if self.wake_r in ready:
                    self.wake_r.recv(64)
                    with self.lock:
                        self.apply(self.want)
                if self.sock in ready:
                    self.read()
                if self.dirty:
                    self.apply(self.state)
                if pulsing:
                    self.paint(0.65 + 0.35 * math.cos(time.monotonic() * math.pi))  # 30% to 100% and back every 2 s
        except Exception as e:  # the surfaces go with the connection
            self.problem = f"layer-shell frame stopped: {type(e).__name__}: {e}"
            self.sock.close()

    def apply(self, state):
        """Remove every surface and create those of this state (the state changes only when the programs do)."""
        for s in self.surfaces:
            self.destroy(s)
        self.surfaces, self.state, self.dirty = [], state, False
        if not state or not state[0]:
            return
        rgb, t, pulse, sides, images = state
        for out, (_, scale) in self.outputs.items():
            for geometry in edges(t) if sides else []:
                self.create(out, geometry)
            if images:  # the message, below the top edge, centred: anchored to the top only
                s = min(images, key=lambda k: abs(k - scale))
                w, h, _ = images[s]
                self.create(out, (TOP, w // s, h // s, (t if sides else 0) + 8, 0, 0, 0), (s, *images[s]))

    def create(self, out, geometry, image=None):
        anchor, w, h, *margins = geometry
        s = {"surface": next(self.ids), "ls": next(self.ids), "bufs": [], "mm": None, "size": None, "image": image}
        self.send(_wl(self.compositor, 0, s["surface"]) + _wl(s["surface"], 5, self.region))  # empty input region
        if image and self.version >= 3:
            self.send(_wl(s["surface"], 8, image[0]))  # set_buffer_scale: the message drawn for this output's scale
        self.send(_wl(self.shell, 0, s["ls"], s["surface"], out, OVERLAY, "on_air")
                  + _wl(s["ls"], 0, w, h) + _wl(s["ls"], 1, anchor) + _wl(s["ls"], 2, 0)  # size, anchor, exclusive zone
                  + _wl(s["ls"], 3, *margins) + _wl(s["ls"], 4, 0)  # margins; no keyboard
                  + _wl(s["surface"], 6))  # commit without a buffer: the compositor answers with configure
        self.surfaces.append(s)

    def draw(self, s, w, h):
        if s["image"]:
            _, w, h, _ = s["image"]
        elif not w or not h:
            return
        if s["size"] != (w, h):
            self.buffers(s, w, h, 1 if s["image"] else 2)  # the edges, two: one to paint while the other is shown
        self.attach(s, 0, s["image"][3] if s["image"] else pixel(self.state[0], 1.0) * (w * h))

    def paint(self, alpha):
        px = pixel(self.state[0], alpha)
        for s in self.surfaces:
            if not s["image"] and s["size"] and (free := [i for i, b in enumerate(s["bufs"]) if b[1]]):
                self.attach(s, free[0], px * (s["size"][0] * s["size"][1]))  # none free: skipped this time

    def attach(self, s, i, pixels):
        size = len(pixels)
        s["mm"][i * size:(i + 1) * size] = pixels
        self.send(_wl(s["surface"], 1, s["bufs"][i][0], 0, 0) + _wl(s["surface"], 2, 0, 0, 0x7FFFFFFF, 0x7FFFFFFF)
                  + _wl(s["surface"], 6))  # attach, damage everything, commit
        s["bufs"][i][1] = False

    def buffers(self, s, w, h, n):
        """n wl_buffers of w x h pixels, ARGB8888, side by side in one shared memory file, mapped in s["mm"]."""
        self.free_buffers(s)
        size = w * h * 4
        fd = os.memfd_create("on_air")
        try:
            os.ftruncate(fd, n * size)
            s["mm"], s["size"] = mmap.mmap(fd, n * size), (w, h)
            pool = next(self.ids)
            self.send(_wl(self.shm, 0, pool, n * size), fd)  # create_pool; the fd travels beside the message
        finally:
            os.close(fd)
        s["bufs"] = [[next(self.ids), True] for _ in range(n)]  # [wl_buffer, free]
        self.send(b"".join(_wl(pool, 0, b, i * size, w, h, w * 4, 0) for i, (b, _) in enumerate(s["bufs"]))
                  + _wl(pool, 1))  # create_buffer each, then the pool goes (the buffers keep the memory)

    def free_buffers(self, s):
        self.send(b"".join(_wl(b, 0) for b, _ in s["bufs"]))
        if s["mm"]:
            s["mm"].close()
        s["bufs"], s["mm"], s["size"] = [], None, None

    def destroy(self, s):
        self.send(_wl(s["ls"], 7) + _wl(s["surface"], 0))
        self.free_buffers(s)
