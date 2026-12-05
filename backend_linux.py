"""Linux: who uses a microphone or a camera, and how long the mouse and the keyboard have been idle.

Microphones, when PipeWire carries the sound (pipewire-pulse): the PipeWire clients with an active link
from a microphone's node (media.class Audio/Source, or Audio/Source/Virtual as EasyEffects' microphone), as
for cameras below. Level meters (pavucontrol's bars, the desktops' sound settings) read the microphone too,
but mark their streams stream.monitor and are skipped, as are PipeWire's own modules (loopbacks, echo
cancelling) and a virtual microphone's own chain (EasyEffects' filters): its readers are named instead.
A program recording straight from a sound card (ALSA), past the sound server: the kernel gives each
capture device's state and owner in /proc/asound/card*/pcm*c/sub*/status. On PulseAudio, or without
pw-dump: the recording streams (source-outputs) read with `pactl -f json` (on Fedora in the package
pulseaudio-utils), without those from a monitor source (recording what the speakers play) and the paused
(corked) ones; on PulseAudio level meters are told apart only by the volume control's name.
Cameras: the processes holding a /dev/video* device open (from /proc/<pid>/fd), named after
/sys/class/video4linux/<device>/name, looked for only when inotify reports a device opened or closed (and
every 30 seconds); devices that capture nothing (codecs, metadata nodes) are skipped, as udev's
ID_V4L_CAPABILITIES tells. Only your own processes can be seen. A program that reads a camera
through PipeWire (Flatpak apps, through the camera portal) leaves only PipeWire holding the device: it is
the PipeWire client linked to the camera's node (media.class Video/Source).
Screen sharing on Wayland, whatever the desktop: the compositor (KWin, Mutter, the wlroots portal)
publishes every screen or window capture as a PipeWire video stream (media.class Stream/Output/Video),
which exists only while something captures; the programs capturing are the PipeWire clients linked to
it (`pw-dump`, on Fedora in the package pipewire-utils).
Captures that do not pass through PipeWire (wlr-screencopy and the like: grim, wf-recorder, wayvnc) are known
only to the compositor: niri (26.04 or later) reports them with the program's PID on its event stream
($NIRI_SOCKET), Hyprland reports each capture session's start and stop on its event socket (.socket2.sock),
without the program. Other compositors (sway, labwc, river) report nothing to anyone (river only to its window
manager), so there the only sign is the program: this user's processes whose program or libraries carry
wlr-screencopy's code (grim, wf-recorder, wayvnc, wl-mirror), but the compositors and the portal; a program
that serves TCP (wayvnc) counts only while a connection is open.
Screen reads in an X11 session: X11 has no broker, any program may read the screen. The X server's
RECORD extension copies to us the requests that read pixels (GetImage, MIT-SHM's ShmGetImage, and
CopyArea from the root window), and X-Resource names the process that sent them (python-xlib).
Reads through other paths (Composite and OpenGL, as OBS's window capture) are not seen.
Idle time (no mouse or keyboard input): on GNOME, Mutter's org.gnome.Mutter.IdleMonitor.GetIdletime over
D-Bus (gdbus); on the other Wayland desktops (KDE Plasma, sway, labwc, river, niri, Hyprland), whose D-Bus
GetSessionIdleTime is missing or answers NotSupported, the Wayland protocol ext-idle-notify-v1, version 2
(get_input_idle_notification: only input counts, not the idle inhibitors video calls and browsers hold),
spoken straight on the compositor's socket; in an X11 session, the MIT-SCREEN-SAVER extension.
"""

import atexit
import ctypes
import json
import mmap
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

# Never closed: they serve every program's sound, and a camera shared through the PipeWire
# portal (Flatpak apps) shows up as theirs. /proc/<pid>/comm keeps 15 characters.
SHARED = ("pipewire", "wireplumber", "xdg-desktop-por")


_x11 = {}  # X11 session: the control connection, the screen's area, each client's last screen read and PID, error
X11_WINDOW = 2.0  # seconds a program stays listed after its last screen read


IDLE_PROBE = 10  # seconds without input before ext-idle-notify reports the seat idle; the idle time counts on from there
_idle = {"read": None, "since": None, "value": None, "at": -1e9}  # since: monotonic time the seat went idle (Wayland)
IDLE_NOTE = "starting"  # why idle_seconds() is None, for the settings


def idle_seconds(fresh=False):
    """Seconds without mouse or keyboard input, or None where this desktop cannot tell (IDLE_NOTE says why);
    fresh: read it now instead of counting on from a read up to 5 s old."""
    global IDLE_NOTE
    read, now = _idle["read"], time.monotonic()
    if read is None:
        return None
    if fresh or now - _idle["at"] >= 5:  # gdbus or an X request at most every 5 s: the thresholds are minutes
        try:
            _idle["value"], _idle["at"] = read(), now
        except Exception as e:  # gdbus gone, the X server gone: the question stops, the light goes on
            IDLE_NOTE, _idle["read"] = f"{type(e).__name__}: {e}", None
            return None
    return _idle["value"] + now - _idle["at"]


def _mutter_idle():
    out = subprocess.run(["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor", "--object-path",
                          "/org/gnome/Mutter/IdleMonitor/Core", "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"],
                         capture_output=True, text=True, timeout=5, check=True).stdout
    return int(out.split()[1].rstrip(",)")) / 1000  # "(uint64 12345,)", milliseconds


# screen lockers of the desktops without logind's LockedHint (sway, labwc, river, niri, Hyprland...), by /proc comm
LOCKERS = {"swaylock", "hyprlock", "gtklock", "waylock", "i3lock", "slock", "xsecurelock", "physlock"}
_away = {"value": set(), "at": -1e9}


def away():
    """What hides the session now: "screensaver" while the desktop's screensaver (GNOME, KDE) or X11's is on, "lock"
    while the session is locked (logind's LockedHint, set by GNOME and KDE, or one of LOCKERS running). Read at most
    every 5 s: it takes gdbus and a look at /proc."""
    if (now := time.monotonic()) - _away["at"] >= 5:
        _away["value"], _away["at"] = _read_away(), now
    return _away["value"]


def _bus_true(*args):
    """Whether a gdbus call answers true: "(true,)", or "(<true>,)" for a property; False if it fails."""
    try:
        out = subprocess.run(["gdbus", "call", *args], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.strip().strip("(),<>") == "true"


def _read_away():
    states = set()
    if _bus_true("--system", "--dest", "org.freedesktop.login1", "--object-path", "/org/freedesktop/login1/session/auto",
                 "--method", "org.freedesktop.DBus.Properties.Get", "org.freedesktop.login1.Session", "LockedHint"):
        states.add("lock")
    service, path = (("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver")
                     if "GNOME" in os.environ.get("XDG_CURRENT_DESKTOP", "").split(":")
                     else ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver"))
    if _bus_true("--session", "--dest", service, "--object-path", path, "--method", service + ".GetActive"):
        states.add("screensaver")
    try:
        if (x11 := _idle.get("x11")) and x11.screen().root.screensaver_query_info().state == 1:  # ScreenSaverOn
            states.add("screensaver")
    except Exception:  # the X server gone: idle_seconds() says so
        pass
    uid = os.getuid()
    for name in os.listdir("/proc"):
        try:
            if (name.isdigit() and os.stat(f"/proc/{name}").st_uid == uid
                    and Path(f"/proc/{name}/comm").read_text().strip() in LOCKERS):
                states.add("lock")
                break
        except OSError:  # gone meanwhile
            pass
    return states


def _wl(obj, opcode, *args):
    """A Wayland message (request or event) whose arguments are 32-bit numbers or strings."""
    body = b""
    for a in args:
        if isinstance(a, str):
            data = a.encode() + b"\0"
            body += struct.pack("=I", len(data)) + data + bytes(-len(data) % 4)
        else:
            body += struct.pack("=I", a)
    return struct.pack("=II", obj, (8 + len(body)) << 16 | opcode) + body


def _wl_string(payload, at):
    """The string at this offset of a message's arguments, and the offset after it."""
    length, = struct.unpack_from("=I", payload, at)
    return payload[at + 4:at + 3 + length].decode(errors="replace"), at + 4 + (length + 3) // 4 * 4


def _wl_events(sock):
    """(object, opcode, arguments) of each message the compositor sends, until it closes the connection."""
    buf = b""
    while True:
        while len(buf) < 8 or len(buf) < struct.unpack_from("=I", buf, 4)[0] >> 16:
            if not (chunk := sock.recv(4096)):
                return
            buf += chunk
        obj, word = struct.unpack_from("=II", buf)
        yield obj, word & 0xFFFF, buf[8:word >> 16]
        buf = buf[word >> 16:]


def _wl_idle_requests(found):
    """Bind the seat and the idle notifier, and ask to be told of IDLE_PROBE seconds without input; None
    without version 2. found: interface -> (global name, version), from wl_registry.global."""
    seat, notifier = found.get("wl_seat"), found.get("ext_idle_notifier_v1")
    if not seat or not notifier or notifier[1] < 2:
        return None
    return (_wl(2, 0, seat[0], "wl_seat", 1, 4) + _wl(2, 0, notifier[0], "ext_idle_notifier_v1", 2, 5)  # bind -> 4, 5
            + _wl(5, 2, 6, IDLE_PROBE * 1000, 4))  # get_input_idle_notification -> 6, for the seat


def _watch_wayland_idle():
    """Object ids: 1 wl_display, 2 wl_registry, 3 the sync callback, 4 wl_seat, 5 the notifier, 6 the notification."""
    global IDLE_NOTE
    try:
        name = os.environ["WAYLAND_DISPLAY"]
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(name if name.startswith("/") else os.path.join(os.environ["XDG_RUNTIME_DIR"], name))
            sock.sendall(_wl(1, 1, 2) + _wl(1, 0, 3))  # get_registry, then sync: done once every global is told
            events, found, requests = _wl_events(sock), {}, None
            for obj, opcode, args in events:
                if obj == 1 and opcode == 0:  # wl_display.error: object, code, message
                    raise OSError(f"Wayland error {struct.unpack_from('=I', args, 4)[0]}: {_wl_string(args, 8)[0]}")
                if obj == 2 and opcode == 0:  # wl_registry.global: name, interface, version
                    interface, at = _wl_string(args, 4)
                    found.setdefault(interface, (struct.unpack_from("=I", args)[0], struct.unpack_from("=I", args, at)[0]))
                elif obj == 3 and requests is None:
                    if (requests := _wl_idle_requests(found)) is None:
                        IDLE_NOTE = "this desktop does not offer the Wayland protocol ext-idle-notify-v1, version 2"
                        return
                    sock.sendall(requests)
                    _idle["read"] = lambda: 0.0 if _idle["since"] is None else time.monotonic() - _idle["since"]
                elif obj == 6:  # idled, resumed
                    _idle["since"] = time.monotonic() - IDLE_PROBE if opcode == 0 else None
                    _idle["at"] = -1e9  # read it again now: a touch must not leave the old idle time for 5 s
            IDLE_NOTE = "the compositor closed the connection"
    except Exception as e:
        IDLE_NOTE = f"{type(e).__name__}: {e}"
    _idle["read"] = None


def _start_idle():
    global IDLE_NOTE
    env = os.environ.get
    if "GNOME" in env("XDG_CURRENT_DESKTOP", "").split(":"):
        _idle["read"] = _mutter_idle
    elif env("WAYLAND_DISPLAY"):
        threading.Thread(target=_watch_wayland_idle, daemon=True).start()
    elif env("DISPLAY"):
        try:
            from Xlib import display
            screen = display.Display()
        except Exception as e:  # no python-xlib, or no X server
            IDLE_NOTE = f"{type(e).__name__}: {e}"
            return
        if not screen.has_extension("MIT-SCREEN-SAVER"):
            IDLE_NOTE = "the X server lacks the MIT-SCREEN-SAVER extension"
            return
        _idle["read"] = lambda: screen.screen().root.screensaver_query_info().idle / 1000
        _idle["x11"] = screen  # away() reads the screensaver's state from it too
    else:
        IDLE_NOTE = "no graphical session"


def start():
    """Start reading the idle time; in an X11 session also watch the requests that read the screen, in a
    thread of their own. That is off without python-xlib, or when the X server lacks RECORD or X-Resource."""
    _start_idle()
    env = os.environ.get
    if not (env("XDG_SESSION_TYPE") == "x11" or (env("DISPLAY") and not env("WAYLAND_DISPLAY"))):
        return
    try:
        from Xlib import display, error
        from Xlib.ext import record, res
    except ImportError:
        return
    # RECORD's data connection blocks while it records; ask serves the recording thread, ctl the polling one
    ctl, rec, ask = display.Display(), display.Display(), display.Display()
    if not (ctl.has_extension("RECORD") and ctl.has_extension("X-Resource")):
        return
    mask, shm = ctl.display.info.resource_id_mask, ctl.query_extension("MIT-SHM")
    shm_major = shm.major_opcode if shm else None
    only = lambda core=(0, 0), ext=(0, 0, 0, 0): {
        "core_requests": core, "core_replies": (0, 0), "ext_requests": ext, "ext_replies": (0, 0, 0, 0),
        "delivered_events": (0, 0), "device_events": (0, 0), "errors": (0, 0),
        "client_started": False, "client_died": False}
    ranges = [only(core=(62, 62)), only(core=(73, 73))]  # CopyArea, GetImage; not 62-73, every drawing request
    if shm_major:
        ranges.append(only(ext=(shm_major, shm_major, 4, 4)))  # ShmGetImage
    ctx = ctl.record_create_context(0, [record.AllClients], ranges)

    def pid_of(client):
        try:
            ids = ask.res_query_client_ids([{"client": client, "mask": res.LocalClientPIDMask}]).ids
        except error.XError:  # the client just left
            return 0
        return next((i.value[0] for i in ids if i.value), 0)

    def seen(reply):
        if reply.category == record.FromClient and x11_capture(
                reply.data, reply.id_base, mask, _x11["area"], shm_major, reply.client_swapped):
            now, last = time.monotonic(), _x11["seen"].get(reply.id_base)
            # asked now, while a one-shot screenshot tool is still connected; again after a pause, as the
            # server gives a client's number to a new client once it leaves
            pid = last[1] if last and now - last[0] <= X11_WINDOW else pid_of(reply.id_base)
            _x11["seen"][reply.id_base] = (now, pid)

    def watch():
        try:
            rec.record_enable_context(ctx, seen)  # returns only if the X server goes away
        except Exception:
            _x11["error"] = traceback.format_exc()

    _x11.update(ctl=ctl, seen={}, area=_area(ctl))
    threading.Thread(target=watch, daemon=True).start()


def _area(ctl):
    g = ctl.screen().root.get_geometry()
    return g.width * g.height


def x11_capture(data, client, mask, area, shm_major, swapped=False):
    """Whether a recorded X request reads at least a quarter of the screen from a drawable its client does not
    own: GetImage or MIT-SHM's ShmGetImage of the root window or of another program's window (screenshots,
    ffmpeg x11grab), or CopyArea from the root window (how browsers share the screen)."""
    order = ("<" if sys.byteorder == "big" else ">") if swapped else "="
    op = data[0]
    # shortcut: a quarter of the whole X screen, so with 5 or more monitors a capture of one is missed
    if (op == 73 or (op == shm_major and data[1] == 4)) and len(data) >= 16:  # drawable, x, y, width, height
        drawable, w, h = struct.unpack_from(order + "I4xHH", data, 4)
        return drawable & ~mask != client and 4 * w * h >= area
    if op == 62 and len(data) >= 28:  # CopyArea: source, destination, gc, 4 coordinates, width, height
        src, w, h = struct.unpack_from(order + "I16xHH", data, 4)
        return src & ~mask == 0 and 4 * w * h >= area  # 0: a window of the server's, the root
    return False


def x11_readers(seen, now):
    """{("screen", "X11", pid)} for the clients that read the screen in the last X11_WINDOW seconds, except us."""
    return {("screen", "X11", pid) for when, pid in seen.copy().values()
            if now - when <= X11_WINDOW and pid != os.getpid()}


def _x11_screens():
    if "error" in _x11:
        raise RuntimeError(f"X11 screen watch stopped:\n{_x11['error']}")
    if "ctl" not in _x11:
        return set()
    _x11["area"] = _area(_x11["ctl"])  # monitors plugged or unplugged
    return x11_readers(_x11["seen"], time.monotonic())


def _pactl(*args):
    return subprocess.run(["pactl", *args], capture_output=True, text=True, check=True, timeout=5).stdout


def _microphones(sources):
    """The sources that are microphones: not the monitor of an output."""
    return [s for s in sources
            if not s["name"].endswith(".monitor")
            and s.get("monitor_of_sink") in (None, "", "n/a")
            and s.get("properties", {}).get("device.class") != "monitor"]


# volume controls, which read the microphones only to draw their level bars: GNOME Shell and plasma-pa skip the same
METERS = ("org.PulseAudio.pavucontrol", "org.gnome.VolumeControl", "org.kde.kmixd", "org.kde.plasma-pa")


def mic_streams(sources, outputs, clients=()):
    """{("microphone", microphone name, pid)} from `pactl -f json list sources`, `list source-outputs` and `list clients`
    (programs that record through PipeWire directly, such as pw-record, give their pid only on their client).
    Level meters are skipped: PipeWire marks them stream.monitor; PulseAudio does not, so they go by METERS."""
    by_index = {s["index"]: s for s in _microphones(sources)}
    client_pid = {c["index"]: c.get("properties", {}).get("application.process.id") for c in clients}
    out = set()
    for o in outputs:
        src, props = by_index.get(o.get("source")), o.get("properties", {})
        pid = int(props.get("application.process.id") or client_pid.get(int(o.get("client") or -1)) or 0)
        if (src and pid and not o.get("corked") and props.get("stream.monitor") != "true"
                and props.get("application.id") not in METERS):
            out.add(("microphone", src.get("description") or src["name"], pid))
    return out


def _camera_name(device):
    try:
        return Path("/sys/class/video4linux", Path(device).name, "name").read_text().strip()
    except OSError:
        return device


def _captures(device):
    """Whether a /dev/video* device captures video: codecs and metadata nodes do not (udev's ID_V4L_CAPABILITIES
    has no :capture:). A device without a udev record counts."""
    try:
        rdev = os.stat(device).st_rdev
        record = Path(f"/run/udev/data/c{os.major(rdev)}:{os.minor(rdev)}").read_text()
    except OSError:
        return True
    caps = [line for line in record.splitlines() if line.startswith("E:ID_V4L_CAPABILITIES=")]
    return not caps or ":capture:" in caps[0]


def cam_streams(skip=()):
    """{("webcam", camera name, pid)} for every process holding a camera's /dev/video* device open, but those whose
    name starts with one of skip."""
    out = set()
    for fd_dir in Path("/proc").glob("[0-9]*/fd"):
        try:
            fds = list(fd_dir.iterdir())
        except OSError:  # another user's process, or one that just ended
            continue
        for fd in fds:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith("/dev/video") and _captures(target):
                if skip:
                    try:
                        if Path(fd_dir.parent, "comm").read_text().strip().startswith(skip):
                            break
                    except OSError:
                        break
                out.add(("webcam", _camera_name(target), int(fd_dir.parent.name)))
    return out


_cams = {"watch": None, "stale": True, "at": 0.0, "skip": None, "found": set(), "unwatched": set()}


def _watch_cameras():
    """Mark the cameras' users stale whenever a /dev/video* is opened or closed, or one appears or goes (inotify),
    so that the processes' open files are scanned after a change instead of at every read. False if it cannot.
    Watching a device needs read access to it, which udev grants a moment after the device appears: until then it
    is in _cams["unwatched"], and every read scans."""
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC)

    def watch(name):  # IN_OPEN, IN_CLOSE_WRITE, IN_CLOSE_NOWRITE
        if libc.inotify_add_watch(fd, f"/dev/{name}".encode(), 0x20 | 0x08 | 0x10) >= 0:
            _cams["unwatched"].discard(name)
        else:
            _cams["unwatched"].add(name)
    # on /dev: IN_CREATE (a camera plugged in), IN_ATTRIB (udev granting access to it), IN_DELETE (unplugged)
    if fd < 0 or libc.inotify_add_watch(fd, b"/dev", 0x100 | 0x004 | 0x200) < 0:
        return False
    for dev in Path("/dev").glob("video*"):
        watch(dev.name)

    def follow():
        try:
            while True:
                data = os.read(fd, 4096)
                while data:
                    _, mask, _, size = struct.unpack_from("iIII", data)
                    name = data[16:16 + size].rstrip(b"\0").decode(errors="replace")
                    data = data[16 + size:]
                    if size and not name.startswith("video"):  # another file of /dev
                        continue
                    _cams["stale"] = True  # a device used, or (with a name) one of /dev's video devices changed
                    if mask & 0x200:
                        _cams["unwatched"].discard(name)
                    elif mask & (0x100 | 0x004):
                        watch(name)
        finally:
            _cams["watch"] = False  # back to a scan at every read
    threading.Thread(target=follow, daemon=True).start()
    return True


def _cameras(skip):
    """cam_streams(skip), scanned again only after inotify saw a camera change, or every SCANS["cameras"] seconds (for
    what inotify cannot tell: a device handed to another process); at every read while inotify cannot watch every
    camera; never while that scan is off."""
    if not SCANS["cameras"]["on"]:
        _cams["stale"] = True
        return set()
    if _cams["watch"] is None:
        _cams["watch"] = _watch_cameras()
    now = time.monotonic()
    if (not _cams["watch"] or _cams["unwatched"] or _cams["stale"] or _cams["skip"] != skip
            or now - _cams["at"] >= SCANS["cameras"]["seconds"]):
        _cams.update(stale=False, at=now, skip=skip)  # before the scan: a change during it makes it stale again
        _cams["found"] = cam_streams(skip)
    return _cams["found"]


def alsa_streams(root=Path("/proc/asound"), comm=lambda pid: Path(f"/proc/{pid}/comm").read_text().strip()):
    """{("microphone", capture device's name, pid)} for the programs recording straight from a sound card, past
    PipeWire or PulseAudio (arecord -D hw:0 while the sound server keeps the card at rest): the kernel gives each
    capture device's state and owner in /proc/asound/card*/pcm*c/sub*/status. The sound servers' own recordings
    are skipped: their programs are seen through them."""
    fields = lambda text: {k.strip(): v.strip() for k, v in (line.split(":", 1) for line in text.splitlines() if ":" in line)}
    out = set()
    for status in root.glob("card*/pcm*c/sub*/status"):
        try:
            state = fields(status.read_text())
            if state.get("state") != "RUNNING":
                continue
            pid = int(state["owner_pid"])
            if comm(pid).startswith(("pipewire", "pulseaudio", "jackd")):
                continue
            name = fields((status.parent.parent / "info").read_text()).get("name") or status.parent.parent.name
        except (OSError, KeyError, ValueError):  # closed meanwhile, or another user's process
            continue
        out.add(("microphone", name, pid))
    return out


def _flatpak_app(pid):
    """The ID of the Flatpak app whose sandbox the process runs in, from the sandbox's /.flatpak-info; None outside."""
    try:
        info = Path(f"/proc/{pid}/root/.flatpak-info").read_text()
    except OSError:
        return None
    return next((line[5:].strip() for line in info.splitlines() if line.startswith("name=")), None)


def _portal_pid(client, comm, pids, app_of):
    """The PID of a program connected to PipeWire through the portal, whose pipewire.sec.pid is the portal's own: the
    PID the program gives itself, unless it runs in a sandbox (Flatpak), whose PIDs are not the system's: then the
    oldest process with its name in the app the portal names (pipewire.access.portal.app_id); 0 if none, as while the
    app ends (a same-named process elsewhere is never taken for it: it would be closed in its place)."""
    binary = str(client.get("application.process.binary", ""))[:15]  # /proc/<pid>/comm keeps 15 characters

    def named(pid):
        try:
            return bool(binary) and comm(pid) == binary
        except OSError:
            return False

    own = int(client.get("application.process.id") or 0)
    if own and named(own):
        return own
    app = client.get("pipewire.access.portal.app_id")
    # shortcut: the lowest PID stands for the oldest process, as a browser's main one
    return min((pid for pid in pids() if app and named(pid) and app_of(pid) == app), default=0)


_portal_found = {}  # (client id, the PID it gives itself) -> the PID found for a client connected through the portal


def pw_streams(objs, comm=lambda pid: Path(f"/proc/{pid}/comm").read_text().strip(),
               pids=lambda: (int(p.name) for p in Path("/proc").glob("[0-9]*")), app_of=_flatpak_app,
               found=_portal_found):
    """From `pw-dump`, whatever the desktop: {("screen", "Screen capture", pid)} for the clients reading a video
    stream that a program publishes (Stream/Output/Video: the screencasts of KWin, Mutter, the wlroots portal),
    {("webcam", camera name, pid)} for the clients reading a camera node (Video/Source), and
    {("microphone", microphone name, pid)} for those reading a microphone (Audio/Source, or a virtual one such as
    EasyEffects'), level meters excluded, and a virtual microphone's own chain too (EasyEffects' filters, the loopback
    of a remapped source: nodes in its node.group or node.link-group), so that its readers are named, not the chain.
    Only active links count: a paused (corked) or negotiating one carries nothing, and a stream nobody reads
    captures nothing. The PID found for a portal client is kept in `found` while the client lasts."""
    props = lambda o: ((o or {}).get("info") or {}).get("props") or {}
    by_id = {o.get("id"): o for o in objs}
    nodes = [o for o in objs if o.get("type", "").endswith(":Node")]
    casts = {o["id"] for o in nodes if props(o).get("media.class") == "Stream/Output/Video"}
    cams = {o["id"]: _camera_name(path[5:]) if (path := str(props(o).get("object.path", ""))).startswith("v4l2:")
            else props(o).get("node.description") or props(o).get("node.name") or "Camera"
            for o in nodes if props(o).get("media.class") == "Video/Source"}
    mics = {o["id"]: props(o).get("node.description") or props(o).get("node.name") or "Microphone"
            for o in nodes if props(o).get("media.class") in ("Audio/Source", "Audio/Source/Virtual")}
    chains = {props(by_id[i]).get(k) for i in mics for k in ("node.group", "node.link-group")} - {None}
    out = set()
    for link in objs:
        info = link.get("info") or {}
        if (not link.get("type", "").endswith(":Link") or info.get("state") != "active"
                or (src := info.get("output-node-id")) not in casts | cams.keys() | mics.keys()):
            continue
        reader = props(by_id.get(info.get("input-node-id")))
        client = props(by_id.get(int(reader.get("client.id") or -1)))
        pid = int(client.get("pipewire.sec.pid") or client.get("application.process.id") or 0)
        portal = client.get("pipewire.access") == "portal"  # the connection was opened by the portal, for the program
        if portal:
            key = (int(reader.get("client.id") or -1), client.get("application.process.id"))
            if own := found.get(key) or _portal_pid(client, comm, pids, app_of):
                found[key] = own  # an app's processes may end a moment before its client: it is still theirs
            pid = own or pid
        if src in cams:
            out.add(("webcam", cams[src], pid))
            continue
        if src in mics:
            if (reader.get("stream.monitor") in (True, "true")  # a level meter
                    or chains & {reader.get("node.group"), reader.get("node.link-group")}):  # a virtual microphone's chain
                continue
            if client.get("client.api") == "pipewire-pulse":  # connected by pipewire-pulse: the program names itself
                pid = int(client.get("application.process.id") or 0)
            try:  # loopbacks of PipeWire's own modules (echo cancelling, remapped sources) are not programs
                if pid and comm(pid).startswith(SHARED):
                    continue
            except OSError:
                pass
            out.add(("microphone", mics[src], pid))
            continue
        try:  # previews, not captures: Plasma's taskbar thumbnails, KDE's share dialog
            if pid and not portal and comm(pid).startswith(("plasmashell", "xdg-desktop-por")):
                continue
        except OSError:
            pass
        out.add(("screen", "Screen capture", pid))
    for key in found.keys() - {(o.get("id"), props(o).get("application.process.id")) for o in objs
                               if o.get("type", "").endswith(":Client")}:
        del found[key]
    return out


def graph_update(objs, batch):
    """Apply one batch of `pw-dump --monitor` to objs ({id: object}): it prints every object that changed, whole,
    and {"id": N, "info": null} for each one that went away. Metadata objects (no info at all) come with only the
    entries that changed, so they stay incomplete: nothing here reads them."""
    for o in batch:
        if o.keys() == {"id", "info"} and o["info"] is None:
            objs.pop(o["id"], None)
        else:
            objs[o["id"]] = o


_graph = None  # PipeWire's objects as _watch_graph() keeps them; None until its first batch, or while it is down
_watch = None


def _watch_graph():
    """Follow `pw-dump --monitor`, which prints a batch ("[" and "]" on lines of their own) only when the graph
    changes: the graph is then read without starting a pw-dump at every look, which also kept PipeWire busy."""
    global _graph
    while True:
        try:
            proc = subprocess.Popen(["pw-dump", "--monitor", "--no-colors"], stdout=subprocess.PIPE, text=True)
        except FileNotFoundError:
            return
        atexit.register(proc.kill)  # else it outlives the light until the graph next changes
        objs, lines = {}, []
        try:
            for line in proc.stdout:
                lines.append(line)
                if line.rstrip() == "]":
                    graph_update(objs, json.loads("".join(lines)))
                    lines = []
                    _graph = list(objs.values())
        except ValueError:  # a batch it could not read: start again from a whole graph
            pass
        finally:
            _graph = None  # PipeWire restarted, or the batch above: one-shot pw-dumps until the watch is back
            proc.kill()
            proc.wait()
        time.sleep(1)


def _pw():
    """pw_streams() of the current graph; None without pw-dump (pipewire-utils not installed)."""
    global _watch
    if _watch is None:
        _watch = threading.Thread(target=_watch_graph, daemon=True)
        _watch.start()
    objs = _graph
    if objs is None:
        try:
            objs = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, check=True, timeout=5).stdout)
        except FileNotFoundError:
            return None
    return pw_streams(objs)


def niri_update(casts, event):
    """Apply one line of niri's event stream to casts: stream ID -> cast."""
    if "CastsChanged" in event:  # the whole list, first thing after the request
        casts.clear()
        casts.update((c["stream_id"], c) for c in event["CastsChanged"]["casts"])
    elif "CastStartedOrChanged" in event:
        cast = event["CastStartedOrChanged"]["cast"]
        casts[cast["stream_id"]] = cast
    elif "CastStopped" in event:
        casts.pop(event["CastStopped"]["stream_id"], None)


def hypr_update(shares, line):
    """Apply one line of Hyprland's event socket to shares: (kind, target) -> capture sessions open. Each session
    reports its start and its stop (wf-recorder opens one per frame); a stop of a session opened before we listened
    is ignored."""
    if line.startswith("screencastv2>>"):
        state, kind, target = (line[14:].split(",", 2) + ["", ""])[:3]
        n = shares.pop((kind, target), 0) + (1 if state == "1" else -1)
        if n > 0:
            shares[kind, target] = n


def wm_screens(casts, shares, seen):
    """The screen captures only the compositor knows of: niri's wlr-screencopy casts, with their program; and, while
    Hyprland reports a capture session open, one by an unknown program, unless a PipeWire screencast runs (the
    portal's screencasts are capture sessions too, and that one names its program)."""
    out = {("screen", "Screencopy", cast.get("pid") or 0) for cast in casts.values()
           if cast.get("kind") == "WlrScreencopy" and cast.get("is_active")}
    if shares and not any(kind == "screen" for kind, _, _ in seen):
        out.add(("screen", "Screencopy", 0))
    return out


_wm = {"niri": {}, "hypr": {}}  # what _watch_compositor() last read, replaced whole at each event
_wm_watch = None


def _watch_compositor():
    """Follow niri's event stream or Hyprland's event socket, whichever runs; started where the environment lacks
    their variables (an autostart through systemd), the newest socket in $XDG_RUNTIME_DIR."""
    run = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    newest = lambda pattern: max(run.glob(pattern), key=lambda p: p.stat().st_mtime, default=None)
    his = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    niri = os.environ.get("NIRI_SOCKET") or newest("niri.*.sock")
    hypr = run / "hypr" / his / ".socket2.sock" if his else newest("hypr/*/.socket2.sock")
    if not (niri or hypr):
        return
    while True:
        state = {}
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.connect(str(niri or hypr))
                if niri:
                    s.sendall(b'"EventStream"\n')  # niri answers {"Ok":"Handled"}, then one event per line
                for line in s.makefile(encoding="utf-8", errors="replace"):
                    if niri:
                        niri_update(state, json.loads(line))
                    else:
                        hypr_update(state, line.rstrip("\n"))
                    _wm["niri" if niri else "hypr"] = dict(state)
        except (OSError, ValueError):
            pass
        _wm.update(niri={}, hypr={})  # the compositor went away, or restarts
        time.sleep(1)


def _compositor_screens(seen):
    global _wm_watch
    if _wm_watch is None:
        _wm_watch = threading.Thread(target=_watch_compositor, daemon=True)
        _wm_watch.start()
    return wm_screens(_wm["niri"], _wm["hypr"], seen)


SCREENCOPY = (b"zwlr_screencopy_manager_v1", b"zwlr_export_dmabuf_manager_v1")  # interface names, in the code of
# every program that captures through them; not ext_image_copy_capture_manager_v1, which alacritty and
# xwayland-satellite carry too (Rust's protocol crate brings every staging protocol)
_carriers = {}  # (device, inode) -> whether the file carries one of SCREENCOPY
_programs = {}  # pid -> (its program, from /proc/<pid>/exe; whether it may capture): read again after an exec


def carries(path):
    """Whether the file (a program, a library) carries wlr-screencopy's code; each file is read once."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    key = st.st_dev, st.st_ino
    if key not in _carriers:
        try:
            with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
                _carriers[key] = any(m.find(name) >= 0 for name in SCREENCOPY)
        except (OSError, ValueError):  # ValueError: an empty file
            _carriers[key] = False
    return _carriers[key]


def _sockets(pid):
    """The inodes of the process's sockets, as /proc/net/* gives them."""
    out = set()
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                out.add(target[8:-1])
    except OSError:
        pass
    return out


def _may_capture(pid):
    """Whether the process's program or a library it loaded carries wlr-screencopy's code, and it is neither the
    portal (its captures are PipeWire streams) nor a compositor (it owns a listening Wayland socket; niri carries
    the code without libwayland-server)."""
    try:
        if Path(f"/proc/{pid}/comm").read_text().startswith(SHARED):
            return False
        with open(f"/proc/{pid}/maps") as f:  # address, permissions, offset, device, inode, file
            maps = [line.split(maxsplit=5) for line in f]
    except OSError:
        return False
    files = {m[5].rstrip("\n") for m in maps if len(m) == 6 and m[1][2] == "x" and m[5].startswith("/")}
    if not (carries(f"/proc/{pid}/exe") or any(map(carries, files))):
        return False
    with open("/proc/net/unix") as f:  # listening (flags 00010000) sockets named wayland-N
        servers = {u[6] for u in map(str.split, f) if len(u) == 8 and u[3] == "00010000"
                   and u[7].rsplit("/", 1)[-1].startswith("wayland-")}
    return not _sockets(pid) & servers


def serving(sockets, tcp):
    """Whether a program with these sockets counts: not a TCP server (wayvnc) waiting with no connection open.
    tcp: socket inode -> state, "0A" listening, "01" established."""
    states = {tcp[s] for s in sockets if s in tcp}
    return "0A" not in states or "01" in states


def _tcp_states():
    out = {}
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                out.update((t[9], t[3]) for t in map(str.split, f.readlines()[1:]))
        except OSError:
            pass
    return out


def screencopy_programs():
    """{("screen", "Screencopy", pid)} for this user's programs that may capture through wlr-screencopy (see
    _may_capture). It sees programs, not captures: one that carries the code counts while it runs (swaylock-effects
    with --screenshots, OBS with the wlrobs plugin). Another user's processes refuse /proc/<pid>/exe: skipped."""
    live = set()
    for name in os.listdir("/proc"):
        if name.isdigit():
            live.add(pid := int(name))
            try:
                exe = os.readlink(f"/proc/{name}/exe")
            except OSError:
                continue
            if _programs.get(pid, (None,))[0] != exe:  # a new process, or one that ran another program (exec)
                _programs[pid] = exe, pid != os.getpid() and _may_capture(pid)
    for pid in _programs.keys() - live:
        del _programs[pid]
    found = [pid for pid, (_, may) in _programs.items() if may]
    tcp = _tcp_states() if found else {}
    return {("screen", "Screencopy", pid) for pid in found if serving(_sockets(pid), tcp)}


# GNOME's Mutter and KDE's KWin offer no wlr-screencopy: no scan there
WLR = not {"GNOME", "KDE"} & set(os.environ.get("XDG_CURRENT_DESKTOP", "").split(":"))
_sound_on_pipewire = None  # whether pipewire-pulse is the sound server, not PulseAudio (Ubuntu 22.04 runs both)

# The reads repeated on a timer (PipeWire's graph, X11's requests and the compositors' captures come as they change),
# as the settings list them: whether each is on, and the seconds between two; the light sets both from its settings.
# Those made by sessions() cannot be more frequent than the light's own reads, twice a second.
SCANS = {
    "alsa": {"name": "Microphones: straight from a sound card", "seconds": 0.5, "on": True,
             "about": "The state of every capture device in /proc/asound: programs that record past the sound server "
                      "(arecord -D hw:0)."},
    "pulseaudio": {"name": "Microphones: PulseAudio", "seconds": 0.5, "on": True,
                   "about": "The recording streams, read with pactl: only where PulseAudio, not PipeWire, carries the "
                            "sound, or pw-dump is missing."},
    "cameras": {"name": "Webcams: the programs' open files", "seconds": 30, "on": True,
                "about": "Every program's open files, read when a webcam is opened or closed and also this often, for "
                         "what that notice misses. Off, only webcams read through PipeWire are seen."},
    "screencopy": {"name": "Screen: programs that carry wlr-screencopy", "seconds": 0.5, "on": True,
                   "about": "Every program's executable and libraries, for captures that bypass PipeWire "
                            "(grim, wf-recorder, wayvnc); not on GNOME and KDE Plasma, which offer no wlr-screencopy."},
}
if not WLR:
    del SCANS["screencopy"]
_scanned = {}  # key of SCANS -> (time.monotonic() of its latest read, what it found)


def _every(key, read):
    """read()'s latest result, read again once SCANS[key]'s seconds have passed; empty while that scan is off."""
    if key not in SCANS or not SCANS[key]["on"]:
        _scanned.pop(key, None)
        return set()
    at, found = _scanned.get(key, (-1e9, set()))
    if (now := time.monotonic()) - at >= SCANS[key]["seconds"]:
        _scanned[key] = now, (found := read())
    return found


def sessions():
    global _sound_on_pipewire
    graph = _pw()
    if _sound_on_pipewire is None:
        _sound_on_pipewire = "PipeWire" in json.loads(_pactl("-f", "json", "info")).get("server_name", "")
    out = (graph or set()) | _x11_screens() | _every("screencopy", screencopy_programs)
    out |= _compositor_screens(out)  # before it the programs found, so Hyprland's capture gets a name
    if graph is None or not _sound_on_pipewire:  # PulseAudio, or no pw-dump: the microphones from pactl
        out |= _every("pulseaudio", lambda: mic_streams(json.loads(_pactl("-f", "json", "list", "sources")),
                                                        json.loads(_pactl("-f", "json", "list", "source-outputs")),
                                                        json.loads(_pactl("-f", "json", "list", "clients"))))
    # with pw-dump, the programs behind PipeWire's own hold on a camera are its clients: do not list PipeWire itself
    return out | _cameras(SHARED if graph is not None else ()) | _every("alsa", alsa_streams)


def program(pid):
    if not pid:
        return "unknown program"
    for read in (lambda: os.readlink(f"/proc/{pid}/exe"), lambda: Path(f"/proc/{pid}/comm").read_text().strip()):
        try:
            return read()
        except OSError:
            pass
    return f"PID {pid}"


def unmute_microphones(names):
    """Unmute the microphones an older version muted when it turned everything off."""
    for name in names:
        subprocess.run(["pactl", "set-source-mute", name, "0"], capture_output=True, timeout=5)  # unplugged meanwhile: nothing to do


def play(path):
    """Play a WAV file without waiting: pw-play (pipewire-utils), else paplay (pulseaudio-utils)."""
    for player in ("pw-play", "paplay"):
        try:
            subprocess.Popen([player, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except FileNotFoundError:
            pass


def close_program(pid):
    """Ask the process to end (SIGTERM); return why not, or None once done."""
    try:
        name = Path(f"/proc/{pid}/comm").read_text().strip()
        if name.startswith(SHARED):
            return f"{name} serves the sound and webcams of every program: not closing it"
        os.kill(pid, signal.SIGTERM)
    except OSError as e:
        return str(e)
    return None
