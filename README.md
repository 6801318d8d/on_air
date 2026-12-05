<img src="docs/logo.svg" width="128" alt="">

# On Air

A taskbar light that tells you, in a way you cannot miss, when a program is using your
microphone or your webcam, or sharing your screen. It logs every session and, if you want,
asks when you have been away for a while whether you still need them.

Windows 11 and Linux (KDE Plasma, GNOME, sway, labwc, river, niri, Hyprland, X11). One Python
script, run with [uv](https://docs.astral.sh/uv/): no installer, no administrator rights.

![A monitor during a video call: a magenta frame around the screen and, at the top, the message "In use", then a microphone icon and chrome.exe, then the microphone, webcam and screen icons and ms-teams.exe](docs/screenshot.jpg)

## What it does

- **Tray light**, always on the taskbar (on Windows not hidden behind the overflow arrow): a
  grey dot when nothing is in use; a blinking square with a screen, a camera or a microphone
  when something is (hover it to see every device and program); a magenta `!` when the devices
  cannot be read (the error is in `errors.log`).
- **Frame around every monitor**, slowly pulsing: red for the microphone, blue for the webcam,
  orange for screen sharing, magenta for several at once.
- **Message at the top of each screen**: "In use", then each program after the icons of the
  devices it uses.
- **Log**: one row per session in `on_air_log.csv`.
- **Alarm** (off by default): a short sound every few minutes while something is in use.
- **When you are away** (off by default): a question after some minutes without input, or the
  programs closed when the screensaver starts or the screen locks, below.

Clicks pass through the frame and the message. A left click on the icon opens the settings, in
three tabs: While in use (frame, message, colours, alarm), When you are away (question, closing)
and Detection (screen reads, reads on a timer). They apply as you change them. The menu has
Settings, "Close programs in use", Open log, About (logo, version, license) and Quit.

Some of the ways the light sees a device are reads repeated on a timer, not notices from the
system. The settings' Detection tab lists them under "Reads on a timer", each with a switch and the
pause between two reads (the defaults are under [How it works](#how-it-works)). A longer pause
spares the processor, but a program shows up later; a read switched off finds nothing.

### When you are away

When the mouse and the keyboard have not been used for X minutes (15 offered) while the
microphone, the webcam or screen sharing is in use, a window on top of the others lists each
program and what it uses, and asks whether you still need them, with a countdown of Y minutes
(default 5). Nothing is turned off while it waits, and it does not take the keyboard, so a key
typed elsewhere cannot answer it.

- **Yes, I still need them**: nothing happens. The next question comes after another X minutes
  without input.
- **Ask again in Z minutes** (default 60): the next question waits for Z minutes without input
  instead of X, for a long call you only listen to.
- **No, close them**, or no answer before the countdown ends: those programs are closed, once.
  The menu entry "Close programs in use" does the same at any
  moment. After a close, the next question waits for a new absence: the mouse or the keyboard
  used, then X minutes without.

It is off by default: a call listened to for a long time without touching anything would be
closed if nobody saw the window. Where the desktop cannot tell how long you have been away, the
settings say so and the question never comes.

**Close them without asking** has two check boxes, "When the screensaver starts" and "When the
screen locks", both off by default. With one ticked, that event closes at once the programs then
using the microphone, the webcam or the screen, as "No" does, and a question already waiting goes
away. Each start or lock closes once. On Windows the screensaver counts only if one is chosen in
Windows' settings. On Linux the screensaver is GNOME's or KDE's (on either, it comes on when the screen blanks or
locks) or X11's, and the lock is the one GNOME and KDE report to logind, or a screen locker
running (swaylock, hyprlock, gtklock, waylock, i3lock, slock, xsecurelock, physlock); Linux
checks every 5 seconds.

## What it sees

✅ seen, ❌ not seen, ❓ not tested. How each is read: [How it works](#how-it-works).

| | Microphone | Webcam | Screen sharing |
| --- | --- | --- | --- |
| **Windows 11** | ✅ any program recording through Windows' audio engine (WASAPI, shared or exclusive, and the APIs built on it: DirectShow, Media Foundation, WinMM), ASIO drivers built on it included (FlexASIO)<br>✅ kernel streaming (WDM-KS), which bypasses the audio engine: PortAudio's WDM-KS, ASIO4ALL; not a program run as administrator or by another user<br>❓ the ASIO drivers of audio interfaces (Focusrite, RME, Steinberg) | ✅ any program using a camera through Media Foundation or DirectShow (USB cameras, and Windows 11's own virtual cameras, named as the program reading them)<br>❌ a program reading a DirectShow virtual camera (OBS's): the light shows the program that feeds it, while that reads a real camera<br>❓ infrared cameras, vendor drivers | ✅ Windows.Graphics.Capture<br>✅ Desktop Duplication (DXGI)<br>✅ GDI reads of the screen (BitBlt, PrintWindow) and GDI copies of one window's image (OBS's Window Capture, BitBlt method), with the account in Performance Log Users, or the light run as administrator; ❌ otherwise<br>❌ GDI copies of windows that GDI cannot read (VS Code and other Chromium or Electron apps), which come out black<br>✅ a capture by a program run as administrator or by another user, without its name |
| **Linux, Wayland** | ✅ through PipeWire<br>✅ through PulseAudio<br>✅ straight from the sound card (ALSA)<br>(level meters do not count) | ✅ `/dev/video*` opened directly<br>✅ through PipeWire (the camera portal: Flatpak apps) | ✅ through PipeWire, on any desktop: the portal's screen casts (browsers, OBS, video calls)<br>✅ wlr-screencopy (`grim`, `wf-recorder`, `wayvnc`, `wl-mirror`) on sway, labwc, river, niri and Hyprland: a program that carries its code counts while it runs, also when it captures through the newer ext-image-copy-capture (as `grim`, `wayvnc` and `wl-mirror` do where the desktop offers it)<br>✅ a program that captures only through ext-image-copy-capture, on Hyprland: without its name, and only while the screen changes<br>❌ the same on sway, labwc and river (niri does not offer ext-image-copy-capture) |
| **Linux, X11** | as on Wayland | as on Wayland | ✅ GetImage, MIT-SHM and CopyArea of a quarter of the screen or more<br>❌ Composite or OpenGL capture (OBS's window capture), a browser sharing one window<br>❌ an X server without the RECORD extension |
| **macOS** | ❌ not supported | ❌ not supported | ❌ not supported |

Screen reads (GDI, GDI window copies, X11, screencopy) count once they last 3 seconds, so a single screenshot does
not light the tray (setting "Screen reads count after").

### Programs tested

| System | Seen | Not counted, as intended |
| --- | --- | --- |
| Windows 11 (build 26300) | Microsoft Teams (microphone, webcam, screen); Chrome 158 and Edge 158 sharing the screen or a window, as Meet, Discord and Zoom do in a browser (Chrome's share picker reads the screen for its thumbnails, so the light comes on as soon as it opens); Firefox 159; OBS 33's Display Capture and Window Capture (Windows 10 method); ffmpeg's `dshow`, `gfxcapture`, `ddagrab` and `gdigrab`; .NET's `CopyFromScreen`; Zoom Workplace 7.1.9 (microphone, webcam); AnyDesk 9.8.5 not installed, an incoming session; FlexASIO 1.10b (WASAPI, shared and exclusive); OBS 33 with its virtual camera, as the program reading the real camera; a Windows 11 virtual camera (VCamSample 1.0, `MFCreateVirtualCamera`) read through Media Foundation and by ffmpeg through DirectShow; a test program copying a window with GDI (`GetDC` or `GetWindowDC`, then `BitBlt`, as OBS's Window Capture with the BitBlt method); PortAudio's WDM-KS recording from a USB microphone and from Intel's microphone array; ASIO4ALL 2.22 recording from a USB microphone | Thunderbird and Firefox reading the screen once when they open a page; a playback through WDM-KS; the outputs ASIO4ALL runs during a recording; a WDM-KS stream opened but not started |
| Fedora 45, KDE Plasma 6.8.4 and GNOME 51 (Wayland) | `parecord`, `pw-record`, `arecord` straight from a sound card, a program recording from EasyEffects' microphone; `ffmpeg` and a GStreamer program on a webcam; GNOME Snapshot from Flathub; a screen cast through the portal | level meters (pavucontrol, GNOME's sound settings), paused recordings, Plasma's taskbar thumbnails |
| Fedora 45, sway 1.12, labwc 0.20.2, river 0.5.1, niri 26.04, Hyprland 0.57 | `wayvnc` with a VNC client connected, `wf-recorder`, `wl-mirror` (not on niri); on Hyprland, a test program that captures only through ext-image-copy-capture | `wayvnc` with no client, `grim` (one screenshot), a terminal |
| Xvfb | `xwd`, ImageMagick's `import`, `ffmpeg -f x11grab` | |

Not seen: on sway, labwc and river, a test program that captures only through ext-image-copy-capture; ffmpeg reading OBS's virtual camera. Not tested yet: the ASIO drivers of audio interfaces, FlexASIO's WDM-KS backend (it did not open the microphone
here), OBS's Window Capture with the BitBlt method itself, TeamViewer, Discord's
desktop app, screen sharing in Zoom's desktop app, and an installed AnyDesk, which runs as a
Windows service. The Linux tests ran in a virtual machine, with a virtual microphone and sound
card (`snd-aloop`) and the kernel's virtual webcam (`vivid`); X11 only on Xvfb, since Fedora 45
has no X11 session.

## What it cannot see

Some captures leave nothing a normal user can read: no service starts, no event is logged, no
device is opened. **While they run, the light stays grey.**

- **Windows, GDI**: copies of the screen made with GDI (`ffmpeg -f gdigrab`, .NET's
  `CopyFromScreen`) are seen only through Windows' event traces, which need your account in the
  "Performance Log Users" group, or the light run as administrator. The settings show whether
  your account is in the group, and "Join the group" adds it after one administrator prompt;
  then sign out and in again. Copies of one window's image (OBS's Window Capture, BitBlt method)
  are seen the same way, through the graphics kernel's events.
- **Windows, other accounts**: a capture by a program run as administrator or by another user
  is seen as "unknown program", which cannot be closed.
- **Windows, kernel streaming and virtual cameras**: a recording through kernel streaming
  (WDM-KS: PortAudio's WDM-KS, ASIO4ALL) bypasses the audio engine, so the light looks for the
  handles the program holds on the sound card's driver, which it cannot read in a program run as
  administrator or by another user. The ASIO drivers of audio interfaces may reach their
  hardware another way, and are not tested. A program reading a DirectShow virtual camera, such
  as OBS's, is not seen; the program feeding the virtual camera is, while it reads a real camera.
- **Linux, Wayland**: niri reports captures that bypass PipeWire (it offers only
  wlr-screencopy). Hyprland reports them for both protocols, but without the program and only
  while frames are copied, so a capture of a still screen may not count. sway, labwc and river
  report them to no one. So the light looks for the programs that carry wlr-screencopy's code:
  such a program counts while it runs, whichever protocol it captures through, even when it is
  not capturing (`swaylock-effects --screenshots`, OBS with `wlrobs`), and a VNC server counts
  only while a client is connected. A program that carries only the newer
  ext-image-copy-capture's code is not seen on sway, labwc and river, since many programs that
  never capture carry that code too (alacritty, xwayland-satellite). None of the capture
  programs tested is such a program.
- **Linux, X11**: only reads of at least a quarter of the screen, and only with the RECORD
  extension.
- Windows' yellow capture border appears only if the capturing program asks for it (ffmpeg does
  not), so it is no substitute.

## Why another one

- Most Windows tools of this kind read the registry's
  `CapabilityAccessManager\ConsentStore\{microphone,webcam}` keys. Since the cumulative updates
  of October 2026, Windows no longer updates them on more and more PCs (builds 26200 and 26300;
  see [thewh1teagle/vibe#1701](https://github.com/thewh1teagle/vibe/issues/1701) and
  [HASS.Agent.NET10#94](https://github.com/v1k70rk4/HASS.Agent.NET10/pull/94)), and there those
  tools see nothing. This one asks the audio engine and Media Foundation directly.
- Windows' own indicator is a small icon, and on some PCs it shows nothing for the webcam. KDE
  Plasma's camera indicator misses programs that open `/dev/video*` directly
  ([KDE bug 482614](https://bugs.kde.org/show_bug.cgi?id=482614)).
- None of the tools we found keeps a session log or asks when you are away, on both Windows and
  Linux.

## Requirements

- [uv](https://docs.astral.sh/uv/getting-started/installation/), which installs Python and the
  dependencies (PySide6; pycaw and comtypes on Windows, python-xlib on Linux) at the first run.
- Windows 11, or Linux with PipeWire or PulseAudio and a tray that shows StatusNotifierItem
  icons: KDE Plasma has one; GNOME only with the AppIndicator extension (on Fedora
  `sudo dnf install gnome-shell-extension-appindicator`, then
  `gnome-extensions enable appindicatorsupport@rgcjonas.gmail.com`). Without a tray, the
  frame, the message and the question still work, but there is no icon and no menu.
- On Fedora: `sudo dnf install pulseaudio-utils pipewire-utils xcb-util-cursor` (`pactl`,
  `pw-dump`, `pw-play`, and a library that Qt's X11 backend needs).

## Run

    uv run --script on_air.py

On Windows, without a console window:

    uvw run -q --gui-script on_air.py

Self-test (checks the logic and reads the devices once):

    uv run --script on_air.py --selftest

## Start at login

- **Windows**: press Win+R, type `shell:startup`, and create there a shortcut with target
  `uvw.exe run -q --gui-script "C:\path\to\on_air\on_air.py"` (`uvw.exe` is next
  to `uv.exe`, usually in `%USERPROFILE%\.local\bin`).
- **Linux**: create `~/.config/autostart/on_air.desktop`:

      [Desktop Entry]
      Type=Application
      Name=On Air
      Exec=uv run --script /path/to/on_air/on_air.py

## Files

In `%LOCALAPPDATA%\on_air` on Windows, in `~/.local/state/on_air` on Linux:

| File | Content |
| --- | --- |
| `on_air_log.csv` | one row per session: `start`, `stop`, `seconds`, `type` (Microphone, Webcam or Screen), `device`, `program` |
| `settings.json` | the settings |
| `errors.log` | errors, with their traceback |
| `alarm.wav` | the alarm's sound, written at the first use; replace it with another WAV file to change it |

## How it works

| | Windows (`backend_windows.py`) | Linux (`backend_linux.py`) |
| --- | --- | --- |
| microphone | <ul><li>**audio engine**: WASAPI audio sessions in the Active state on every capture device</li><li>**kernel streaming**, every 2 seconds by default: the handles of your processes on the device of an audio capture filter (`NtQueryInformationProcess`, `DuplicateHandle`); a process records when one of them is a pin in the RUN state (`KSPROPERTY_CONNECTION_STATE`) and its own handle on the filter shows a capture pin open (`KSPROPERTY_PIN_DATAFLOW`, `KSPROPERTY_PIN_CINSTANCES`)</li></ul> | <ul><li>**PipeWire** (`pw-dump`): the clients with an active link from a microphone node (`Audio/Source`, or `Audio/Source/Virtual` as EasyEffects' microphone). Level meters (`stream.monitor`), paused streams, PipeWire's own loopbacks and a virtual microphone's own chain do not count</li><li>**ALSA**, past the sound server: the capture devices in the `RUNNING` state and their owner (`/proc/asound/card*/pcm*c/sub*/status`)</li><li>**PulseAudio, or without `pw-dump`**: the recording streams (`pactl -f json list source-outputs`); level meters go by the volume control's name, as in GNOME Shell and plasma-pa</li></ul> |
| webcam | Media Foundation's sensor activity monitor (`MFCreateSensorActivityMonitor`) | <ul><li>processes holding a camera's `/dev/video*` open (`/proc/<pid>/fd`), looked for when inotify reports a device opened or closed, and every 30 seconds by default</li><li>the clients with an active link from a camera node (`Video/Source`) in PipeWire: Flatpak apps, through the camera portal</li></ul> |
| screen | <ul><li>**Windows.Graphics.Capture**: the per-user service `CaptureService_<id>` runs while any capture does; the program is the one with a thread started in `GraphicsCapture.dll`</li><li>**Desktop Duplication**: the graphics kernel's list of the processes duplicating each monitor (`D3DKMTEscape`, `D3DKMT_ESCAPE_OUTPUTDUPL_SNAPSHOT`, an idea taken from [ScreenLight](https://github.com/Zephkek/ScreenLight))</li><li>**GDI**: the events of Windows' Win32k provider for each read of the screen, received through a real-time ETW session</li><li>**GDI copies of one window**: the graphics kernel's events (DxgKrnl, event 103) logged by each copy, told apart by the reason that the light's own copy of a hidden window of its own logs when it starts, in the same ETW session</li></ul> | <ul><li>**Wayland, any desktop**: the clients with an active link from a video stream published in PipeWire (`Stream/Output/Video`: the screen casts of KWin, Mutter and the wlroots portal). A program connected through the portal is named by the PID it gives itself or, in a Flatpak sandbox, by its app id. Previews (Plasma's taskbar thumbnails, the share dialog) do not count</li><li>**niri and Hyprland**: their event sockets report the captures that bypass PipeWire: niri's wlr-screencopy captures with the program's PID; Hyprland's wlr-screencopy and ext-image-copy-capture captures, one report per frame copied</li><li>**wlr-screencopy, on the other wlroots desktops**: your processes whose program or libraries carry the interface name `zwlr_screencopy_manager_v1` or `zwlr_export_dmabuf_manager_v1`, apart from the compositor and the portal; a VNC server only while a TCP connection is established</li><li>**X11**: the requests that read the screen (GetImage, ShmGetImage, CopyArea from the root window), copied to the light by the RECORD extension, with their process from X-Resource</li></ul> |
| time without input | `GetLastInputInfo` | GNOME: Mutter's `org.gnome.Mutter.IdleMonitor.GetIdletime` over D-Bus. Other Wayland desktops: the Wayland protocol ext-idle-notify-v1, version 2, which counts only input and not the idle inhibitors that video calls hold. X11: the MIT-SCREEN-SAVER extension |
| screensaver and lock | `SystemParametersInfo(SPI_GETSCREENSAVERRUNNING)`; the session's lock flag (`WTSQuerySessionInformation`, `WTSSessionInfoEx`) | <ul><li>**lock**: logind's `LockedHint` of the session over D-Bus (GNOME and KDE set it), or a screen locker among this user's processes (sway and the other wlroots desktops, Hyprland, niri)</li><li>**screensaver**: `org.gnome.ScreenSaver.GetActive` on GNOME, `org.freedesktop.ScreenSaver.GetActive` elsewhere (KDE), and the MIT-SCREEN-SAVER state on X11</li></ul> |
| frame and message | Qt windows, always on top and transparent to input | <ul><li>**Wayland with layer-shell** (sway, labwc, river, niri, Hyprland, KDE Plasma): surfaces of the wlr-layer-shell protocol on the overlay layer, drawn by a small client of its own on the Wayland socket (`layer_shell.py`), anchored to each monitor's work area, with an empty input region so clicks pass; Qt draws the message into an image, and the pulse rewrites the edges' transparency</li><li>**GNOME and X11**: Qt windows, through XWayland on GNOME</li></ul> |
| closing a program | `TerminateProcess` | SIGTERM |

The devices are read twice a second, in a thread of their own; PipeWire's graph is kept up to
date by `pw-dump --monitor`, which prints only what changes. The interface is Qt (PySide6).

The reads repeated on a timer, with their default pause, which the settings change or switch
off:

| | Windows | Linux |
| --- | --- | --- |
| microphone | audio engine sessions, 0.5 s; kernel streaming, 2 s | ALSA, 0.5 s; PulseAudio (`pactl`), 0.5 s |
| webcam | | the processes' open files, 30 s |
| screen | Windows.Graphics.Capture's service, 0.5 s, and its programs, 5 s while a capture runs; Desktop Duplication, 0.5 s | wlr-screencopy programs, 0.5 s (not on GNOME and KDE Plasma) |

A read made with the devices' own reads cannot come more often than they do, twice a second.

## Limits

- Closing a program is abrupt: what is not saved in it is lost, and a browser closes whole, not
  only the tab.
- A microphone muted inside a program (Teams' mute button, for one) usually stays open: the
  program keeps recording and only stops sending, so the light stays on.
- A session shorter than half a second can be missed, and sessions still open when the computer
  shuts down are not logged.
- On Linux with PulseAudio instead of PipeWire, level meters are told apart only by name, as
  GNOME and KDE do: another program's meter counts as a program recording.
- On river 0.5 the frame and the message need a window manager that binds `river_layer_shell_v1`:
  without one, river closes them.
- On a Wayland desktop with neither layer-shell nor an X server, the frame and the message are not
  shown; the tray icon still works.

## License

MIT, see [LICENSE](LICENSE).
