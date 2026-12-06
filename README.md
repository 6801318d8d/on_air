<img src="docs/logo.svg" width="128" alt="">

# On Air

A taskbar light that tells you, in a way you cannot miss, when a program is using your
microphone or webcam or sharing your screen. It logs every session and can ask, when you have
been away for a while, whether you still need them.

Windows 11 and Linux (KDE Plasma, GNOME, sway, labwc, river, niri, Hyprland, X11). One Python
script, run with [uv](https://docs.astral.sh/uv/): no installer, no administrator rights.

![A monitor during a video call: a magenta frame around the screen and, at the top, the message "In use", then a microphone icon and chrome.exe, then the microphone, webcam and screen icons and ms-teams.exe](docs/screenshot.jpg)

## What it does

- **Tray light**, always on the taskbar (on Windows not hidden behind the overflow arrow): a grey
  dot when nothing is in use, a blinking screen, camera or microphone when something is (hover it
  for the devices and programs), a magenta `!` when the devices cannot be read (see `errors.log`).
- **Frame around every monitor**, slowly pulsing: red for the microphone, blue for the webcam,
  orange for the screen, magenta for several.
- **Message at the top of each screen**: "In use", then each program after the icons of the
  devices it uses.
- **Log**: one row per session in `on_air_log.csv`.
- **Alarm** (off by default): a short sound every few minutes while something is in use.
- **When you are away** (off by default): a question after some minutes without input, or the
  programs closed when the screensaver starts or the screen locks.

Clicks pass through the frame and the message. A left click on the icon opens the settings, in
three tabs (While in use, When you are away, Detection), which apply as you change them. The menu
also has "Close programs in use", Open log, About and Quit.

Some devices are seen by reads repeated on a timer: the Detection tab switches each off or changes
its pause ([defaults](#how-it-works)). A longer pause spares the processor but shows a program
later.

### When you are away

After X minutes without mouse or keyboard input (15 offered) while something is in use, a window
on top lists each program and what it uses and asks whether you still need them, with a Y-minute
countdown (default 5). Nothing is closed while it waits, and it does not take the keyboard, so
typing elsewhere cannot answer it.

- **Yes, I still need them**: the next question comes after another X minutes without input.
- **Ask again in Z minutes** (default 60): the next question waits Z minutes instead, for a long
  call you only listen to.
- **No, close them**, or no answer in time: those programs are closed once, as the menu's "Close
  programs in use" does. The next question waits until you come back and leave again.

It is off by default: a call listened to without touching anything would be closed if nobody saw
the window. Where the desktop cannot tell how long you have been away, the settings say so.

**Close them without asking**: two check boxes, "When the screensaver starts" and "When the screen
locks", both off by default. Each start or lock closes once the programs then in use, as "No"
does, and a waiting question goes away. On Windows the screensaver counts only if one is chosen
in Windows' settings; Linux checks every 5 seconds.

## What it sees

✅ seen, ❌ not seen, ❓ not tested. How each is read: [How it works](#how-it-works).

| | Microphone | Webcam | Screen sharing |
| --- | --- | --- | --- |
| **Windows 11** | ✅ Windows' audio engine (WASAPI, shared or exclusive, and DirectShow, Media Foundation, WinMM and FlexASIO on top of it)<br>✅ kernel streaming (WDM-KS: PortAudio, ASIO4ALL), not by a program run as administrator or by another user<br>❓ the ASIO drivers of audio interfaces (Focusrite, RME, Steinberg) | ✅ Media Foundation and DirectShow (USB cameras, and Windows 11's virtual cameras, named as the program reading them)<br>✅ a program reading OBS's virtual camera<br>❓ other DirectShow virtual cameras (XSplit, ManyCam), infrared cameras, vendor drivers | ✅ Windows.Graphics.Capture, Desktop Duplication (DXGI)<br>✅ GDI reads of the screen (BitBlt, PrintWindow) and GDI copies of one window (OBS's Window Capture, BitBlt method), only with your account in Performance Log Users or the light run as administrator<br>❌ GDI copies of a window by a thread that owns a visible window, left out since programs redrawing their own windows log the same<br>❌ GDI copies of windows GDI cannot read (Chromium and Electron apps such as VS Code), which come out black<br>✅ a capture by a program run as administrator or by another user, without its name |
| **Linux, Wayland** | ✅ PipeWire, PulseAudio, and the sound card directly (ALSA); level meters do not count | ✅ `/dev/video*` opened directly<br>✅ PipeWire (the camera portal: Flatpak apps) | ✅ PipeWire, on any desktop: the portal's screen casts (browsers, OBS, video calls)<br>✅ wlr-screencopy (`grim`, `wf-recorder`, `wayvnc`, `wl-mirror`) on sway, labwc, river, niri and Hyprland: a program that carries its code counts while it runs, whichever protocol it captures through<br>✅ a program capturing only through ext-image-copy-capture, on Hyprland: without its name, and only while the screen changes; ❌ on sway, labwc and river (niri does not offer the protocol) |
| **Linux, X11** | as on Wayland | as on Wayland | ✅ GetImage, MIT-SHM and CopyArea of a quarter of the screen or more<br>❌ Composite or OpenGL capture (OBS's window capture), a browser sharing one window<br>❌ an X server without the RECORD extension |
| **macOS** | ❌ not supported | ❌ not supported | ❌ not supported |

Screen reads (GDI, X11, screencopy) count once they last 3 seconds (setting "Screen reads count
after"), so a screenshot does not light the tray.

### Programs tested

| System | Seen | Not counted, as intended |
| --- | --- | --- |
| Windows 11 (build 26300) | Microsoft Teams (microphone, webcam, screen); Chrome 158 and Edge 158 sharing the screen or a window, as Meet, Discord and Zoom do in a browser (the light comes on as soon as Chrome's share picker opens, since it reads the screen for its thumbnails); Firefox 159; Zoom Workplace 7.1.9 (microphone, webcam); OBS 33's Display Capture and Window Capture (Windows 10 and BitBlt methods); OBS 33's virtual camera read by ffmpeg and by Edge 158, which no longer counts once the page stops the stream; ffmpeg's `dshow`, `gfxcapture`, `ddagrab` and `gdigrab`; .NET's `CopyFromScreen`; an incoming session of AnyDesk 9.8.5, not installed; FlexASIO 1.10b (WASAPI, shared and exclusive); a Windows 11 virtual camera (VCamSample 1.0, `MFCreateVirtualCamera`) read through Media Foundation and by ffmpeg through DirectShow; a test program copying a window with GDI (`GetDC` or `GetWindowDC`, then `BitBlt`); PortAudio's WDM-KS from a USB microphone and Intel's microphone array; ASIO4ALL 2.22 from a USB microphone | Thunderbird and Firefox reading the screen once when they open a page; SumatraPDF 3.6.1 rereading its own window while it scrolls; a WDM-KS playback; the outputs ASIO4ALL runs during a recording; a WDM-KS stream opened but not started |
| Fedora 45, KDE Plasma 6.8.4 and GNOME 51 (Wayland) | `parecord`, `pw-record`, `arecord` straight from a sound card, a program recording from EasyEffects' microphone; `ffmpeg` and a GStreamer program on a webcam; GNOME Snapshot from Flathub; a screen cast through the portal | level meters (pavucontrol, GNOME's sound settings), paused recordings, Plasma's taskbar thumbnails |
| Fedora 45, sway 1.12, labwc 0.20.2, river 0.5.1, niri 26.04, Hyprland 0.57 | `wayvnc` with a VNC client connected, `wf-recorder`, `wl-mirror` (not on niri); on Hyprland, a test program that captures only through ext-image-copy-capture | `wayvnc` with no client, `grim` (one screenshot), a terminal |
| Xvfb | `xwd`, ImageMagick's `import`, `ffmpeg -f x11grab` | |

Not seen: on sway, labwc and river, a test program that captures only through
ext-image-copy-capture. Not tested: the ASIO drivers of audio interfaces,
FlexASIO's WDM-KS backend (it did not open the microphone), TeamViewer, Discord's desktop app, screen sharing in Zoom's desktop app, an installed
AnyDesk (a Windows service). Linux ran in a virtual machine with a virtual sound card
(`snd-aloop`) and webcam (`vivid`), X11 only on Xvfb, since Fedora 45 has no X11 session.

## What it cannot see

Some captures leave nothing a normal user can read, and **the light stays grey while they run**:

- **Windows, GDI**: GDI copies of the screen (`ffmpeg -f gdigrab`, .NET's `CopyFromScreen`) or of
  one window (OBS's Window Capture, BitBlt method) show only in Windows' event traces, which need
  your account in "Performance Log Users", or the light run as administrator. The settings show
  whether your account is in the group, and "Join the group" adds it after one administrator
  prompt; then sign out and in again.
- **Windows, window copies by a thread with a window**: Windows does not say which window a
  thread copied, and programs redrawing their own windows log the same event (SumatraPDF while
  it scrolls, Explorer, Firefox). So the light leaves out copies by a thread that owns a visible
  window; OBS copies from a thread that owns none.
- **Windows, other accounts**: a capture by a program run as administrator or by another user
  shows as "unknown program", which cannot be closed; a kernel-streaming recording by such a
  program is not seen, since the light cannot read its handles on the sound card's driver.
- **Linux, Wayland**: sway, labwc and river report the captures that bypass PipeWire to no one.
  So a program that carries wlr-screencopy's code counts while it runs, even when it is not
  capturing (`swaylock-effects --screenshots`, OBS with `wlrobs`), and a VNC server only while a
  client is connected. A program that carries only ext-image-copy-capture's code does not count:
  many programs that never capture carry it too (alacritty, xwayland-satellite).
- **Linux, X11**: only reads of a quarter of the screen or more, and only with the RECORD
  extension.
- Windows' yellow capture border appears only if the capturing program asks for it (ffmpeg does
  not), so it is no substitute.

## Why another one

- Most Windows tools of this kind read the registry's
  `CapabilityAccessManager\ConsentStore\{microphone,webcam}` keys, which Windows no longer updates
  on more and more PCs since the cumulative updates of October 2026 (builds 26200 and 26300; see
  [thewh1teagle/vibe#1701](https://github.com/thewh1teagle/vibe/issues/1701) and
  [HASS.Agent.NET10#94](https://github.com/v1k70rk4/HASS.Agent.NET10/pull/94)): there they see
  nothing. On Air asks the audio engine and Media Foundation directly.
- Windows' own indicator is a small icon, and on some PCs shows nothing for the webcam. KDE
  Plasma's misses programs that open `/dev/video*` directly
  ([KDE bug 482614](https://bugs.kde.org/show_bug.cgi?id=482614)).
- None of the tools we found keeps a session log or asks when you are away, on both Windows and
  Linux.

## Requirements

- [uv](https://docs.astral.sh/uv/getting-started/installation/), which installs Python and the
  dependencies (PySide6; pycaw and comtypes on Windows, python-xlib on Linux) at the first run.
- Windows 11, or Linux with PipeWire or PulseAudio and a tray that shows StatusNotifierItem
  icons: KDE Plasma has one; GNOME only with the AppIndicator extension (on Fedora
  `sudo dnf install gnome-shell-extension-appindicator`, then
  `gnome-extensions enable appindicatorsupport@rgcjonas.gmail.com`). Without a tray, the frame,
  the message and the question still work, without icon and menu.
- On Fedora: `sudo dnf install pulseaudio-utils pipewire-utils xcb-util-cursor` (`pactl`,
  `pw-dump`, `pw-play`, and a library Qt's X11 backend needs).

## Run

    uv run --script on_air.py

On Windows, without a console window:

    uvw run -q --gui-script on_air.py

Self-test (checks the logic and reads the devices once):

    uv run --script on_air.py --selftest

On Windows, the programs copying windows, by thread, and whether the light counts them (`--desktop`
runs a program to test on a desktop you never see):

    uv run --script test/window_copies.py 60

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
| microphone | <ul><li>**audio engine**: WASAPI audio sessions in the Active state on every capture device</li><li>**kernel streaming**: the handles of your processes on the device of an audio capture filter (`NtQueryInformationProcess`, `DuplicateHandle`); a process records when one of them is a pin in the RUN state (`KSPROPERTY_CONNECTION_STATE`) and its own handle on the filter shows a capture pin open (`KSPROPERTY_PIN_DATAFLOW`, `KSPROPERTY_PIN_CINSTANCES`)</li></ul> | <ul><li>**PipeWire** (`pw-dump`): the clients with an active link from a microphone node (`Audio/Source`, or `Audio/Source/Virtual` as EasyEffects' microphone). Level meters (`stream.monitor`), paused streams, PipeWire's own loopbacks and a virtual microphone's own chain do not count</li><li>**ALSA**, past the sound server: the capture devices in the `RUNNING` state and their owner (`/proc/asound/card*/pcm*c/sub*/status`)</li><li>**PulseAudio, or without `pw-dump`**: the recording streams (`pactl -f json list source-outputs`); level meters go by the volume control's name, as in GNOME Shell and plasma-pa</li></ul> |
| webcam | <ul><li>Media Foundation's sensor activity monitor (`MFCreateSensorActivityMonitor`)</li><li>**OBS's virtual camera**, whose DirectShow filter runs inside the reading program, where the monitor does not see it: the processes with a read-only handle on OBS's frame queue (the shared memory `OBSVirtualCamVideo`), which the filter keeps open while it streams; OBS's own handle has full access</li></ul> | <ul><li>processes holding a camera's `/dev/video*` open (`/proc/<pid>/fd`), looked for when inotify reports a device opened or closed, and on a timer</li><li>the clients with an active link from a camera node (`Video/Source`) in PipeWire: Flatpak apps, through the camera portal</li></ul> |
| screen | <ul><li>**Windows.Graphics.Capture**: the per-user service `CaptureService_<id>` runs while any capture does; the program is the one with a thread started in `GraphicsCapture.dll`</li><li>**Desktop Duplication**: the graphics kernel's list of the processes duplicating each monitor (`D3DKMTEscape`, `D3DKMT_ESCAPE_OUTPUTDUPL_SNAPSHOT`, an idea taken from [ScreenLight](https://github.com/Zephkek/ScreenLight))</li><li>**GDI**: the events of Windows' Win32k provider for each read of the screen, received through a real-time ETW session</li><li>**GDI copies of one window**: the graphics kernel's event 103 (DxgKrnl) logged by each copy, in the same ETW session, recognised by the reason the light's own copy of a hidden window logs at start, unless the copying thread owns a visible window (a program redrawing its own windows)</li></ul> | <ul><li>**Wayland, any desktop**: the clients with an active link from a video stream published in PipeWire (`Stream/Output/Video`: the screen casts of KWin, Mutter and the wlroots portal). A program connected through the portal is named by the PID it gives itself or, in a Flatpak sandbox, by its app id. Previews (Plasma's taskbar thumbnails, the share dialog) do not count</li><li>**niri and Hyprland**: their event sockets report the captures that bypass PipeWire: niri's wlr-screencopy captures with the program's PID; Hyprland's wlr-screencopy and ext-image-copy-capture captures, one report per frame copied</li><li>**wlr-screencopy, on the other wlroots desktops**: your processes whose program or libraries carry the interface name `zwlr_screencopy_manager_v1` or `zwlr_export_dmabuf_manager_v1`, apart from the compositor and the portal; a VNC server only while a TCP connection is established</li><li>**X11**: the requests that read the screen (GetImage, ShmGetImage, CopyArea from the root window), copied to the light by the RECORD extension, with their process from X-Resource</li></ul> |
| time without input | `GetLastInputInfo` | GNOME: Mutter's `org.gnome.Mutter.IdleMonitor.GetIdletime` over D-Bus. Other Wayland desktops: the Wayland protocol ext-idle-notify-v1, version 2, which counts only input and not the idle inhibitors that video calls hold. X11: the MIT-SCREEN-SAVER extension |
| screensaver and lock | `SystemParametersInfo(SPI_GETSCREENSAVERRUNNING)`; the session's lock flag (`WTSQuerySessionInformation`, `WTSSessionInfoEx`) | <ul><li>**lock**: logind's `LockedHint` of the session over D-Bus (GNOME and KDE set it), or a screen locker among this user's processes (swaylock, hyprlock, gtklock, waylock, i3lock, slock, xsecurelock, physlock)</li><li>**screensaver**: `org.gnome.ScreenSaver.GetActive` on GNOME, `org.freedesktop.ScreenSaver.GetActive` elsewhere (KDE), and the MIT-SCREEN-SAVER state on X11</li></ul> |
| frame and message | Qt windows, always on top and transparent to input | <ul><li>**Wayland with layer-shell** (sway, labwc, river, niri, Hyprland, KDE Plasma): surfaces of the wlr-layer-shell protocol on the overlay layer, drawn by a small client of its own on the Wayland socket (`layer_shell.py`), anchored to each monitor's work area, with an empty input region so clicks pass; Qt draws the message into an image, and the pulse rewrites the edges' transparency</li><li>**GNOME and X11**: Qt windows, through XWayland on GNOME</li></ul> |
| closing a program | `TerminateProcess` | SIGTERM |

The devices are read twice a second, in a thread of their own; PipeWire's graph is kept up to
date by `pw-dump --monitor`, which prints only what changes. The interface is Qt (PySide6).

The reads on a timer, with their default pause (none can come more often than the device reads,
twice a second):

| | Windows | Linux |
| --- | --- | --- |
| microphone | audio engine sessions, 0.5 s; kernel streaming, 2 s | ALSA, 0.5 s; PulseAudio (`pactl`), 0.5 s |
| webcam | OBS's virtual camera, 2 s | the processes' open files, 30 s |
| screen | Windows.Graphics.Capture's service, 0.5 s, and its programs, 5 s while a capture runs; Desktop Duplication, 0.5 s | wlr-screencopy programs, 0.5 s (not on GNOME and KDE Plasma) |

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
