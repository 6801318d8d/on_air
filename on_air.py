# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "pyside6-essentials",
#   "pycaw; sys_platform == 'win32'",
#   "comtypes; sys_platform == 'win32'",
#   "python-xlib; sys_platform == 'linux'",
# ]
# ///
"""Taskbar light for microphone, webcam and screen-sharing use, a CSV log of every session, and an
optional question, after some minutes without mouse or keyboard input, that closes the programs if not
answered. Windows 11 and Linux (KDE Plasma, GNOME).

The light, in the notification area:
  - grey dot: nothing in use;
  - square blinking red/yellow with a screen, a camera or a microphone: something in use, the first of
    these in that order (hover it for all the programs); a pulsing frame around every monitor (red
    microphone, blue webcam, orange screen sharing, magenta several)
    and a message at the top of each, above every window ("In use", then each program after the icons
    of the devices it uses); in the
    settings: frame shown or not, its thickness and pulse, the message shown or not, the colours,
    an alarm (off by default) that sounds every N minutes while something is in use, and how long a
    program must keep copying the screen piece by piece (GDI, X11) to count as sharing it (default 3 s),
    and the reads repeated on a timer (the backends' SCANS): each on or off, and its pause;
  - magenta "!": the devices cannot be read (see the error log), so a broken light never
    looks like "all off".
Menu: Settings, Close programs in use (as the question's "No"), Open log, Quit. A left click opens the settings.

Question (settings: off by default; X minutes without input, 15 offered; Y minutes to answer, default 5;
Z minutes for "Ask again", default 60): when the mouse and the keyboard have not been used for X minutes
while the microphone, the webcam or screen sharing is in use, a window on top of the others lists the
programs and what each uses, and asks whether they are still needed, with a Y-minute countdown. Nothing
is turned off while it waits. "Yes" does nothing; "Ask again in Z minutes" makes the next question wait Z
minutes without input instead of X; "No", or no answer before the countdown ends, closes those programs,
once. Where the desktop cannot tell the idle time (the backend's IDLE_NOTE says why), it never comes. After a
close, only a new absence (input, then X minutes without) brings the next question.
Close without asking (settings: two check boxes, when the screensaver starts and when the screen locks, both
off by default): the programs in use then are closed at once, as by "No" (the backends' away() reads both states).

Files, in %LOCALAPPDATA%\\on_air (Windows) or ~/.local/state/on_air (Linux), moved there from the
folder cam_mic_tray, the project's name until 2026-12-05, at the first start:
on_air_log.csv (one row per session, written when it ends), settings.json, errors.log.
How devices are read: backend_windows.py, backend_linux.py.

Run:  uv run --script on_air.py   (Windows without a console: uvw run --gui-script ...)
Test: uv run --script on_air.py --selftest
"""

import csv
import datetime
import json
import math
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import traceback
import wave
from pathlib import Path


def x_answers(display):
    """Whether an X server listens at this DISPLAY (":N" or ":N.S"; one on another host is taken on trust)."""
    host, _, number = display.rpartition(":")
    if host:
        return True
    for address in ("\0/tmp/.X11-unix/X", "/tmp/.X11-unix/X"):  # the abstract socket, then the file
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            try:
                s.connect(address + number.split(".")[0])
                return True
            except OSError:
                pass
    return False


if sys.platform.startswith("linux") and os.environ.get("DISPLAY") and x_answers(os.environ["DISPLAY"]):
    # XWayland: the question floats there (and, on GNOME, which has no layer-shell, the frame's windows can be placed).
    # Forced: sway and the other tiling desktops set QT_QPA_PLATFORM=wayland for every program. Only when the X server
    # answers: a DISPLAY left over without one (niri without xwayland-satellite) broke the light's X connection
    os.environ["QT_QPA_PLATFORM"] = "xcb"

from PySide6.QtCore import qVersion, QByteArray, QLocale, QLockFile, QPoint, QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QGuiApplication, QIcon, QImage, QPainter, QPalette, QPen, QPixmap, QPolygon
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QApplication, QCheckBox, QColorDialog, QDialog, QFrame, QHBoxLayout, QLabel, QMenu,
                               QPlainTextEdit, QPushButton, QScrollArea, QSpinBox, QDoubleSpinBox, QSystemTrayIcon, QTabWidget, QToolButton, QVBoxLayout, QWidget)

import backend_linux
import layer_shell

if sys.platform == "win32":
    import backend_windows as backend
else:
    backend = backend_linux

DEVICES = {"microphone": "Microphone", "webcam": "Webcam", "screen": "Screen"}
LABELS = {"microphone": "MIC", "webcam": "CAM", "screen": "SCR"}  # keys of COLOURS and of the tray icons
COLOURS = {"MIC": "#ff0000", "CAM": "#00a2ff", "SCR": "#ff8c00", "M+C": "#ff00ff"}  # M+C: several devices
TITLE, VERSION, HOMEPAGE = "On Air", "1.0", "https://github.com/6801318d8d/on_air"
DIR = (Path(os.environ["LOCALAPPDATA"]) if sys.platform == "win32"
       else Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")) / "on_air"
LOG, SETTINGS, ERRORS, ALARM = (DIR / "on_air_log.csv", DIR / "settings.json", DIR / "errors.log",
                                DIR / "alarm.wav")
DEFAULTS = {"ask_after_minutes": None,  # minutes without mouse or keyboard input before the question; None = never
            # off by default: it would close a call listened to for long without touching anything
            "answer_minutes": 5, "snooze_minutes": 60,  # the question's countdown, and its "Ask again in Z minutes"
            "close_when": None,  # "screensaver", "lock" or "both": close the programs at once, without asking; None = never
            "frame": True, "frame_px": 16, "frame_pulse": True, "frame_colours": COLOURS, "note": True,
            "alarm": False, "alarm_minutes": 5,
            "screen_read_seconds": 3,  # screen reads (GDI, X11, screencopy) count as sharing once they last this long
            # the backend's reads on a timer: whether each is on, and the seconds between two
            "scans": {key: {"on": scan["on"], "seconds": scan["seconds"]} for key, scan in backend.SCANS.items()}}
SNAPSHOT = {"sessions": frozenset(), "error": None}  # written by poll(), read by the Qt timer


def poll():
    """Thread: read the devices twice a second (COM and pactl stay off the interface's thread)."""
    started = False
    while True:
        try:
            if not started:
                backend.start()
                started = True
                if warning := getattr(backend, "WARNING", None):  # a watch that cannot run: said once, not "broken"
                    error(warning)
            SNAPSHOT.update(sessions=frozenset(backend.sessions()), error=None)
        except Exception:
            SNAPSHOT["error"] = traceback.format_exc()
        time.sleep(0.5)


def update(open_, current, now, name):
    """Open the sessions that appeared; close those that ended and return them as log rows."""
    for key in current - open_.keys():
        open_[key] = (now, name(key[2]))  # the program's path, read while it still runs
    return [(*open_.pop(key), now, key[0], key[1]) for key in open_.keys() - current]


READS = {"GDI", "GDI window copy", "X11", "Screencopy"}  # screen reads, reported one by one, or screenshots (grim on Hyprland)


def steady(first, current, now, seconds):
    """current without the screen reads (GDI, X11) seen for less than `seconds` in a row: a single read, such as the
    one Thunderbird or Firefox makes when it opens a page, is not screen sharing. first: key -> when first seen."""
    for key in first.keys() - current:
        del first[key]
    for key in current:
        if key[1] in READS:
            first.setdefault(key, now)
    return {key for key in current if key[1] not in READS or now - first[key] >= seconds}


def gdi_state(member, admin, joined, warning):
    """The settings' row on GDI captures (Windows): the light, its text, and whether to offer joining
    Performance Log Users. member, admin: in_group() now; joined: backend JOINED; warning: backend WARNING."""
    yes, no = '<span style="color:#1e8e3e">\u2714</span> ', '<span style="color:#d93025">\u2718</span> '
    if member:
        return yes + "In the group", warning or "Your account is in the Performance Log Users group, so Windows lets " \
            "the light read its event traces and see them.", False
    if joined == 0:
        return yes + "Added", "Your account is now in the Performance Log Users group. Sign out and sign in again: " \
            "the light sees them from then on.", False
    why = ("You refused Windows' administrator prompt. " if joined == 1223
           else f"Joining failed (error {joined}). " if joined else "")
    now = ("The light runs as administrator, so it sees them now. " if admin and not warning
           else "The light does not see them now. ")
    return no + "Not in the group", why + now + "Without administrator rights, it sees them only if your account is " \
        "in the Performance Log Users group: joining asks for an administrator's approval, then sign out and in.", True


def log(rows):
    DIR.mkdir(parents=True, exist_ok=True)
    new = not LOG.exists()
    with LOG.open("a", newline="", encoding="utf-8-sig") as f:  # BOM: Excel reads accents right
        w = csv.writer(f)
        if new:
            w.writerow(["start", "stop", "seconds", "type", "device", "program"])
        for start, program, stop, kind, device in rows:
            w.writerow([f"{start:%Y-%m-%d %H:%M:%S}", f"{stop:%Y-%m-%d %H:%M:%S}",
                        round((stop - start).total_seconds()), DEVICES[kind], device, program])


def error(text):
    DIR.mkdir(parents=True, exist_ok=True)
    with ERRORS.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n{text}\n")


def load_settings():
    try:
        return {**DEFAULTS, **json.loads(SETTINGS.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return json.loads(json.dumps(DEFAULTS))  # a fresh copy of the nested dict


def apply_scans(scans):
    """Hand the backend the settings' reads on a timer (key -> {"on", "seconds"}); one they lack keeps its value. Half
    a second at least: the light reads no faster, and a pause of 0 would keep a scan running without a break."""
    for key, scan in backend.SCANS.items():
        mine = scans.get(key) or {}
        scan.update(on=bool(mine.get("on", scan["on"])), seconds=max(0.5, float(mine.get("seconds", scan["seconds"]))))


def save_settings(settings):
    DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(settings, indent=2), encoding="utf-8")


def alarm_sound():
    """The alarm, three two-tone beeps (1.2 s), written once as a WAV file; its path."""
    if not ALARM.exists():
        rate, samples, n = 22050, [], 22050 // 10
        for _ in range(3):
            for freq in (880, 1320):  # 0.1 s each, faded in and out over 200 samples: no clicks
                samples += [int(14000 * min(1, i / 200, (n - i) / 200) * math.sin(2 * math.pi * freq * i / rate))
                            for i in range(n)]
            samples += [0] * (rate // 5)
        DIR.mkdir(parents=True, exist_ok=True)
        with wave.open(str(ALARM), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(rate)
            f.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return ALARM


def alarm_due(next_at, on, now, minutes):
    """(ring now?, next alarm time): every N minutes from when something comes into use, while the alarm is on."""
    if not on:
        return False, None
    if next_at is None:
        return False, now + datetime.timedelta(minutes=minutes)
    if now < next_at:
        return False, next_at
    return True, now + datetime.timedelta(minutes=minutes)


def icons():
    def square(text, bg, fg):
        pm = QPixmap(64, 64)
        pm.fill(QColor(bg))
        p = QPainter(pm)
        font = QFont("Arial")
        font.setBold(True)
        font.setPixelSize(40 if len(text) == 1 else 22)
        p.setFont(font)
        p.setPen(QColor(fg))
        p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, text)
        p.end()
        return QIcon(pm)

    idle = QPixmap(64, 64)
    idle.fill(Qt.GlobalColor.transparent)
    p = QPainter(idle)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#8a8a8a"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(18, 18, 28, 28)
    p.end()
    return {"idle": QIcon(idle), "error": square("!", "#ff00ff", "white"),
            **{(label, phase): QIcon(symbol(label, *colours))
               for label in LABELS.values() for phase, colours in enumerate([("#e00000", "white"), ("#ffd800", "black")])}}


# docs/logo.svg, here too so that the script runs alone; the selftest checks that the two agree
LOGO_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs>'
            '<radialGradient id="glow" cx="50%" cy="38%" r="75%"><stop offset="0" stop-color="#ff4b3e"/>'
            '<stop offset="1" stop-color="#b80000"/></radialGradient></defs>'
            '<rect x="2" y="14" width="60" height="36" rx="7" fill="#2a2a2a" stroke="#4a4d52" stroke-width="1.2"/>'
            '<rect x="6" y="18" width="52" height="28" rx="4" fill="url(#glow)"/>'
            '<path fill="#fff" fill-rule="evenodd" d="M14.75 26H15.15A3.8 3.8 0 0 1 18.95 29.8V34.2A'
            '3.8 3.8 0 0 1 15.15 38H14.75A3.8 3.8 0 0 1 10.95 34.2V29.8A3.8 3.8 0 0 1 14.75 26ZM14.95 28.8H14.95A'
            '1.2 1.2 0 0 1 16.15 30V34A1.2 1.2 0 0 1 14.95 35.2H14.95A1.2 1.2 0 0 1 13.75 34V30A'
            '1.2 1.2 0 0 1 14.95 28.8ZM20.15 38V26H22.95L24.85 32.8V26H27.65V38H24.85L22.95 31.2V38ZM32.05 38L'
            '35.1 26H37.4L40.45 38H37.65L37.1 35.4H35.4L34.85 38ZM35.15 33.6H37.35L36.25 29.2ZM41.65 26H44.45V38H'
            '41.65ZM45.65 38V26H49.25A3.7 3.7 0 0 1 49.25 33.4H48.45V38ZM48.45 28.5V30.9H49.15A'
            '1.2 1.2 0 0 0 49.15 28.5Z"/><path fill="#fff" d="M48.75 33.1H51.25L53.05 38H50.25Z"/></svg>')


def logo(size=64):
    """The project's logo, the windows' icon: an ON AIR sign."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    QSvgRenderer(QByteArray(LOGO_SVG.encode())).render(p)
    p.end()
    return QIcon(pm)


def symbol(label, bg, fg, radius=0):
    """One device drawn as large as the square (the tray shows it at ~20 px): microphone, camera, screen,
    or "+" for several; the tray icons, and the colour swatches of the settings."""
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(bg))
    p.drawRoundedRect(pm.rect(), radius, radius)
    p.setPen(QPen(QColor(fg), 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.setBrush(QColor(fg))
    if label == "MIC":
        p.drawRoundedRect(22, 4, 20, 32, 10, 10)  # capsule
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(12, 12, 40, 36, 180 * 16, 180 * 16)  # the U around it
        p.drawLine(32, 48, 32, 58)
        p.drawLine(20, 58, 44, 58)
    elif label == "CAM":
        p.drawRoundedRect(4, 18, 38, 28, 6, 6)  # body
        p.drawPolygon(QPolygon([QPoint(44, 32), QPoint(60, 20), QPoint(60, 44)]))  # lens
    elif label == "SCR":
        p.drawRoundedRect(6, 8, 52, 34, 4, 4)  # display
        p.drawLine(32, 44, 32, 53)  # stand
        p.drawLine(18, 56, 46, 56)
    else:
        p.drawLine(32, 14, 32, 50)
        p.drawLine(14, 32, 50, 32)
    p.end()
    return pm


class Frame:
    """Click-through frame around every screen's work area (it can pulse), and a message at the top of each
    screen, above every window; in one colour, or hidden."""

    # on Linux (XWayland) KWin lists Tool windows on Plasma's taskbar; unmanaged windows stay off it, still on top
    FLAGS = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
             | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus
             | (Qt.WindowType.X11BypassWindowManagerHint if sys.platform.startswith("linux") else Qt.WindowType.Widget))

    def __init__(self):
        self.sides, self.notes, self.key, self.layer = [], [], None, None
        self.pulse = QTimer(interval=40, timeout=self.fade)
        if sys.platform.startswith("linux") and os.environ.get("WAYLAND_DISPLAY"):
            try:  # layer-shell where the compositor offers it: windows would be tiled
                self.layer, self.offscreen = layer_shell.Client(), QFrame(objectName="note")
                QHBoxLayout(self.offscreen).setContentsMargins(16, 6, 16, 6)
            except OSError:  # GNOME: windows, through XWayland
                pass
        # on Wayland without layer-shell or an X server, windows cannot be placed: no frame, the tray icon stays
        self.windows = QGuiApplication.platformName() in ("windows", "xcb")

    def dress(self, w, colour, note, dpr):
        """The message's frame w in the colour, with the words and icons drawn for this pixel ratio."""
        ink = "black" if QColor(colour).lightness() > 140 else "white"
        w.setStyleSheet(f"QFrame#note {{ background-color: {colour}; }}"
                        f" QLabel {{ color: {ink}; font-size: 16pt; font-weight: bold; }}")
        w.hide()  # labels added to a visible widget show up later, and adjustSize() would miss them (off-centre)
        self.fill(w.layout(), note, ink, dpr)
        w.adjustSize()

    def image(self, colour, note, scale):
        """The message as layer_shell wants it: (width, height, premultiplied ARGB32 bytes) for this output scale."""
        self.dress(self.offscreen, colour, note, scale)
        img = QImage(self.offscreen.size() * scale, QImage.Format.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(scale)
        img.fill(Qt.GlobalColor.transparent)
        self.offscreen.render(img)
        return img.width(), img.height(), bytes(img.constBits())

    def show(self, colour, t=16, pulse=False, sides=True, note=None):
        """note: ((program, (kind, ...)), ...), shown as "In use" and each program after its devices' icons."""
        if (colour, t, pulse, sides, note) == self.key:
            return
        self.key, rects = (colour, t, pulse, sides, note), []
        if self.layer and self.layer.problem:
            error(self.layer.problem)
            self.layer = None
        if self.layer:
            images = {s: self.image(colour, note, s) for s in self.layer.scales} if colour and note else {}
            self.layer.show(QColor(colour).getRgb()[:3] if colour else None, t, pulse, sides, images)
            return
        screens = QGuiApplication.screens() if colour and self.windows else []  # read each time: monitors come and go
        for r in (screen.availableGeometry() for screen in screens if sides):  # work area: the taskbar stays visible
            rects += [(r.left(), r.top(), r.width(), t), (r.left(), r.bottom() - t + 1, r.width(), t),
                      (r.left(), r.top(), t, r.height()), (r.right() - t + 1, r.top(), t, r.height())]
        while len(self.notes) < (len(screens) if note else 0):
            w = QFrame(None, self.FLAGS, objectName="note")
            w.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            QHBoxLayout(w).setContentsMargins(16, 6, 16, 6)
            self.notes.append(w)
        for w in self.notes[len(screens) if note else 0:]:
            w.hide()
        for w, screen in zip(self.notes, screens if note else []):
            self.dress(w, colour, note, screen.devicePixelRatio())
            r = screen.availableGeometry()
            w.move(r.center().x() - w.width() // 2, r.top() + (t if sides else 0) + 8)
            w.show()
            w.raise_()
        while len(self.sides) < len(rects):
            w = QWidget(None, self.FLAGS)
            w.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            w.setAutoFillBackground(True)
            self.sides.append(w)
        for w in self.sides[len(rects):]:
            w.hide()
        for w, rect in zip(self.sides, rects):
            palette = w.palette()
            palette.setColor(QPalette.ColorRole.Window, QColor(colour))
            w.setPalette(palette)
            w.setGeometry(*rect)
            w.setWindowOpacity(1.0)
            w.show()
            w.raise_()
        if colour and pulse:
            self.pulse.start()
        else:
            self.pulse.stop()

    @staticmethod
    def fill(row, note, ink, dpr):
        """The message's words and icons, drawn for the screen's pixel ratio so they stay sharp."""
        while row.count():
            if (item := row.takeAt(0)).widget():
                item.widget().setParent(None)
        row.addWidget(QLabel("In use"))
        side = round(26 * dpr)
        for program, kinds in note:
            row.addSpacing(20)
            for kind in kinds:
                pm = symbol(LABELS[kind], "transparent", ink).scaled(side, side, Qt.AspectRatioMode.KeepAspectRatio,
                                                                      Qt.TransformationMode.SmoothTransformation)
                pm.setDevicePixelRatio(dpr)
                row.addWidget(QLabel(pixmap=pm, accessibleName=DEVICES[kind]))
            row.addSpacing(2)
            row.addWidget(QLabel(program))

    def fade(self):
        level = 0.65 + 0.35 * math.cos(time.monotonic() * math.pi)  # from 30% to 100% and back every 2 s
        for w in self.sides:
            if w.isVisible():
                w.setWindowOpacity(level)


def text(words, points=0, bold=False, secondary=False):
    """A label in the platform's font: some points larger or smaller, semibold, or in the grey of secondary text."""
    w = QLabel(words, wordWrap=True)
    font = w.font()
    font.setPointSizeF(font.pointSizeF() + points)
    if bold:
        font.setWeight(QFont.Weight.DemiBold)
    w.setFont(font)
    if secondary:
        palette = w.palette()
        for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):  # disabled keeps its own grey
            grey = palette.color(group, QPalette.ColorRole.WindowText)
            grey.setAlphaF(0.65)  # contrast 6:1 or more, on light and dark themes
            palette.setColor(group, QPalette.ColorRole.WindowText, grey)
        w.setPalette(palette)
    return w


class Switch(QCheckBox):
    """An on/off switch: a check box drawn as a pill, so keyboard and screen readers treat it as one."""

    def sizeHint(self):
        return QSize(50, 28)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        group = QPalette.ColorGroup.Normal if self.isEnabled() else QPalette.ColorGroup.Disabled
        ink, accent = self.palette().color(group, QPalette.ColorRole.WindowText), self.palette().color(group, QPalette.ColorRole.Accent)
        track = QRectF(4, (self.height() - 20) / 2, 42, 20)
        if self.isChecked():
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(accent)
        else:
            p.setPen(QPen(ink, 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(track, 10, 10)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self.palette().color(group, QPalette.ColorRole.HighlightedText) if self.isChecked() else ink)
        p.drawEllipse(QPointF(track.right() - 10 if self.isChecked() else track.left() + 10, track.center().y()), 6, 6)
        if self.hasFocus() and self.window().testAttribute(Qt.WidgetAttribute.WA_KeyboardFocusChange):
            p.setPen(QPen(ink, 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(track.adjusted(-3, -3, 3, 3), 13, 13)  # keyboard focus only, as Windows does


class Card(QFrame):
    """A rounded panel of settings rows with a line between them, in the platform's colours."""

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(0)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        line = QColor(self.palette().color(QPalette.ColorRole.WindowText))
        line.setAlphaF(0.12)
        p.setPen(QPen(line, 1))
        p.setBrush(self.palette().color(QPalette.ColorRole.Base))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        rows = [w for w in self.children() if isinstance(w, QWidget)]
        for w in rows[:-1]:
            y = w.geometry().bottom() + 1
            p.drawLine(QPointF(16, y), QPointF(self.width() - 16, y))


class SettingsDialog(QDialog):
    """The settings in three tabs, saved as they change (changed() gets values())."""

    def __init__(self, settings, changed=lambda values: None):
        super().__init__()
        self.setWindowTitle("Settings - " + TITLE)
        self.setWindowIcon(QIcon(symbol("MIC", "#e00000", "white", 12)))
        self.changed = changed
        minutes = settings["ask_after_minutes"]
        self.frame, self.pulse, self.note = (Switch(checked=settings[key]) for key in ("frame", "frame_pulse", "note"))
        self.ask = Switch(checked=minutes is not None)
        self.px = QSpinBox(minimum=1, maximum=50, value=settings["frame_px"], suffix=" px")
        self.minutes = QSpinBox(minimum=1, maximum=24 * 60, value=minutes or 15, suffix=" minutes")  # 15: offered when it is switched on
        self.answer_minutes = QSpinBox(minimum=1, maximum=120, value=settings["answer_minutes"], suffix=" minutes")
        self.snooze = QSpinBox(minimum=1, maximum=24 * 60, value=settings["snooze_minutes"], suffix=" minutes")
        self.close_on = {state: QCheckBox(label, checked=settings["close_when"] in (state, "both"))
                         for state, label in (("screensaver", "When the screensaver starts"),
                                              ("lock", "When the screen locks"))}
        close_on = QWidget()
        boxes = QVBoxLayout(close_on)
        boxes.setContentsMargins(0, 0, 0, 0)
        for box in self.close_on.values():
            boxes.addWidget(box)
        self.alarm = Switch(checked=settings["alarm"])
        self.alarm.toggled.connect(lambda on: on and backend.play(alarm_sound()))  # let it be heard once
        self.alarm_minutes = QSpinBox(minimum=1, maximum=240, value=settings["alarm_minutes"], suffix=" minutes")
        self.read_seconds = QSpinBox(minimum=0, maximum=60, value=settings["screen_read_seconds"], suffix=" seconds",
                                     specialValueText="First read")
        for spin in (self.px, self.minutes, self.answer_minutes, self.snooze, self.alarm_minutes, self.read_seconds):
            spin.setMinimumWidth(130)
        self.colours, swatches = {**COLOURS, **settings["frame_colours"]}, QWidget()
        row = QHBoxLayout(swatches)
        row.setContentsMargins(0, 0, 0, 0)
        for label, name in (("MIC", "Microphone"), ("CAM", "Webcam"), ("SCR", "Screen sharing"), ("M+C", "Several")):
            button = QToolButton(text=name, autoRaise=True, iconSize=QSize(36, 36),
                                 toolButtonStyle=Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setToolTip(f"Change the colour for {name.lower()}")
            self.paint(button, label)
            button.clicked.connect(lambda checked=False, b=button, l=label: self.pick(b, l))
            row.addWidget(button)

        self.tabs, pages = QTabWidget(documentMode=True), []
        # the Windows 11 style marks the current tab only by a faint background: an accent bar under it instead
        # shortcut: colours taken when the window opens; a light/dark switch meanwhile shows once it is reopened
        accent, dim, ink = (self.palette().color(role).name() for role in (
            QPalette.ColorRole.Accent, QPalette.ColorRole.PlaceholderText, QPalette.ColorRole.WindowText))
        self.tabs.tabBar().setStyleSheet(
            f"QTabBar::tab {{ background: transparent; border: 1px solid transparent; border-bottom: 3px solid transparent;"
            f" padding: 5px 11px 4px 11px; margin-right: 4px; color: {dim}; }}"
            f"QTabBar::tab:selected {{ border-bottom-color: {accent}; color: {ink}; }}"
            f"QTabBar::tab:hover:!selected {{ color: {ink}; border-bottom-color: {dim}; }}"
            f"QTabBar::tab:focus {{ border: 1px dotted {ink}; border-bottom: 3px solid {accent}; }}")  # keyboard only

        def page(title):
            """A tab's page; it scrolls when the screen is shorter than the window (a laptop at 150%)."""
            content = QWidget()
            layout = QVBoxLayout(content)
            layout.setContentsMargins(8, 16, 8, 8)  # with the tabs' own 16: 24 from the window's edge
            layout.setSpacing(8)
            scroll = QScrollArea(widgetResizable=True, frameShape=QFrame.Shape.NoFrame,
                                 horizontalScrollBarPolicy=Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setWidget(content)
            self.tabs.addTab(scroll, title)
            pages.append(layout)
            return layout

        layout = page("While in use")
        card = self.card(layout)
        self.row(card, "Frame around every monitor", "A coloured border along the edges of each screen.", self.frame)
        frame_rows = [self.row(card, "Thickness", "", self.px, indent=True),
                      self.row(card, "Pulse", "The frame fades in and out every 2 seconds.", self.pulse, indent=True)]
        self.row(card, "Message above every window", "Names the device and the program, at the top of each screen.", self.note)
        self.row(card, "Colours", "Click one to change it.", swatches)
        self.row(card, "Alarm", "A short sound every few minutes, as long as something is in use.", self.alarm)
        alarm_rows = [self.row(card, "Every", "Counted from when a device comes into use.", self.alarm_minutes,
                               indent=True)]
        layout = page("When you are away")
        card = self.card(layout)
        self.row(card, "Ask whether I still need them",
                 "When the mouse and the keyboard have not been used for a while and the microphone, the webcam or "
                 "screen sharing is in use. Nothing is closed while the question waits for you.", self.ask)
        ask_rows = [self.row(card, "Ask after", "Minutes without mouse or keyboard input.", self.minutes, indent=True),
                    self.row(card, "Answer within", "If you answer No, or do not answer in time, the programs are closed.",
                             self.answer_minutes, indent=True),
                    self.row(card, "Ask again after", "For the question's \"Ask again\" button: minutes without mouse "
                             "or keyboard input before the next question, instead of the ones above.", self.snooze, indent=True)]
        self.row(card, "Close them without asking",
                 "At once, while something is in use.", close_on)
        layout.addWidget(text("Closing ends, once, every program using the microphone, the webcam or the screen at that "
                              "moment." + ("" if backend.idle_seconds() is not None else
                                           " This desktop does not tell how long the mouse and the keyboard have been "
                                           f"idle ({backend.IDLE_NOTE}), so the question never comes."),
                              -1, secondary=True))
        layout = page("Detection")
        card = self.card(layout)
        self.row(card, "Screen reads count after",
                 "Programs that copy the screen piece by piece (GDI on Windows, X11 or screencopy on Linux) count as "
                 "sharing it once they keep reading this long. Thunderbird and Firefox read it once whenever they open "
                 "a page; a screenshot is a single read.",
                 self.read_seconds)
        if sys.platform == "win32":  # GDI reads need Performance Log Users (or administrator rights)
            self.gdi_light, self.gdi_text, self.join = QLabel(), text("", -1, secondary=True), QPushButton("Join the group")
            control = QWidget()
            line = QHBoxLayout(control)
            line.setContentsMargins(0, 0, 0, 0)
            line.addWidget(self.gdi_light)
            line.addWidget(self.join)
            self.row(card, "Programs that copy the screen with GDI", self.gdi_text, control)
            self.join.clicked.connect(self.join_group)
            self.show_gdi()
        layout.addSpacing(12)
        layout.addWidget(text("Reads on a timer", 2, bold=True))
        card, self.scans = self.card(layout), {}
        for key, scan in backend.SCANS.items():
            mine = {**DEFAULTS["scans"][key], **settings["scans"].get(key, {})}
            switch = Switch(checked=mine["on"])
            seconds = QDoubleSpinBox(minimum=0.5, maximum=3600, singleStep=0.5, decimals=1, value=mine["seconds"],
                                     prefix="every ", suffix=" s")
            seconds.setMinimumWidth(130)
            seconds.setLocale(QLocale.c())  # a dot before the decimals, whatever the system says
            switch.setAccessibleName(scan["name"])
            seconds.setAccessibleName(scan["name"] + ": seconds between two reads")
            control = QWidget()
            line = QHBoxLayout(control)
            line.setContentsMargins(0, 0, 0, 0)
            line.addWidget(seconds)
            line.addWidget(switch)
            self.row(card, scan["name"], scan["about"], control)
            switch.toggled.connect(seconds.setEnabled)
            seconds.setEnabled(switch.isChecked())
            for signal in (switch.toggled, seconds.valueChanged):
                signal.connect(lambda *_: self.changed(self.values()))
            self.scans[key] = switch, seconds
        layout.addWidget(text("Each of these looks again after its own pause; the other ways wait for the system to "
                              "report a change. A longer pause spares the processor, but a program is shown later; "
                              "off, what it finds is not shown at all.", -1, secondary=True))
        for layout in pages:
            layout.addStretch(1)  # a shorter tab keeps its rows at the top
        footer, close = QHBoxLayout(), QPushButton("Close", default=True)
        footer.setContentsMargins(8, 12, 8, 20)
        close.clicked.connect(self.accept)
        footer.addWidget(text("Changes are saved as you make them.", -1, secondary=True), 1)
        footer.addWidget(close)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 0)
        outer.setSpacing(0)
        outer.addWidget(self.tabs)
        outer.addLayout(footer)

        for switch, rows in ((self.frame, frame_rows), (self.ask, ask_rows), (self.alarm, alarm_rows)):
            for w in rows:
                switch.toggled.connect(w.setEnabled)
                w.setEnabled(switch.isChecked())
        for signal in (self.frame.toggled, self.pulse.toggled, self.note.toggled, self.ask.toggled, self.alarm.toggled,
                       self.px.valueChanged, self.minutes.valueChanged, self.answer_minutes.valueChanged,
                       self.snooze.valueChanged, *(box.toggled for box in self.close_on.values()),
                       self.alarm_minutes.valueChanged, self.read_seconds.valueChanged):
            signal.connect(lambda *_: self.changed(self.values()))
        self.setMinimumWidth(640)
        # the tallest tab's wrapped texts at the real width (adjustSize() would take a narrower one), within the screen
        tall = (max(layout.parentWidget().heightForWidth(640 - 32) for layout in pages)
                + 12 + self.tabs.tabBar().sizeHint().height() + footer.sizeHint().height())
        self.resize(640, min(tall, QGuiApplication.primaryScreen().availableGeometry().height() - 60))
        self.frame.setFocus()  # not the tab bar: its focus ring would show before any key is pressed

    @staticmethod
    def card(layout):
        card = Card()
        layout.addWidget(card)
        return card

    @staticmethod
    def row(card, title, description, control, indent=False):
        """A row of the card: its title and description on the left, the control on the right."""
        row, words = QWidget(), QVBoxLayout()
        line = QHBoxLayout(row)
        line.setContentsMargins(44 if indent else 16, 10, 16, 10)
        line.setSpacing(16)
        words.setSpacing(2)
        words.addWidget(text(title))
        if description:  # a text, or a label to change later
            words.addWidget(description if isinstance(description, QLabel) else text(description, -1, secondary=True))
        line.addLayout(words, 1)
        line.setAlignment(words, Qt.AlignmentFlag.AlignVCenter)  # title and description stay together
        line.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        control.setAccessibleName(title)
        card.layout().addWidget(row)
        return row

    def show_gdi(self):
        light, words, offer = gdi_state(backend.in_group(backend.PERF_LOG_USERS), backend.in_group(backend.ADMINISTRATORS),
                                        backend.JOINED, backend.WARNING)
        self.gdi_light.setText(light)
        self.gdi_text.setText(words)
        self.join.setVisible(offer)

    def join_group(self):
        """Windows' administrator prompt, in a thread of its own: the light keeps going while it waits."""
        self.join.setEnabled(False)
        backend.JOINED = None
        worker = threading.Thread(target=backend.join_perf_log_users, args=(int(self.winId()),), daemon=True)
        worker.start()
        wait = QTimer(self, interval=300)

        def done():
            if not worker.is_alive():
                wait.stop()
                self.join.setEnabled(True)
                self.show_gdi()
        wait.timeout.connect(done)
        wait.start()

    def paint(self, button, label):
        colour = QColor(self.colours[label])
        button.setIcon(QIcon(symbol(label, colour.name(), "black" if colour.lightness() > 140 else "white", 14)))

    def pick(self, button, label):
        colour = QColorDialog.getColor(QColor(self.colours[label]), self, f"Colour for {button.text().lower()}")
        if colour.isValid():
            self.colours[label] = colour.name()
            self.paint(button, label)
            self.changed(self.values())

    def values(self):
        close_on = [state for state, box in self.close_on.items() if box.isChecked()]
        return {"ask_after_minutes": self.minutes.value() if self.ask.isChecked() else None,
                "answer_minutes": self.answer_minutes.value(), "snooze_minutes": self.snooze.value(),
                "close_when": "both" if len(close_on) == 2 else (close_on[0] if close_on else None),
                "frame": self.frame.isChecked(), "frame_px": self.px.value(),
                "frame_pulse": self.pulse.isChecked(), "frame_colours": self.colours, "note": self.note.isChecked(),
                "alarm": self.alarm.isChecked(), "alarm_minutes": self.alarm_minutes.value(),
                "screen_read_seconds": self.read_seconds.value(),
                "scans": {key: {"on": switch.isChecked(), "seconds": seconds.value()}
                          for key, (switch, seconds) in self.scans.items()}}


class AboutDialog(QDialog):
    """Logo, name, version, what it does, the project's page, copyright, the license and what it is built with."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("About " + TITLE)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 20)
        layout.setSpacing(6)
        picture = logo(192).pixmap(192, 192)
        picture.setDevicePixelRatio(2)  # 96 px, sharp at 200% scaling
        icon = QLabel()
        icon.setPixmap(picture)
        layout.addWidget(icon, alignment=Qt.AlignmentFlag.AlignHCenter)
        for label in (text(TITLE, 8, bold=True), text(f"Version {VERSION}", -1, secondary=True)):
            label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            layout.addWidget(label)
        layout.addSpacing(12)
        layout.addWidget(text("A light that tells you, in a way you cannot miss, when a program is using your "
                              "microphone or your webcam, or sharing your screen."))
        page = text(f'<a href="{HOMEPAGE}">{HOMEPAGE.removeprefix("https://")}</a>')
        page.setOpenExternalLinks(True)
        layout.addWidget(page)
        layout.addSpacing(12)
        layout.addWidget(text("Copyright \u00a9 2026 6801318d8d. Released under the MIT License: free to use, copy, "
                              "change and share, without any warranty."))
        parts = "pycaw and comtypes (MIT)" if sys.platform == "win32" else "python-xlib (LGPL-2.1)"
        layout.addWidget(text(f"Built with Python {sys.version.split()[0]}, Qt {qVersion()} through PySide6 "
                              f"(LGPL-3.0), and {parts}. The way Desktop Duplication captures are found comes from "
                              '<a href="https://github.com/Zephkek/ScreenLight">ScreenLight</a>.', -1, secondary=True))
        layout.itemAt(layout.count() - 1).widget().setOpenExternalLinks(True)
        self.license_text = QPlainTextEdit(readOnly=True, visible=False, minimumHeight=220)
        footer, close = QHBoxLayout(), QPushButton("Close", default=True)
        if (license_file := Path(__file__).with_name("LICENSE")).exists():
            self.license_text.setPlainText(license_file.read_text(encoding="utf-8"))
            show = QPushButton("License", checkable=True, autoDefault=False)
            show.toggled.connect(self.license_text.setVisible)
            show.toggled.connect(lambda: QTimer.singleShot(0, self.fit))
            footer.addWidget(show)
        else:  # the script copied alone
            footer.addWidget(link := text(f'<a href="{HOMEPAGE}/blob/master/LICENSE">License</a>'))
            link.setOpenExternalLinks(True)
        layout.addWidget(self.license_text)
        footer.addStretch(1)
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        layout.addSpacing(8)
        layout.addLayout(footer)
        self.setFixedWidth(460)
        self.fit()

    def fit(self):  # the height the wrapped text needs at this width: adjustSize() measures it narrower
        self.resize(self.width(), self.heightForWidth(self.width()))


class Question(QDialog):
    """"Do you still need them?", above every window, without taking the keyboard and without a close button:
    only an answer, or the end of the countdown, ends it."""

    def __init__(self, minutes, snooze, answer):
        super().__init__(None, Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.CustomizeWindowHint | Qt.WindowType.WindowTitleHint)
        self.setWindowTitle(TITLE)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)  # a key typed elsewhere must not answer
        font = self.font()
        font.setPointSize(font.pointSize() + 4)
        self.setFont(font)
        self.using, self.countdown = QLabel(), QLabel()
        layout, row = QVBoxLayout(self), QHBoxLayout()
        layout.setSizeConstraint(QVBoxLayout.SizeConstraint.SetFixedSize)  # as large as its text, and tiling desktops (sway) float a fixed size
        for words, said in (("Yes, I still need them", "yes"), (f"Ask again in {snooze} minutes", "later"),
                            ("No, close them", "no")):
            button = QPushButton(words)
            button.setAutoDefault(False)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda checked=False, said=said: answer(said))
            row.addWidget(button)
        layout.addWidget(QLabel(f"No mouse or keyboard input for {minutes} minute{'s' if minutes != 1 else ''}, "
                                "and these programs are in use:"))
        layout.addWidget(self.using)
        layout.addWidget(QLabel("Do you still need them?"))
        layout.addWidget(self.countdown)
        layout.addLayout(row)

    def show_state(self, using, left):
        self.using.setText("\n".join(f"    {name}: {', '.join(DEVICES[k] for k in kinds)}" for name, kinds in using))
        self.countdown.setText(f"If you do not answer, they will be closed in {int(left) // 60}:{int(left) % 60:02d}.")

    def reject(self):  # Esc: not an answer
        pass

    def closeEvent(self, event):  # a window manager that offers to close it anyway
        event.ignore()


class Light:
    def __init__(self, app):
        self.app, self.icons, self.frame = app, icons(), Frame()
        self.settings = load_settings()
        apply_scans(self.settings["scans"])
        self.open = {}       # (kind, device, pid) -> (start, program)
        self.question, self.deadline = None, None
        self.snooze = None   # minutes without input before the next question, after "Ask again in Z minutes"
        self.next_alarm = None
        self.reads = {}      # screen reads (GDI, X11) -> since when, monotonic
        self.tick, self.shown, self.last_error, self.dialog, self.about = 0, None, None, None, None
        self.away, self.closed_at = set(), -math.inf  # screensaver or lock already on; monotonic time of the last close
        self.tray = QSystemTrayIcon(self.icons["idle"])
        self.tray.setToolTip(TITLE)  # the first tooltip also finds our entry in NotifyIconSettings (Windows)
        menu = QMenu()
        menu.addAction("Settings...", self.show_settings)
        self.close_action = menu.addAction("Close programs in use", self.close_programs)
        self.close_action.setEnabled(False)
        menu.addAction("Open log", open_log)
        menu.addSeparator()
        menu.addAction("About...", self.show_about)
        menu.addAction("Quit", self.quit)
        self.menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: reason == QSystemTrayIcon.ActivationReason.Trigger and self.show_settings())
        self.tray.show()
        if isinstance(muted := self.settings.pop("cut", {}).get("microphone"), list):
            backend.unmute_microphones(muted)  # an older version's turn-off, left by a run that was killed
        self.settings.pop("answer_seconds", None)  # an older version's setting
        save_settings(self.settings)
        self.timer = QTimer(interval=500, timeout=self.step)
        self.timer.start()

    def step(self):
        self.tick += 1
        if (problem := SNAPSHOT["error"]) is not None:
            if problem != self.last_error:
                error(problem)
                self.last_error = problem
            self.tray.setIcon(self.icons["error"])
            self.tray.setToolTip(f"Light broken: see {ERRORS}"[:120])
            self.frame.show(None)
            self.shown = None
            return
        now = datetime.datetime.now().replace(microsecond=0)
        current = steady(self.reads, SNAPSHOT["sessions"], time.monotonic(), self.settings["screen_read_seconds"])
        if rows := update(self.open, current, now, backend.program):
            log(rows)
        live = {kind for kind, _, _ in self.open}
        top = next((kind for kind in ("screen", "webcam", "microphone") if kind in live), None)  # one in the tray
        programs = {}
        for (kind, _, _), (_, program) in self.open.items():
            programs.setdefault(Path(program).name, set()).add(kind)
        using = tuple((name, tuple(k for k in DEVICES if k in kinds_)) for name, kinds_ in sorted(programs.items()))
        minutes = (self.snooze or ask) if (ask := self.settings["ask_after_minutes"]) else None
        self.close_if_away(live)
        if self.question:
            if not live:
                self.answer("yes")  # nothing in use any more: nothing to close
            elif (left := (self.deadline - now).total_seconds()) <= 0:
                self.answer("no")
            else:
                self.question.show_state(using, left)
        elif (minutes and live and (idle := backend.idle_seconds() or 0) >= minutes * 60
              and time.monotonic() - idle > self.closed_at  # closed once: only an absence begun since then asks again
              and (backend.idle_seconds(fresh=True) or 0) >= minutes * 60):  # a touch since the last read cancels it
            self.ask(minutes, now, using)
        tip = "; ".join(f"{name}: {', '.join(DEVICES[k] for k in kinds_)}" for name, kinds_ in using)
        if top:
            self.tray.setIcon(self.icons[LABELS[top], self.tick % 2])
        elif self.shown != "idle":
            self.tray.setIcon(self.icons["idle"])
        self.shown = "on" if top else "idle"
        self.close_action.setEnabled(bool(live))
        tip = f"{TITLE}\n{tip}" if tip else f"{TITLE}: nothing in use"  # the light's name, then who uses what
        if (tip := tip[:120]) != self.tray.toolTip():  # Windows caps tray tooltips at 127 characters
            self.tray.setToolTip(tip)
        s = self.settings
        colours = {**COLOURS, **s["frame_colours"]}
        colour = (colours[LABELS[top]] if len(live) == 1 else colours["M+C"]) if top else None
        self.frame.show(colour if s["frame"] or s["note"] else None, s["frame_px"],
                        s["frame_pulse"], s["frame"], using if top and s["note"] else None)
        ring, self.next_alarm = alarm_due(self.next_alarm, bool(top) and s["alarm"], now, s["alarm_minutes"])
        if ring:
            backend.play(alarm_sound())
        if hasattr(backend, "promote") and self.tick <= 120 and self.tick % 10 == 1:
            backend.promote(TITLE)  # during the first minute: Explorer adds its entry a moment after the icon

    def ask(self, minutes, now, using):
        self.snooze = None  # after this question, X minutes again, unless it says otherwise
        self.deadline = now + datetime.timedelta(minutes=self.settings["answer_minutes"])
        self.question = Question(minutes, self.settings["snooze_minutes"], self.answer)
        self.question.show_state(using, (self.deadline - now).total_seconds())
        self.question.show()
        self.question.raise_()

    def answer(self, said):
        """yes: nothing; later: the next question after Z minutes without input; no: close the programs."""
        question, self.question = self.question, None
        if question is None:  # already answered
            return
        question.hide()
        question.deleteLater()
        if said == "later":
            self.snooze = self.settings["snooze_minutes"]
        elif said == "no":
            self.close_programs()

    def close_if_away(self, live):
        """Close the programs at once when the screensaver starts or the screen locks, as the settings ask. Each start
        or lock closes once; one already on when something comes into use counts as starting then."""
        if not (when := self.settings["close_when"]) or not live:
            self.away = set()
            return
        away = backend.away()
        if (away - self.away) & ({"screensaver", "lock"} if when == "both" else {when}):
            if self.question:
                self.answer("no")  # the question goes, its programs are closed
            else:
                self.close_programs()
        self.away = away

    def close_programs(self):
        """Close, once, every program using the microphone, the webcam or the screen, and say which."""
        self.closed_at = time.monotonic()
        notes, done = [], {os.getpid()}
        for (_, _, pid), (_, program) in list(self.open.items()):
            if pid not in done:
                done.add(pid)
                why = backend.close_program(pid) if pid else "its program is unknown: elevated, or another user's"
                notes.append(f"{Path(program).name} " + (f"not closed ({why})." if why else "closed."))
        self.tray.showMessage(TITLE, "\n".join(notes) or "Nothing was in use any more.")

    def show_settings(self):
        """Not modal: a question that comes up meanwhile must stay clickable."""
        if not self.dialog:
            self.dialog = SettingsDialog(self.settings, self.apply_settings)
            # dropped after the signal: deleting the window inside its own signal would crash
            self.dialog.finished.connect(lambda: QTimer.singleShot(0, lambda: setattr(self, "dialog", None)))
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def show_about(self):
        if not self.about:
            self.about = AboutDialog()
            self.about.finished.connect(lambda: QTimer.singleShot(0, lambda: setattr(self, "about", None)))
        self.about.show()
        self.about.raise_()
        self.about.activateWindow()

    def apply_settings(self, values):
        self.settings.update(values)
        apply_scans(self.settings["scans"])
        save_settings(self.settings)

    def quit(self):
        self.answer("yes")  # an open question goes away without closing anything
        log(update(self.open, set(), datetime.datetime.now().replace(microsecond=0), backend.program))
        self.tray.hide()
        self.app.quit()


def open_log():
    target = str(LOG if LOG.exists() else DIR)
    if sys.platform == "win32":
        os.startfile(target)
    else:
        os.spawnlp(os.P_NOWAIT, "xdg-open", "xdg-open", target)


def selftest():
    t0, t1 = datetime.datetime(2026, 1, 1, 10), datetime.datetime(2026, 1, 1, 10, 5)
    mic, cam, open_ = ("microphone", "Mic", 1), ("webcam", "Cam", 2), {}
    assert update(open_, {mic, cam}, t0, str) == [] and open_ == {mic: (t0, "1"), cam: (t0, "2")}
    assert update(open_, {cam}, t1, str) == [(t0, "1", t1, "microphone", "Mic")]
    assert update(open_, set(), t1, str) == [(t0, "2", t1, "webcam", "Cam")] and not open_
    sources = [{"index": 1, "name": "alsa_output.pci.analog-stereo.monitor", "description": "Monitor of Speakers",
                "monitor_of_sink": "alsa_output.pci.analog-stereo", "properties": {"device.class": "monitor"}},
               {"index": 2, "name": "alsa_input.usb-cam.mono", "description": "USB Camera Mic",
                "monitor_of_sink": None, "properties": {"device.class": "sound"}}]
    outputs = [{"source": 2, "corked": False, "properties": {"application.process.id": "123"}},
               {"source": 1, "corked": False, "properties": {"application.process.id": "124"}},  # records the speakers
               {"source": 2, "corked": True, "properties": {"application.process.id": "125"}},  # paused
               {"source": 2, "corked": False, "properties": {"application.process.id": "126", "stream.monitor": "true"}},
               {"source": 2, "corked": False, "properties": {"application.process.id": "127",  # a meter on PulseAudio
                                                              "application.id": "org.PulseAudio.pavucontrol"}}]
    assert backend_linux.mic_streams(sources, outputs) == {("microphone", "USB Camera Mic", 123)}
    direct = [{"source": 2, "client": "7", "corked": False, "properties": {}}]  # pw-record: the pid is on its client
    assert backend_linux.mic_streams(sources, direct, [{"index": 7, "properties": {"application.process.id": "321"}}]) \
        == {("microphone", "USB Camera Mic", 321)}
    node = lambda i, name, cls, client=None, **more: {"id": i, "type": "PipeWire:Interface:Node", "info": {"props": {
        "node.name": name, "media.class": cls, "client.id": client, **more}}}
    link = lambda i, out, inp, state="active": {"id": i, "type": "PipeWire:Interface:Link",
                                                "info": {"output-node-id": out, "input-node-id": inp, "state": state}}
    client = lambda i, pid, **more: {"id": i, "type": "PipeWire:Interface:Client",
                                     "info": {"props": {"pipewire.sec.pid": pid, **more}}}
    cast = "Stream/Output/Video"  # as KWin 6.8 (node.name kwin_wayland) and Mutter 51 (gnome-shell) publish screencasts
    dump = [node(50, "kwin_wayland", cast), node(60, "webrtc-consume-stream", "Stream/Input/Video", 70), client(70, 4321),
            link(80, 50, 60), node(51, "kwin_wayland", cast), node(61, "thumb", "Stream/Input/Video", 71), client(71, 99),
            link(81, 51, 61)]
    comm = {4321: "firefox", 99: "plasmashell", 555: "gst-launch-1.0", 1608: "xdg-desktop-por", 2: "kthreadd",
            700: "firefox", 701: "firefox", 3069: "parecord", 3071: "pw-record", 1225: "pipewire"}.get
    assert backend_linux.pw_streams(dump, comm) == {("screen", "Screen capture", 4321)}  # not plasmashell's thumbnail
    assert backend_linux.pw_streams(dump[:1], comm) == set()  # a stream nobody reads
    assert backend_linux.pw_streams([*dump[:3], link(80, 50, 60, "paused")], comm) == set()  # no frames flow
    gnome = [node(84, "gnome-shell", cast), node(85, "camtest", "Stream/Input/Unknown", 86), client(86, 555), link(87, 84, 85)]
    assert backend_linux.pw_streams(gnome, comm) == {("screen", "Screen capture", 555)}
    portal = lambda app_pid, binary, **more: [*gnome[:2], client(86, 1608, **{  # through the portal, as Mutter 51 showed it
        "pipewire.access": "portal", "application.process.id": app_pid, "application.process.binary": binary, **more}),
        gnome[3]]
    assert backend_linux.pw_streams(portal(555, "gst-launch-1.0"), comm) == {("screen", "Screen capture", 555)}
    assert backend_linux.pw_streams(portal(2, "firefox"), comm, lambda: [2, 701, 700]) \
        == {("screen", "Screen capture", 1608)}  # a sandbox's PID 2, no app ID: the portal, not any firefox
    flatpak = {"pipewire.access.portal.app_id": "org.mozilla.firefox"}  # as for GNOME Snapshot 51 from Flathub
    found = {}
    assert backend_linux.pw_streams(portal(2, "firefox", **flatpak), comm, lambda: [2, 701, 700],
                                    {701: "org.mozilla.firefox"}.get, found) == {("screen", "Screen capture", 701)}  # not 700
    assert backend_linux.pw_streams(portal(2, "firefox", **flatpak), comm, lambda: [2, 700], {}.get, found) \
        == {("screen", "Screen capture", 701)}  # the app ended a moment before its client: still the app's
    assert backend_linux.pw_streams(gnome[:1], comm, found=found) == set() and not found  # the client went: forgotten
    assert backend_linux.pw_streams(portal(2, "firefox", **flatpak), comm, lambda: [2, 700], {}.get, found) \
        == {("screen", "Screen capture", 1608)}  # no process in the app: the portal, never a same-named stranger
    assert backend_linux.pw_streams(portal(2, "zoom"), comm, lambda: [2, 700]) \
        == {("screen", "Screen capture", 1608)}  # not found: the portal, for an unknown program
    assert backend_linux.pw_streams([*gnome[:2], client(86, 1608), gnome[3]], comm) == set()  # KDE's dialog preview
    camera = [node(81, "v4l2_input.platform-vivid.0", "Video/Source", **{"object.path": "v4l2:/dev/video-none",
                                                                          "media.role": "Camera"}),
              node(90, "pwcons", "Stream/Input/Unknown", 86), client(86, 555), link(91, 81, 90)]
    assert backend_linux.pw_streams(camera, comm) == {("webcam", "/dev/video-none", 555)}  # no sysfs name: the device
    reads = lambda i, cl, state="active", **more: [node(i, "rec", "Stream/Input/Audio", cl, **more), link(i + 1, 63, i, state)]
    pulse = lambda i, pid: client(i, 1472, **{"client.api": "pipewire-pulse", "application.process.id": pid})  # 1472: pipewire-pulse
    audio = [node(63, "vmic", "Audio/Source", **{"node.description": "VirtualMic"}),
             *reads(78, 76), pulse(76, 3069), *reads(82, 77), client(77, 3071),  # parecord, pw-record
             *reads(94, 92, **{"stream.monitor": True}), pulse(92, 3061),  # pavucontrol's level meter
             *reads(67, 54), client(54, 1225), *reads(100, 102, "paused"), pulse(102, 3080)]  # PipeWire's loopback; corked
    assert backend_linux.pw_streams(audio, comm) == {("microphone", "VirtualMic", 3069), ("microphone", "VirtualMic", 3071)}
    easy = [audio[0], node(85, "easyeffects_source", "Audio/Source/Virtual", **{  # as EasyEffects 8.2 builds it
                "node.description": "Easy Effects Source", "node.group": "ee_source_group"}),
            node(89, "ee_sie_spectrum", None, 120, **{"node.group": "ee_source_group"}), client(120, 3180),
            link(90, 63, 89), node(134, "parecord", "Stream/Input/Audio", 76), pulse(76, 3069), link(135, 85, 134)]
    assert backend_linux.pw_streams(easy, comm) == {("microphone", "Easy Effects Source", 3069)}  # not EasyEffects
    casts = {}  # niri 26.04's event stream, as wayvnc with a VNC client connected showed it
    wayvnc = {"stream_id": 1, "session_id": 1, "kind": "WlrScreencopy", "target": {"Output": {"name": "winit"}},
              "is_dynamic_target": False, "is_active": True, "pid": 3125, "pw_node_id": None}
    for event in [{"Ok": "Handled"}, {"CastsChanged": {"casts": []}}, {"CastStartedOrChanged": {"cast": wayvnc}},
                  {"CastStartedOrChanged": {"cast": {**wayvnc, "stream_id": 2, "kind": "PipeWire", "pid": None}}}]:
        backend_linux.niri_update(casts, event)
    assert backend_linux.wm_screens(casts, {}, set()) == {("screen", "Screencopy", 3125)}  # PipeWire's: from the graph
    backend_linux.niri_update(casts, {"CastStopped": {"stream_id": 1}})
    assert backend_linux.wm_screens(casts, {}, set()) == set()
    with tempfile.TemporaryDirectory() as d:  # wlr-screencopy's code, in a program or a library
        for name, data in (("grim", b"\0zwlr_screencopy_manager_v1\0"), ("foot", b"\0wl_shm\0"), ("empty", b"")):
            Path(d, name).write_bytes(data)
        assert backend_linux.carries(Path(d, "grim")) and not backend_linux.carries(Path(d, "foot"))
        assert not backend_linux.carries(Path(d, "empty")) and not backend_linux.carries(Path(d, "gone"))
    tcp = {"10": "0A", "20": "0A", "21": "01", "30": "01"}  # wayvnc waiting, wayvnc serving, a client
    assert backend_linux.serving(set(), tcp) and backend_linux.serving({"30"}, tcp)
    assert not backend_linux.serving({"10", "99"}, tcp) and backend_linux.serving({"20", "21"}, tcp)
    shares = {}  # Hyprland 0.57's event socket, as grim, wf-recorder and wayvnc showed it
    for line in ["screencast>>1,monitor", "screencastv2>>1,monitor,Virtual-1", "screencastv2>>1,region,Virtual-1",
                 "screencastv2>>1,region,Virtual-1", "screencastv2>>0,region,Virtual-1", "workspace>>2"]:
        backend_linux.hypr_update(shares, line)
    assert shares == {("monitor", "Virtual-1"): 1, ("region", "Virtual-1"): 1}
    assert backend_linux.wm_screens({}, shares, set()) == {("screen", "Screencopy", 0)}  # Hyprland names no program
    assert backend_linux.wm_screens({}, shares, {("screen", "Screen capture", 4321)}) == set()  # the portal's
    for line in ["screencastv2>>0,monitor,Virtual-1", "screencastv2>>0,region,Virtual-1", "screencastv2>>0,window,x"]:
        backend_linux.hypr_update(shares, line)
    assert shares == {}  # the last stop belongs to a session opened before we listened
    objs = {}  # pw-dump --monitor: the whole graph, then what changed or went away
    backend_linux.graph_update(objs, [*dump[:4], {"id": 40, "type": "PipeWire:Interface:Metadata", "metadata": []}])
    backend_linux.graph_update(objs, [link(80, 50, 60, "paused"), {"id": 70, "info": None}])
    assert sorted(objs) == [40, 50, 60, 80] and objs[80]["info"]["state"] == "paused"  # metadata has no info: kept
    with tempfile.TemporaryDirectory() as asound:  # /proc/asound, as with arecord -D hw:Loopback recording
        for pcm, text in [("pcm0c/sub0/status", "state: RUNNING\nowner_pid   : 2192\ntrigger_time: 125.9\n"),
                          ("pcm0c/info", "card: 0\nid: Loopback PCM\nname: Loopback PCM\n"),
                          ("pcm1c/sub0/status", "state: RUNNING\nowner_pid   : 1224\n"),  # PipeWire, for its clients
                          ("pcm2c/sub0/status", "closed\n")]:
            Path(asound, "card0", pcm).parent.mkdir(parents=True, exist_ok=True)
            Path(asound, "card0", pcm).write_text(text)
        assert backend_linux.alsa_streams(Path(asound), {2192: "arecord", 1224: "pipewire"}.get) \
            == {("microphone", "Loopback PCM", 2192)}
    mask, area, me = 0x1FFFFF, 1920 * 1080, 0x400000  # X11: client 0x400000 reads; root is 0x1d7
    get = lambda drawable, w, h, order="=": struct.pack(order + "BBHIhhHHI", 73, 2, 5, drawable, 0, 0, w, h, 0xFFFFFFFF)
    shm = lambda drawable, w, h: struct.pack("=BBHIhhHHIB3xII", 130, 4, 8, drawable, 0, 0, w, h, 0xFFFFFFFF, 2, 9, 0)
    copy = lambda src, w, h: struct.pack("=BxHIIIhhhhHH", 62, 7, src, me + 5, me + 6, 0, 0, 0, 0, w, h)
    capture = lambda data, swapped=False: backend_linux.x11_capture(data, me, mask, area, 130, swapped)
    assert capture(get(0x1D7, 1920, 1080)) and capture(shm(0x1D7, 1920, 1080)) and capture(copy(0x1D7, 1920, 1080))
    assert capture(get(0x600003, 1000, 600))  # another program's window, more than a quarter of the screen
    assert not capture(get(0x1D7, 16, 16))  # a colour picker's few pixels
    assert not capture(get(me + 5, 1920, 1080))  # its own window
    assert not capture(copy(0x600003, 1920, 1080))  # CopyArea counts only from the root window
    assert not backend_linux.x11_capture(shm(0x1D7, 1920, 1080), me, mask, area, None)  # no MIT-SHM on this server
    assert capture(get(0x1D7, 1920, 1080, "<" if sys.byteorder == "big" else ">"), swapped=True)
    seen = {me: (10.0, 4321), 0x600000: (11.5, os.getpid()), 0x800000: (7.0, 55)}  # (last read, PID)
    assert backend_linux.x11_readers(seen, 11.9) == {("screen", "X11", 4321)}  # not this very process, nor 55
    assert backend_linux.x11_readers(seen, 12.5) == set()  # 2 seconds after the last read
    assert backend.program(os.getpid()) != f"PID {os.getpid()}"
    if sys.platform == "win32":  # a GDI read: the Type our own read logged; seen for GDI_SECONDS after the latest
        assert backend.gdi_read(0x80000007, 0x80000007) and not backend.gdi_read(0x80000007, None)
        assert not backend.gdi_read(0x7, 0x80000007)
        assert backend.gdi_readers({1: 100.0, 2: 90.0}, 100.0 + backend.GDI_SECONDS - 0.5) == {1}
        assert isinstance(backend.in_group(backend.PERF_LOG_USERS), bool) and backend.user_sid().startswith("S-1-5-")
        member, added, refused, admin = (gdi_state(*a) for a in ((True, False, None, None), (False, False, 0, None),
                                                                    (False, False, 1223, None), (False, True, None, None)))
        assert "In the group" in member[0] and not member[2] and "Added" in added[0] and not added[2]
        assert refused[2] and refused[1].startswith("You refused") and "runs as administrator" in admin[1] and admin[2]
        assert gdi_state(True, False, None, "refused (error 8)")[1] == "refused (error 8)"  # the session's own error
        # a filter records when one of its pin factories sends data out (2) to a client (1, 3) with an instance open
        assert backend.capture_pin_open([(1, 1, 1), (2, 3, 1)]) and backend.capture_pin_open([(2, 1, 1)])
        assert not backend.capture_pin_open([(2, 1, 0), (1, 1, 1), (2, 4, 1)])  # none open; data in; a bridge (4)
        # a virtual camera's queue: the program holding it read-only reads the camera, the one that made it feeds it
        import subprocess
        name, child = f"OnAirSelftest{os.getpid()}", (
            "import ctypes, os, sys; k = ctypes.windll.kernel32; ok = (k.CreateFileMappingW(ctypes.c_void_p(-1), None, "
            "4, 0, 4096, sys.argv[2]) if sys.argv[1] == 'feed' else k.OpenFileMappingW(4, False, sys.argv[2])); "
            "print(os.getpid() if ok else 0, flush=True); sys.stdin.read()")  # its own pid (uv's python may be a launcher)
        children = []
        try:
            for role in ("feed", "read"):  # each ends when its input closes
                children.append(subprocess.Popen([sys.executable, "-c", child, role, name], stdin=subprocess.PIPE,
                                                 stdout=subprocess.PIPE, text=True))
            fed, read = (int(p.stdout.readline()) for p in children)
            assert fed and read and backend._vcam_scan({}, "\\BaseNamedObjects\\" + name) == {read}
        finally:
            for p in children:
                p.stdin.close()
                p.wait(5)
        import ctypes

        def record(event, pid, tid, reason, provider=backend.DXGKRNL):  # an EVENT_RECORD built in memory, and its data
            data, rec = ctypes.c_ulong(reason), ctypes.create_string_buffer(112)
            struct.pack_into("<IIQ16sH", rec, 8, tid, pid, 123, bytes(provider), event)  # EventHeader
            struct.pack_into("<HxxxxxxxxQ", rec, 86, 4, ctypes.addressof(data))  # UserDataLength, UserData
            backend._on_event(ctypes.addressof(rec))
        backend.COPY_REASON, backend._copy["thread"] = 0x18, 7
        record(103, 4242, 1, 0x18)  # another program copies a window: listed
        record(103, 4343, 1, 0x40)  # another Reason, or event 103 of another provider: not
        record(103, 4444, 1, 0x18, backend.WIN32K)
        record(103, os.getpid(), 7, 0x18)  # our own read while learning: its Reason and time stamp kept, not listed
        assert backend.gdi_readers(backend.COPIES, time.monotonic()) == {(4242, 1)}
        assert backend._copy["seen"] == [(123, 0x18)]
        backend.COPIES.clear(), backend._copy.update(thread=None, seen=[])
        backend.COPY_REASON = None  # start() learns it
        import threading  # copies by a thread owning a visible window (cloaked: never on the screen) are not listed

        def thread(made, done, window):
            if window:
                hwnd = backend.user32.CreateWindowExW(0x08000080, "STATIC", None, 0x80000000, 0, 0, 8, 8, None, None,
                                                      None, None)
                backend.dwmapi.DwmSetWindowAttribute(hwnd, 13, ctypes.byref(ctypes.c_int(1)), 4)  # DWMWA_CLOAK
                backend.user32.ShowWindow(hwnd, 4)
            made.set()
            done.wait(10)
            if window:
                backend.user32.DestroyWindow(hwnd)
        made, done = [threading.Event(), threading.Event()], threading.Event()
        workers = [threading.Thread(target=thread, args=(m, done, w)) for m, w in zip(made, (True, False))]
        try:
            for w, m in zip(workers, made):
                w.start()
                assert m.wait(10)
            now = time.monotonic()
            copies = {(1, workers[0].native_id): now, (2, workers[1].native_id): now}
            assert backend.window_copiers(copies, now) == {2}
        finally:
            done.set()
            for w in workers:
                w.join(10)
        assert backend.window_copiers(copies, now + 1) == {2}  # its window closed, its last copies still listed
        assert backend.window_copiers(copies, now + backend.GDI_SECONDS) == set() and not backend._owners
    first, mic, read = {}, ("microphone", "Mic", 1), ("screen", "GDI", 2)
    assert steady(first, {mic, read}, 10.0, 3) == {mic}  # a screen read counts only once it keeps going...
    assert steady(first, {mic, read}, 12.9, 3) == {mic}
    assert steady(first, {mic, read}, 13.0, 3) == {mic, read}  # ...for 3 seconds in a row
    assert steady(first, {mic}, 14.0, 3) == {mic} and not first  # it stopped: the count starts again
    assert steady(first, {read}, 15.0, 0) == {read}  # 0: from the first read
    app = QApplication.instance() or QApplication([])
    five = datetime.timedelta(minutes=5)
    assert alarm_due(None, True, t0, 5) == (False, t0 + five)  # the first one after N minutes
    assert alarm_due(t0 + five, True, t1 - datetime.timedelta(seconds=1), 5) == (False, t0 + five)
    assert alarm_due(t0 + five, True, t1, 5) == (True, t1 + five)
    assert alarm_due(t0 + five, False, t1, 5) == (False, None)  # nothing in use, or the alarm off
    with wave.open(str(alarm_sound())) as f:
        assert f.getnframes() == round(1.2 * f.getframerate())
    custom = {**DEFAULTS, "ask_after_minutes": 25, "answer_minutes": 3, "snooze_minutes": 90, "frame": False, "frame_px": 12, "frame_pulse": False,
              "alarm": True, "alarm_minutes": 3, "screen_read_seconds": 0, "close_when": "lock",
              "frame_colours": {**COLOURS, "CAM": "#00ff00"}, "note": False,
              "scans": {**DEFAULTS["scans"], (first := next(iter(backend.SCANS))): {"on": False, "seconds": 7.5}}}
    for settings in (DEFAULTS, custom):  # the settings window gives back what it was given
        assert {**settings, **SettingsDialog(settings).values()} == settings
    for when in (None, "screensaver", "lock", "both"):  # the two check boxes give back each value
        assert SettingsDialog({**DEFAULTS, "close_when": when}).values()["close_when"] == when
    apply_scans({first: {"on": False, "seconds": 0}})  # handed to the backend, half a second at least
    assert backend.SCANS[first]["on"] is False and backend.SCANS[first]["seconds"] == 0.5
    apply_scans(DEFAULTS["scans"])
    assert {key: {"on": scan["on"], "seconds": scan["seconds"]} for key, scan in backend.SCANS.items()} == DEFAULTS["scans"]
    for b in {backend, backend_linux}:  # a read on a timer: kept until its pause has passed; nothing while it is off
        calls, read = [], lambda: calls.append(1) or {("microphone", "Mic", 1)}
        b.SCANS["test"] = {"on": True, "seconds": 60}
        assert b._every("test", read) == b._every("test", read) == {("microphone", "Mic", 1)} and len(calls) == 1
        b.SCANS["test"]["on"] = False
        assert b._every("test", read) == set() and len(calls) == 1
        b.SCANS["test"]["on"] = True
        assert b._every("test", read) and len(calls) == 2  # read at once when it is switched back on
        del b.SCANS["test"]
    seen = []
    dialog = SettingsDialog(DEFAULTS, seen.append)
    assert not dialog.minutes.parentWidget().isEnabled()  # the question is off by default
    dialog.ask.click()  # a switch saves at once and enables the rows that depend on it
    assert seen[-1]["ask_after_minutes"] == 15 and dialog.minutes.parentWidget().isEnabled()
    dialog.ask.click()
    assert seen[-1]["ask_after_minutes"] is None and not dialog.minutes.parentWidget().isEnabled()
    light, closed, shown = Light.__new__(Light), [], []  # the question's answers, without a tray or settings file
    light.settings, light.question, light.snooze = {**DEFAULTS, "ask_after_minutes": 15}, None, None
    light.away, light.closed_at = set(), -math.inf
    light.tray = type("Tray", (), {"showMessage": lambda self, *words: shown.append(words)})()
    light.open = {("webcam", "Cam", 4321): (t0, "C:/Apps/Teams.exe"), ("microphone", "Mic", 4321): (t0, "C:/Apps/Teams.exe"),
                  ("screen", "GDI", os.getpid()): (t0, "python.exe")}
    using = (("Teams.exe", ("microphone", "webcam")),)
    close_program, backend.close_program = backend.close_program, lambda pid: closed.append(pid)
    away = backend.away
    try:
        light.ask(15, t0, using)
        question = light.question
        assert "Teams.exe: Microphone, Webcam" in question.using.text() and "5:00" in question.countdown.text()
        question.reject()  # Esc is not an answer
        assert light.question is question and not closed
        [later] = [b for b in question.findChildren(QPushButton) if b.text() == "Ask again in 60 minutes"]
        later.click()
        assert light.question is None and light.snooze == 60 and not closed  # "Ask again": nothing closed
        light.ask(60, t0, using)
        assert light.snooze is None  # one question waits Z minutes, the next ones X again
        light.answer("no")
        assert closed == [4321] and "Teams.exe closed." in shown[-1][1]  # once per program, never the light itself
        assert light.closed_at > time.monotonic() - 5  # the next question waits for a new absence
        light.ask(15, t0, using)
        light.answer("yes")
        assert closed == [4321] and light.question is None
        states, backend.away = set(), lambda: set(states)  # the screensaver and the lock, as the backend reports them
        light.settings["close_when"] = "lock"
        states.add("screensaver")
        light.close_if_away({"webcam"})
        assert closed == [4321]  # the screensaver, but only the lock was asked for
        states.add("lock")
        light.ask(15, t0, using)
        light.close_if_away({"webcam"})
        assert closed == [4321] * 2 and light.question is None  # locked: closed at once, the question gone
        light.close_if_away({"webcam"})
        assert closed == [4321] * 2  # once per lock
        light.close_if_away(set())  # nothing in use: forgotten, so a program started while locked is closed
        light.settings["close_when"] = "both"
        states.discard("lock")
        light.close_if_away({"webcam"})
        assert closed == [4321] * 3  # either: the screensaver is on
    finally:
        backend.close_program, backend.away = close_program, away
    about = AboutDialog()  # the license's full text comes from the LICENSE file next to the script
    assert about.license_text.toPlainText().startswith("MIT License") and not logo(96).isNull()
    if (svg := Path(__file__).parent / "docs" / "logo.svg").exists():  # the README's logo is the windows' icon
        assert svg.read_text(encoding="utf-8") == LOGO_SVG
    about.deleteLater()
    a, b = socket.socketpair()  # Wayland: the globals a compositor announces, and the idle request we send
    with a, b:
        b.sendall(backend_linux._wl(2, 0, 1, "wl_compositor", 6) + backend_linux._wl(2, 0, 7, "wl_seat", 9)
                  + backend_linux._wl(2, 0, 12, "ext_idle_notifier_v1", 2))
        b.shutdown(socket.SHUT_WR)
        told = [(obj, op, backend_linux._wl_string(args, 4)[0]) for obj, op, args in backend_linux._wl_events(a)]
    assert told == [(2, 0, "wl_compositor"), (2, 0, "wl_seat"), (2, 0, "ext_idle_notifier_v1")]
    assert backend_linux._wl_idle_requests({"wl_seat": (7, 9), "ext_idle_notifier_v1": (12, 1)}) is None  # inhibitors count
    asked = backend_linux._wl_idle_requests({"wl_seat": (7, 9), "ext_idle_notifier_v1": (12, 2)})
    assert asked.endswith(struct.pack("=5I", 5, 20 << 16 | 2, 6, 10000, 4))  # get_input_idle_notification(6, 10 s, seat 4)
    top, bottom, left, right = layer_shell.edges(16)  # the frame's layer surfaces: no corner covered twice
    assert top[:3] == (1 | 4 | 8, 0, 16) and bottom[0] == 2 | 4 | 8 and left[1:] == (16, 0, 16, 0, 16, 0)
    assert right[0] == 8 | 1 | 2 and layer_shell.pixel((255, 128, 0), 0.5) == bytes([0, 64, 128, 128])  # BGRA, premultiplied
    assert x_answers("remote:0")  # another host: not checked
    assert sys.platform != "win32" or backend.idle_seconds() >= 0
    reader = threading.Thread(target=poll, daemon=True)  # as in the light: a thread of its own
    reader.start()
    time.sleep(2)
    assert SNAPSHOT["error"] is None, SNAPSHOT["error"]
    print(f"selftest ok; in use now: {set(SNAPSHOT['sessions']) or 'nothing'}")
    if warning := getattr(backend, "WARNING", None):
        print(warning)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
        sys.exit()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)  # closing the settings must not end the light
    app.setWindowIcon(logo())
    DIR.mkdir(parents=True, exist_ok=True)
    if (old := DIR.with_name("cam_mic_tray")).is_dir():  # the name until 2026-12-05: its files move here, over
        for f in old.iterdir():                          # the defaults a selftest may have written first
            try:
                f.replace(LOG if f.name == "cam_mic_log.csv" else DIR / f.name)
            except OSError:  # an old light still running: what it holds stays there
                pass
        try:
            old.rmdir()
        except OSError:
            pass
    lock = QLockFile(str(DIR / "instance.lock"))
    if not lock.tryLock(0):  # one light, one log writer
        sys.exit()
    sys.excepthook = lambda *exc: error("".join(traceback.format_exception(*exc)))  # pythonw has no console
    threading.Thread(target=poll, daemon=True).start()
    light = Light(app)
    sys.exit(app.exec())
