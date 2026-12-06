"""Windows: who uses a microphone or a camera, and how long the mouse and the keyboard have been idle.

Microphones: the WASAPI audio sessions of every active capture endpoint; a session in the
Active state is a process recording from that microphone (muted or not). Recordings through
kernel streaming (WDM-KS: PortAudio's WDM-KS, ASIO4ALL) bypass the audio engine and its
sessions: the program opens a pin of the sound card's driver itself. That pin is a handle in the
program, which this account can list and copy: a pin in the RUN state on an audio capture
filter's device, while the program's own handle on that filter shows a capture pin open, is a
recording (programs run as administrator or by another user cannot be read).
Cameras: Media Foundation's sensor activity monitor (MFCreateSensorActivityMonitor), which
reports every process streaming from a camera. A program reading OBS's virtual camera loads its
DirectShow filter, which the monitor does not see; the filter keeps OBS's frame queue (the section
\\BaseNamedObjects\\OBSVirtualCamVideo) open read-only while it streams, and OBS holds it with full
access, so a read-only handle on it is a program reading the virtual camera.

The registry ConsentStore (CapabilityAccessManager\\ConsentStore\\{microphone,webcam},
LastUsedTimeStop == 0), read by most tools of this kind, is no longer written since the
October 2026 cumulative updates of Windows 11 (also thewh1teagle/vibe issue #1701), so it is
not used. Its privacy toggle ("Value" = "Deny") is not used either: set in the registry, it
neither stopped a running stream nor blocked a new one.

Screen sharing, four ways:
  - Windows.Graphics.Capture (the Snipping Tool, OBS, Chrome's and Edge's sharing) runs the
    per-user service CaptureService_<LUID> while any program captures the screen or a window;
    the programs capturing are those with a thread started inside GraphicsCapture.dll;
  - DXGI Desktop Duplication (Firefox's and Teams' screen sharing, OBS's display capture, ffmpeg
    ddagrab): the graphics kernel lists the processes duplicating each output in its
    output-duplication snapshot (D3DKMTEscape, D3DKMT_ESCAPE_OUTPUTDUPL_SNAPSHOT, d3dkmthk.h);
  - GDI (BitBlt from the screen, PrintWindow, ffmpeg gdigrab, .NET CopyFromScreen): each read logs a Win32k
    ETW event (provider Microsoft-Windows-Win32k, event 1) whose Type field is the one our own
    1-pixel read logs at start;
  - GDI copies of a window's image (BitBlt or GetPixel from the window's DC, as OBS's window capture
    does with its BitBlt method), which Win32k does not log: the copying thread waits for the graphics
    kernel, which logs it (provider Microsoft-Windows-DxgKrnl, event 103 BlockThread) with the Reason
    our own 1-pixel read of a cloaked window of ours logs at start. The event does not say which window
    was read, and programs redrawing their own windows log it too (SumatraPDF while it scrolls, Explorer,
    Firefox): copies by a thread that owns a visible window are left out, since OBS copies from its
    graphics thread, which owns none. Like every screen read, a copy counts only once it keeps going.
    Windows that have no GDI image (Chromium's, Electron's) copy black and log nothing.
    Reading those events takes an ETW session, which Windows allows
    to administrators and to members of the Performance Log Users group; for anyone else GDI
    reads are not seen (WARNING says so). join_perf_log_users() adds the account to the group,
    through Windows' administrator prompt; it counts from the next sign-in.

Idle time: GetLastInputInfo, the last mouse, keyboard or touch input of this session; a program
keeping the screen awake (SetThreadExecutionState, as video calls do) does not reset it.
"""

import atexit
import base64
import ctypes
import math
import msvcrt
import os
import signal
import threading
import time
import traceback
import winreg
import winsound
from ctypes import HRESULT, POINTER, byref, c_int, c_uint64, c_ubyte, c_void_p, create_unicode_buffer
from ctypes.wintypes import BOOL, DWORD, FILETIME, HANDLE, HMODULE, LONG, LPCWSTR, LPWSTR, UINT, ULONG, USHORT, WCHAR

import comtypes
from comtypes import COMMETHOD, GUID, COMObject, IUnknown
from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
from pycaw.constants import CLSID_MMDeviceEnumerator, DEVICE_STATE, EDataFlow
from pycaw.utils import AudioUtilities

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.OpenProcess.restype = HANDLE
kernel32.CloseHandle.argtypes = [HANDLE]
kernel32.QueryFullProcessImageNameW.argtypes = [HANDLE, ULONG, LPWSTR, POINTER(ULONG)]
kernel32.CreateToolhelp32Snapshot.restype = kernel32.OpenThread.restype = HANDLE
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
advapi32.OpenSCManagerW.restype = advapi32.OpenServiceW.restype = HANDLE
advapi32.OpenSCManagerW.argtypes = [LPCWSTR, LPCWSTR, DWORD]
advapi32.OpenServiceW.argtypes = [HANDLE, LPCWSTR, DWORD]
advapi32.CloseServiceHandle.argtypes = [HANDLE]
psapi = ctypes.WinDLL("psapi", use_last_error=True)
psapi.EnumProcessModulesEx.argtypes = [HANDLE, POINTER(HMODULE), DWORD, POINTER(DWORD), DWORD]
psapi.GetModuleBaseNameW.argtypes = [HANDLE, HMODULE, LPWSTR, DWORD]
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
ntdll.NtQueryInformationThread.argtypes = [HANDLE, c_int, c_void_p, ULONG, c_void_p]


class SERVICE_STATUS(ctypes.Structure):
    _fields_ = [(name, DWORD) for name in ("type", "state", "accepted", "exit", "service_exit", "checkpoint", "wait")]


class THREADENTRY32(ctypes.Structure):
    _fields_ = [("size", DWORD), ("usage", DWORD), ("tid", DWORD), ("pid", DWORD),
                ("base_priority", LONG), ("delta_priority", LONG), ("flags", DWORD)]


class MODULEINFO(ctypes.Structure):
    _fields_ = [("base", c_void_p), ("size", DWORD), ("entry", c_void_p)]


psapi.GetModuleInformation.argtypes = [HANDLE, HMODULE, POINTER(MODULEINFO), DWORD]
kernel32.Thread32First.argtypes = kernel32.Thread32Next.argtypes = [HANDLE, POINTER(THREADENTRY32)]
advapi32.QueryServiceStatus.argtypes = [HANDLE, POINTER(SERVICE_STATUS)]


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [("cb", DWORD), ("name", WCHAR * 32), ("string", WCHAR * 128), ("flags", DWORD),
                ("id", WCHAR * 128), ("key", WCHAR * 128)]


class OPENADAPTER(ctypes.Structure):  # D3DKMT_OPENADAPTERFROMGDIDISPLAYNAME
    _fields_ = [("name", WCHAR * 32), ("adapter", UINT), ("luid_low", DWORD), ("luid_high", LONG), ("source", UINT)]


class ESCAPE(ctypes.Structure):  # D3DKMT_ESCAPE
    _fields_ = [("adapter", UINT), ("device", UINT), ("type", UINT), ("flags", UINT),
                ("data", c_void_p), ("size", UINT), ("context", UINT)]


class DUPL_HEADER(ctypes.Structure):  # D3DKMT_OUTPUTDUPL_SNAPSHOT, before its array of contexts
    _fields_ = [("size", UINT), ("session_processes", UINT), ("active_connections", UINT),
                ("sources", UINT), ("contexts", UINT), ("padding", UINT)]


class DUPL_CONTEXT(ctypes.Structure):  # D3DKMT_OUTPUTDUPLCONTEXTSCOUNT entry: one duplication of one output
    _fields_ = [("status", UINT), ("pid", c_void_p), ("presents", UINT), ("last_present", ctypes.c_int64),
                ("last_mouse", ctypes.c_int64), ("name", ctypes.c_char * 16)]


assert ctypes.sizeof(OPENADAPTER) == 80 and ctypes.sizeof(DUPL_HEADER) == 24 and ctypes.sizeof(DUPL_CONTEXT) == 56 and ctypes.sizeof(ESCAPE) == 32
user32 = ctypes.WinDLL("user32")
user32.EnumDisplayDevicesW.argtypes = [LPCWSTR, DWORD, POINTER(DISPLAY_DEVICEW), DWORD]
gdi32 = ctypes.WinDLL("gdi32")


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("size", UINT), ("time", DWORD)]
gdi32.D3DKMTOpenAdapterFromGdiDisplayName.argtypes = [POINTER(OPENADAPTER)]
gdi32.D3DKMTEscape.argtypes = [POINTER(ESCAPE)]
gdi32.D3DKMTCloseAdapter.argtypes = [POINTER(UINT)]
gdi32.D3DKMTOpenAdapterFromGdiDisplayName.restype = gdi32.D3DKMTEscape.restype = gdi32.D3DKMTCloseAdapter.restype = LONG
user32.GetDC.restype = user32.CreateWindowExW.restype = HANDLE
user32.GetDC.argtypes = user32.DestroyWindow.argtypes = [HANDLE]
user32.CreateWindowExW.argtypes = [DWORD, LPCWSTR, LPCWSTR, DWORD, c_int, c_int, c_int, c_int, HANDLE, HANDLE, HANDLE,
                                   c_void_p]
user32.ShowWindow.argtypes = [HANDLE, c_int]
user32.IsWindowVisible.argtypes = [HANDLE]
user32.EnumThreadWindows.argtypes = [DWORD, c_void_p, ctypes.c_ssize_t]
dwmapi = ctypes.WinDLL("dwmapi")
dwmapi.DwmSetWindowAttribute.argtypes = [HANDLE, DWORD, c_void_p, DWORD]
dwmapi.DwmSetWindowAttribute.restype = LONG
user32.ReleaseDC.argtypes = [HANDLE, HANDLE]
gdi32.GetPixel.argtypes = [HANDLE, c_int, c_int]


class TRACE_PROPERTIES(ctypes.Structure):  # EVENT_TRACE_PROPERTIES, then the session's name
    _fields_ = [("size", ULONG), ("_wnode", c_ubyte * 36), ("clock", ULONG), ("wnode_flags", ULONG),
                ("buffer_kb", ULONG), ("min_buffers", ULONG), ("max_buffers", ULONG), ("max_file_mb", ULONG),
                ("mode", ULONG), ("flush_seconds", ULONG), ("enable_flags", ULONG), ("age_limit", LONG),
                ("_stats", c_ubyte * 32), ("file_offset", ULONG), ("name_offset", ULONG), ("name", WCHAR * 32)]


class TRACE_PARAMETERS(ctypes.Structure):  # ENABLE_TRACE_PARAMETERS
    _fields_ = [("version", ULONG), ("property", ULONG), ("control", ULONG), ("source", c_ubyte * 16),
                ("filter", c_void_p), ("filters", ULONG)]


class FILTER(ctypes.Structure):  # EVENT_FILTER_DESCRIPTOR
    _fields_ = [("data", c_void_p), ("size", ULONG), ("type", ULONG)]


class EVENT_IDS(ctypes.Structure):  # EVENT_FILTER_EVENT_ID, with one id
    _fields_ = [("keep", c_ubyte), ("reserved", c_ubyte), ("count", USHORT), ("id", USHORT)]


class TRACE_LOGFILE(ctypes.Structure):  # EVENT_TRACE_LOGFILEW (64-bit), only the fields we set
    _fields_ = [("file", LPWSTR), ("name", LPWSTR), ("_a", c_ubyte * 12), ("mode", ULONG),
                ("_b", c_ubyte * 392), ("callback", c_void_p), ("_c", c_ubyte * 16)]


class PROPERTY(ctypes.Structure):  # PROPERTY_DATA_DESCRIPTOR
    _fields_ = [("name", LPCWSTR), ("index", ULONG), ("reserved", ULONG)]


assert [ctypes.sizeof(s) for s in (TRACE_PROPERTIES, TRACE_PARAMETERS, FILTER, EVENT_IDS, TRACE_LOGFILE, PROPERTY)] == \
    [120 + 64, 48, 16, 6, 448, 16]
advapi32.StartTraceW.argtypes = [POINTER(c_uint64), LPCWSTR, POINTER(TRACE_PROPERTIES)]
advapi32.ControlTraceW.argtypes = [c_uint64, LPCWSTR, POINTER(TRACE_PROPERTIES), ULONG]
advapi32.EnableTraceEx2.argtypes = [c_uint64, POINTER(GUID), ULONG, c_ubyte, c_uint64, c_uint64, ULONG,
                                    POINTER(TRACE_PARAMETERS)]
advapi32.OpenTraceW.argtypes = [POINTER(TRACE_LOGFILE)]
advapi32.OpenTraceW.restype = c_uint64
advapi32.ProcessTrace.argtypes = [POINTER(c_uint64), ULONG, c_void_p, c_void_p]
advapi32.CloseTrace.argtypes = [c_uint64]
for _f in (advapi32.StartTraceW, advapi32.ControlTraceW, advapi32.EnableTraceEx2, advapi32.ProcessTrace):
    _f.restype = ULONG
tdh = ctypes.WinDLL("tdh")
tdh.TdhGetProperty.argtypes = [c_void_p, ULONG, c_void_p, ULONG, POINTER(PROPERTY), ULONG, c_void_p]
tdh.TdhGetProperty.restype = ULONG


# Media Foundation sensor activity interfaces (mfidl.h, Windows SDK 10.0.26100)
class IMFSensorProcessActivity(IUnknown):
    _iid_ = GUID("{39DC7F4A-B141-4719-813C-A7F46162A2B8}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetProcessId", (["out"], POINTER(ULONG), "pid")),
        COMMETHOD([], HRESULT, "GetStreamingState", (["out"], POINTER(BOOL), "streaming")),
        COMMETHOD([], HRESULT, "GetStreamingMode", (["out"], POINTER(c_int), "mode")),
        COMMETHOD([], HRESULT, "GetReportTime", (["out"], POINTER(FILETIME), "time")),
    ]


class IMFSensorActivityReport(IUnknown):
    _iid_ = GUID("{3E8C4BE1-A8C2-4528-90DE-2851BDE5FEAD}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetFriendlyName",
                  (["in"], LPWSTR, "name"), (["in"], ULONG, "size"), (["out"], POINTER(ULONG), "written")),
        COMMETHOD([], HRESULT, "GetSymbolicLink",
                  (["in"], LPWSTR, "link"), (["in"], ULONG, "size"), (["out"], POINTER(ULONG), "written")),
        COMMETHOD([], HRESULT, "GetProcessCount", (["out"], POINTER(ULONG), "count")),
        COMMETHOD([], HRESULT, "GetProcessActivity",
                  (["in"], ULONG, "index"), (["out"], POINTER(POINTER(IMFSensorProcessActivity)), "activity")),
    ]


class IMFSensorActivitiesReport(IUnknown):
    _iid_ = GUID("{683F7A5E-4A19-43CD-B1A9-DBF4AB3F7777}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(ULONG), "count")),
        COMMETHOD([], HRESULT, "GetActivityReport",
                  (["in"], ULONG, "index"), (["out"], POINTER(POINTER(IMFSensorActivityReport)), "report")),
        COMMETHOD([], HRESULT, "GetActivityReportByDeviceName",
                  (["in"], LPCWSTR, "name"), (["out"], POINTER(POINTER(IMFSensorActivityReport)), "report")),
    ]


class IMFSensorActivitiesReportCallback(IUnknown):
    _iid_ = GUID("{DE5072EE-DBE3-46DC-8A87-B6F631194751}")
    _methods_ = [COMMETHOD([], HRESULT, "OnActivitiesReport",
                           (["in"], POINTER(IMFSensorActivitiesReport), "report"))]


class IMFSensorActivityMonitor(IUnknown):
    _iid_ = GUID("{D0CEF145-B3F4-4340-A2E5-7A5080CA05CB}")
    _methods_ = [COMMETHOD([], HRESULT, "Start"), COMMETHOD([], HRESULT, "Stop")]


CAMS = frozenset()  # {("webcam", camera name, pid)} streaming, from the latest report


class CameraWatcher(COMObject):
    _com_interfaces_ = [IMFSensorActivitiesReportCallback]

    def IMFSensorActivitiesReportCallback_OnActivitiesReport(self, this, report):
        global CAMS
        cams = set()
        for i in range(report.GetCount()):
            r = report.GetActivityReport(i)
            name = create_unicode_buffer(256)
            r.GetFriendlyName(name, 256)
            for j in range(r.GetProcessCount()):
                a = r.GetProcessActivity(j)
                if a.GetStreamingState():
                    cams.add(("webcam", name.value, a.GetProcessId()))
        CAMS = frozenset(cams)  # each report lists every active camera: replace, not merge
        return 0


_monitor = None  # (watcher, monitor): kept alive while it must report

# The reads repeated on a timer (the others wait for Windows' notice), as the settings list them: whether each is on,
# and the seconds between two; the light sets both from its settings. Those made by sessions() cannot be more frequent
# than the light's own reads, twice a second.
SCANS = {
    "audio_sessions": {"name": "Microphones: the audio engine", "seconds": 0.5, "on": True,
                       "about": "The audio sessions of every microphone: how almost every program records."},
    "kernel_streaming": {"name": "Microphones: kernel streaming", "seconds": 2, "on": True,
                         "about": "The handles of every program, for recordings that bypass the audio engine "
                                  "(WDM-KS, ASIO4ALL): about 0.02 seconds of processor time each."},
    "virtual_camera": {"name": "Webcam: OBS's virtual camera", "seconds": 2, "on": True,
                       "about": "The shared memory of every program, for those reading OBS's virtual camera, which "
                                "the camera monitor does not see: about 0.01 seconds of processor time each."},
    "graphics_capture": {"name": "Screen: Windows.Graphics.Capture", "seconds": 0.5, "on": True,
                         "about": "Whether its service runs: the Snipping Tool, OBS, Chrome's and Edge's sharing."},
    "capture_programs": {"name": "Screen: which program uses Windows.Graphics.Capture", "seconds": 5, "on": True,
                         "about": "While such a capture runs, the threads of every program: about 2 seconds of "
                                  "processor time each. Off, the capture shows with an unknown program, which "
                                  "Close programs in use cannot close."},
    "desktop_duplication": {"name": "Screen: Desktop Duplication", "seconds": 0.5, "on": True,
                            "about": "The graphics kernel's list of programs copying a monitor: Firefox's and Teams' "
                                     "sharing, OBS's display capture."},
}
_scanned = {}  # key of SCANS -> (time.monotonic() of its latest read, what it found)


def _every(key, read):
    """read()'s latest result, read again once SCANS[key]'s seconds have passed; empty while that scan is off."""
    if not SCANS[key]["on"]:
        _scanned.pop(key, None)
        return set()
    at, found = _scanned.get(key, (-math.inf, set()))
    if (now := time.monotonic()) - at >= SCANS[key]["seconds"]:
        _scanned[key] = now, (found := read())
    return found


def _pause(key, start):
    """Sleep until SCANS[key]'s seconds have passed since start (time.monotonic()); a change of the settings counts
    within half a second."""
    while SCANS[key]["on"] and (left := start + SCANS[key]["seconds"] - time.monotonic()) > 0:
        time.sleep(min(left, 0.5))


def start():
    """Call once in the thread that will call sessions(): COM, the camera monitor, the screen watches."""
    global _monitor, WARNING
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)  # Media Foundation calls back on its own threads
    mfplat, sensors = ctypes.WinDLL("mfplat"), ctypes.WinDLL("mfsensorgroup")
    mfplat.MFStartup.restype = sensors.MFCreateSensorActivityMonitor.restype = HRESULT  # raises on failure
    mfplat.MFStartup(0x20070, 0)  # MF_VERSION, MFSTARTUP_FULL: without it the monitor fails with 0xC00D3E85
    watcher, monitor = CameraWatcher(), POINTER(IMFSensorActivityMonitor)()
    sensors.MFCreateSensorActivityMonitor(watcher.QueryInterface(IMFSensorActivitiesReportCallback), byref(monitor))
    monitor.Start()
    _monitor = watcher, monitor
    threading.Thread(target=_watch_screen, daemon=True).start()
    threading.Thread(target=_watch_ks, daemon=True).start()
    if err := _gdi_start():
        WARNING = (f"GDI screen captures (BitBlt, ffmpeg gdigrab) are not seen: Windows refused the ETW session (error {err})"
                   + ("; join the Performance Log Users group, then sign out and in." if err == 5 else "."))
    else:
        atexit.register(_gdi_stop)  # a session left running would keep Win32k logging for nobody
        threading.Thread(target=_watch_gdi, daemon=True).start()
        threading.Thread(target=_calibrate, daemon=True).start()
        if why := _learn_copy():  # here, not in a thread: WARNING must be set when start() returns
            WARNING = f"GDI copies of a window's image (OBS's window capture, BitBlt method) are not seen: {why}."


SCREENS = frozenset()  # {("screen", "Windows.Graphics.Capture", pid)}; pid 0: a capture whose program cannot be read
_screen_error = None


def _capture_services():
    """The per-user Windows.Graphics.Capture services: CaptureService_<LUID>."""
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services") as key:
        names = [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]
    return [name for name in names if name.lower().startswith("captureservice_")]


def _capturing(services):
    scm = advapi32.OpenSCManagerW(None, None, 0x0001)  # SC_MANAGER_CONNECT
    try:
        for name in services:
            if h := advapi32.OpenServiceW(scm, name, 0x0004):  # SERVICE_QUERY_STATUS
                status = SERVICE_STATUS()
                ok = advapi32.QueryServiceStatus(h, byref(status))
                advapi32.CloseServiceHandle(h)
                if ok and status.state == 4:  # SERVICE_RUNNING
                    return True
        return False
    finally:
        advapi32.CloseServiceHandle(scm)


def _gc_range(pid):
    """Address range of GraphicsCapture.dll in the process, or None (not loaded, or not readable)."""
    h = kernel32.OpenProcess(0x0410, False, pid)  # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
    if not h:
        return None
    try:
        mods, need = (HMODULE * 1024)(), DWORD()
        if not psapi.EnumProcessModulesEx(h, mods, ctypes.sizeof(mods), byref(need), 3):  # LIST_MODULES_ALL
            return None
        name = create_unicode_buffer(260)
        for m in mods[:min(need.value // ctypes.sizeof(HMODULE), 1024)]:
            psapi.GetModuleBaseNameW(h, m, name, 260)
            if name.value.lower() == "graphicscapture.dll":
                info = MODULEINFO()
                psapi.GetModuleInformation(h, m, byref(info), ctypes.sizeof(info))
                return info.base, info.base + info.size
        return None
    finally:
        kernel32.CloseHandle(h)


def _capturers():
    """Pids with a thread started inside GraphicsCapture.dll: the programs capturing now (~2 s for 400 processes).
    The DLL alone is not enough: a browser keeps it loaded after the sharing ends."""
    threads = {}
    snap = kernel32.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
    entry = THREADENTRY32(size=ctypes.sizeof(THREADENTRY32))
    ok = kernel32.Thread32First(snap, byref(entry))
    while ok:
        threads.setdefault(entry.pid, []).append(entry.tid)
        ok = kernel32.Thread32Next(snap, byref(entry))
    kernel32.CloseHandle(snap)
    found = set()
    for pid, tids in threads.items():
        if pid in (0, 4, os.getpid()) or not (dll := _gc_range(pid)):
            continue
        for tid in tids:
            if th := kernel32.OpenThread(0x0040, False, tid):  # THREAD_QUERY_INFORMATION
                start = c_void_p()
                ntdll.NtQueryInformationThread(th, 9, byref(start), ctypes.sizeof(start), None)  # Win32StartAddress
                kernel32.CloseHandle(th)
                if start.value and dll[0] <= start.value < dll[1]:
                    found.add(pid)
                    break
    return found


def _watch_screen():
    """Thread: whether the service runs; while it does, which programs capture (less often: the scan is slow). Every
    SCANS["graphics_capture"] and SCANS["capture_programs"] seconds."""
    global SCREENS, _screen_error
    services, scanned = _capture_services(), -math.inf
    while True:
        start = time.monotonic()
        try:
            if not SCANS["graphics_capture"]["on"] or not _capturing(services):
                SCREENS, scanned = frozenset(), -math.inf
            elif not SCANS["capture_programs"]["on"]:
                SCREENS, scanned = frozenset({("screen", "Windows.Graphics.Capture", 0)}), -math.inf
            elif start - scanned >= SCANS["capture_programs"]["seconds"]:
                SCREENS = frozenset(("screen", "Windows.Graphics.Capture", pid) for pid in _capturers() or {0})
                scanned = time.monotonic()
            _screen_error = None
        except Exception:
            _screen_error = traceback.format_exc()
        if SCANS["graphics_capture"]["on"]:
            _pause("graphics_capture", start)
        else:
            time.sleep(0.5)


def _duplicators():
    """Pids duplicating a monitor now (DXGI Desktop Duplication), from each graphics card's snapshot; no admin needed."""
    found, cards, dev, i = set(), set(), DISPLAY_DEVICEW(cb=ctypes.sizeof(DISPLAY_DEVICEW)), 0
    while user32.EnumDisplayDevicesW(None, i, byref(dev), 0):
        i += 1
        card = OPENADAPTER(name=dev.name)
        if not dev.flags & 1 or gdi32.D3DKMTOpenAdapterFromGdiDisplayName(byref(card)) < 0:  # attached to the desktop
            continue
        try:
            if (luid := (card.luid_low, card.luid_high)) in cards:  # a card driving several monitors lists them all
                continue
            cards.add(luid)
            head = DUPL_HEADER(size=ctypes.sizeof(DUPL_HEADER))
            esc = ESCAPE(adapter=card.adapter, type=10, data=ctypes.addressof(head), size=head.size)  # OUTPUTDUPL_SNAPSHOT
            if gdi32.D3DKMTEscape(byref(esc)) < 0 or not 24 <= head.size <= 1 << 20:  # the first call gives the size
                continue
            buf = ctypes.create_string_buffer(head.size)
            DUPL_HEADER.from_buffer(buf).size = esc.size = head.size
            esc.data = ctypes.addressof(buf)
            if gdi32.D3DKMTEscape(byref(esc)) < 0:
                continue
            head = DUPL_HEADER.from_buffer(buf)
            for k in range(min(head.sources * head.contexts, (head.size - 24) // 56)):
                context = DUPL_CONTEXT.from_buffer(buf, 24 + 56 * k)
                if context.status == 1 and context.pid:  # an active duplication
                    found.add(context.pid)
        finally:
            gdi32.D3DKMTCloseAdapter(byref(UINT(card.adapter)))
    return found


WIN32K = GUID("{8c416c79-d49b-4f01-a467-e56d3aa8234c}")  # Microsoft-Windows-Win32k
DXGKRNL = GUID("{802ec45a-1e99-4b83-9920-87c98277ba9d}")  # Microsoft-Windows-DxgKrnl
_DXGKRNL = bytes(DXGKRNL)  # as EVENT_RECORD.EventHeader.ProviderId holds it
GDI_SESSION, GDI_SECONDS = "on_air", 2  # a program is listed this long after its latest read (ETW: ~1 s late)
# (gdigrab at 10 fps logs ~3 reads a second; ETW delivers them 1-2 s late)
GDI_READS = {}  # pid -> time.monotonic() of its latest GDI read of the screen
GDI_CODE = None  # the Type field a GDI read of the screen logs, learned from our own read
WARNING = None  # why GDI reads are not seen, when they are not; the light logs it once
COPIES = {}  # (pid, thread id) -> time.monotonic() of the thread's latest GDI copy of a window's image
COPY_REASON = None  # the BlockThread Reason a GDI copy of a window logs, learned from our own read
_copy = {"error": 0, "thread": None, "seen": [], "session": None}  # error: enabling DxgKrnl; thread, seen: learning
_TYPE = PROPERTY("Type", 0xFFFFFFFF, 0)


def gdi_read(type_, code):
    """Does a Win32k event 1 with this Type log a GDI read of the screen? code: what our own read logged."""
    return code is not None and type_ == code


def gdi_readers(reads, now):
    """The keys of reads (pids, or (pid, thread id) pairs) seen in the last GDI_SECONDS."""
    return {key for key, at in list(reads.items()) if now - at < GDI_SECONDS}


@ctypes.WINFUNCTYPE(BOOL, HANDLE, ctypes.c_ssize_t)
def _visible(hwnd, found):
    """EnumThreadWindows' callback: note a visible window and stop."""
    if user32.IsWindowVisible(hwnd):
        BOOL.from_address(found).value = 1
        return False
    return True


def _has_window(tid):
    """Does thread tid own a visible top-level window (on this desktop)?"""
    found = BOOL()
    user32.EnumThreadWindows(tid, _visible, ctypes.addressof(found))
    return bool(found.value)


_owners = set()  # (pid, thread id) seen owning a visible window while its copies are listed


def window_copiers(copies, now):
    """The pids that copied a window in the last GDI_SECONDS from a thread owning no visible window: a thread with
    one is a program redrawing its own windows (SumatraPDF while it scrolls), OBS copies from its graphics thread."""
    recent = gdi_readers(copies, now)
    _owners.intersection_update(recent)  # kept while listed: its window may close before its last copies leave
    _owners.update(key for key in recent - _owners if _has_window(key[1]))
    return {pid for pid, _ in recent - _owners}


def _on_copy(record, pid):
    """A DxgKrnl BlockThread event: a thread waited for the graphics kernel, for the Reason in its data."""
    data = c_void_p.from_address(record + 96).value  # EVENT_RECORD.UserData
    if not data or USHORT.from_address(record + 86).value < 4:  # UserDataLength
        return
    reason = ULONG.from_address(data).value
    if pid != os.getpid():
        if reason == COPY_REASON:
            COPIES[pid, ULONG.from_address(record + 8).value] = time.monotonic()  # EventHeader.ThreadId
    elif ULONG.from_address(record + 8).value == _copy["thread"]:  # EventHeader.ThreadId: _learn_copy's read
        _copy["seen"].append((c_uint64.from_address(record + 16).value, reason))  # EventHeader.TimeStamp, FILETIME


@ctypes.WINFUNCTYPE(None, c_void_p)
def _on_event(record):
    """ETW calls this for each Win32k event 1 and DxgKrnl event 103: keep it cheap."""
    global GDI_CODE
    if (event := USHORT.from_address(record + 40).value) == 103:  # EVENT_RECORD.EventHeader.EventDescriptor.Id
        if ctypes.string_at(record + 24, 16) == _DXGKRNL:  # EventHeader.ProviderId
            _on_copy(record, ULONG.from_address(record + 12).value)
        return
    if event != 1:
        return
    value = c_uint64()
    if tdh.TdhGetProperty(record, 0, None, 1, byref(_TYPE), 8, byref(value)):
        return
    pid = ULONG.from_address(record + 12).value  # EventHeader.ProcessId
    if pid == os.getpid():
        if GDI_CODE is None and value.value & 0x80000000:  # a synchronous request: _calibrate's read of the screen
            GDI_CODE = value.value
    elif gdi_read(value.value, GDI_CODE):
        GDI_READS[pid] = time.monotonic()


def _trace_properties():
    return TRACE_PROPERTIES(size=ctypes.sizeof(TRACE_PROPERTIES), clock=1, wnode_flags=0x20000,  # QPC, TRACED_GUID
                            mode=0x100, flush_seconds=1, name_offset=120)  # real time, delivered within a second


def _gdi_start():
    """Start our ETW session on Win32k's events, stopping one a crash left; the Windows error code, 0 if started."""
    handle = c_uint64()
    advapi32.ControlTraceW(0, "cam_mic_tray", byref(_trace_properties()), 1)  # the old name, if a killed run left it
    if (err := advapi32.StartTraceW(byref(handle), GDI_SESSION, byref(_trace_properties()))) == 183:  # already exists
        advapi32.ControlTraceW(0, GDI_SESSION, byref(_trace_properties()), 1)  # EVENT_TRACE_CONTROL_STOP
        err = advapi32.StartTraceW(byref(handle), GDI_SESSION, byref(_trace_properties()))
    if err:
        return err
    ids = EVENT_IDS(keep=1, count=1, id=1)  # only event 1: the others are hundreds a second
    only = FILTER(ctypes.addressof(ids), ctypes.sizeof(ids), 0x80000200)  # EVENT_FILTER_TYPE_EVENT_ID
    for params in (TRACE_PARAMETERS(version=2, filter=ctypes.addressof(only), filters=1), None):  # None: no filter
        if not (err := advapi32.EnableTraceEx2(handle, byref(WIN32K), 1, 5, 0x1400, 0, 0, params)):
            break  # ENABLE_PROVIDER, verbose, keywords window update (0x1000) and audit (0x400)
    else:
        _gdi_stop()
        return err
    _copy["session"] = handle.value
    if _copy["error"] is not None:  # None: turned off, our own copy was not seen
        ids.id = 103  # only BlockThread: DxgKrnl's Base keyword writes thousands of events a second
        _copy["error"] = advapi32.EnableTraceEx2(handle, byref(DXGKRNL), 1, 5, 0x1, 0, 0,
                                                 TRACE_PARAMETERS(version=2, filter=ctypes.addressof(only), filters=1))
    return 0


def _gdi_stop():
    advapi32.ControlTraceW(0, GDI_SESSION, byref(_trace_properties()), 1)


def _watch_gdi():
    """Thread: hand Win32k's events to _on_event; if something stops our session, start it again."""
    while True:
        log = TRACE_LOGFILE(name=GDI_SESSION, mode=0x10000100,  # real time, EVENT_RECORD callback
                            callback=ctypes.cast(_on_event, c_void_p).value)
        if (handle := c_uint64(advapi32.OpenTraceW(byref(log)))).value != 0xFFFFFFFFFFFFFFFF:
            advapi32.ProcessTrace(byref(handle), 1, None, None)  # returns when the session stops
            advapi32.CloseTrace(handle)
        time.sleep(5)
        _gdi_start()


def _now():
    t = c_uint64()
    kernel32.GetSystemTimePreciseAsFileTime(byref(t))
    return t.value  # FILETIME, as ETW stamps our events


def _learn_copy():
    """Read one pixel of a cloaked window of our own (never drawn on the screen, destroyed at once) until _on_copy has
    seen which Reason such a read logs; the reason why copies of windows are not seen, or None."""
    global COPY_REASON
    if _copy["error"]:
        return f"Windows refused the graphics kernel's events (error {_copy['error']})"
    _copy["thread"] = kernel32.GetCurrentThreadId()
    for _ in range(2):
        # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW, WS_POPUP; cloaked (DWMWA_CLOAK): shown to GDI, never on the screen
        hwnd = user32.CreateWindowExW(0x08000080, "STATIC", None, 0x80000000, 0, 0, 8, 8, None, None, None, None)
        cloak = BOOL(1)
        if not hwnd or dwmapi.DwmSetWindowAttribute(hwnd, 13, byref(cloak), 4):
            if hwnd:
                user32.DestroyWindow(hwnd)
            return "a cloaked window could not be made to calibrate"
        user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE: only a shown window has the image GDI reads
        dc = user32.GetDC(hwnd)
        start = _now()
        gdi32.GetPixel(dc, 0, 0)
        end = _now()
        user32.ReleaseDC(hwnd, dc)
        user32.DestroyWindow(hwnd)
        for _ in range(30):  # ETW delivers within ~1 s
            time.sleep(0.1)
            if reasons := [r for t, r in sorted(_copy["seen"]) if start - 10_000 <= t <= end + 10_000]:  # +-1 ms
                COPY_REASON, _copy["thread"] = reasons[0], None
                return None
    _copy["thread"], _copy["error"] = None, None  # off: also when _watch_gdi starts the session again
    advapi32.EnableTraceEx2(_copy["session"], byref(DXGKRNL), 0, 0, 0, 0, 0, None)  # 0: DISABLE_PROVIDER
    return "our own copy of a window was not seen in 6 seconds"


def _calibrate():
    """Thread: read one pixel of the screen each second until _on_event has seen which Type such a read logs."""
    while GDI_CODE is None:
        time.sleep(1)
        screen = user32.GetDC(None)
        gdi32.GetPixel(screen, 0, 0)
        user32.ReleaseDC(None, screen)


PERF_LOG_USERS, ADMINISTRATORS = "S-1-5-32-559", "S-1-5-32-544"  # by SID: Windows translates their names
JOINED = None  # join_perf_log_users(): None not asked, 0 added (counts from the next sign-in), else why not


class SHELLEXECUTEINFO(ctypes.Structure):  # SHELLEXECUTEINFOW
    _fields_ = [("size", DWORD), ("mask", ULONG), ("hwnd", HANDLE), ("verb", LPCWSTR), ("file", LPCWSTR),
                ("parameters", LPCWSTR), ("directory", LPCWSTR), ("show", c_int), ("instance", HANDLE),
                ("idlist", c_void_p), ("class_", LPCWSTR), ("hkey", HANDLE), ("hotkey", DWORD), ("icon", HANDLE),
                ("process", HANDLE)]


assert ctypes.sizeof(SHELLEXECUTEINFO) == 112
shell32.ShellExecuteExW.argtypes = [POINTER(SHELLEXECUTEINFO)]
kernel32.GetCurrentProcess.restype = HANDLE
kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
kernel32.GetExitCodeProcess.argtypes = [HANDLE, POINTER(DWORD)]
kernel32.LocalFree.argtypes = [c_void_p]
advapi32.OpenProcessToken.argtypes = [HANDLE, DWORD, POINTER(HANDLE)]
advapi32.GetTokenInformation.argtypes = [HANDLE, c_int, c_void_p, DWORD, POINTER(DWORD)]
advapi32.ConvertSidToStringSidW.argtypes = [c_void_p, POINTER(c_void_p)]
advapi32.ConvertStringSidToSidW.argtypes = [LPCWSTR, POINTER(c_void_p)]
advapi32.CheckTokenMembership.argtypes = [HANDLE, c_void_p, POINTER(BOOL)]


def in_group(sid):
    """Whether this process's token holds the group: joined before the latest sign-in, directly or through another
    group (INTERACTIVE, for one); Administrators only when the light runs elevated."""
    group, member = c_void_p(), BOOL()
    if not advapi32.ConvertStringSidToSidW(sid, byref(group)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not advapi32.CheckTokenMembership(None, group, byref(member)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.LocalFree(group)
    return bool(member.value)


def user_sid():
    """The SID of the account the light runs as, such as S-1-5-21-...-1001."""
    token, user, size, text = HANDLE(), ctypes.create_string_buffer(256), DWORD(), c_void_p()
    advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x8, byref(token))  # TOKEN_QUERY
    try:
        if not advapi32.GetTokenInformation(token, 1, user, 256, byref(size)):  # TokenUser: the SID's address, the SID
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(token)
    advapi32.ConvertSidToStringSidW(c_void_p.from_buffer(user), byref(text))
    try:
        return ctypes.wstring_at(text.value)
    finally:
        kernel32.LocalFree(text)


def join_perf_log_users(hwnd=None):
    """Add this account to Performance Log Users through Windows' administrator prompt (UAC), which shows over the
    window hwnd. Waits for the answer, so call it outside the interface's thread; JOINED gets the outcome: 0 added or
    already a member, 1223 the prompt refused, else an error code."""
    global JOINED
    # the SID is ours: an administrator approving for a standard account runs the command as the administrator
    script = (f"try {{ Add-LocalGroupMember -SID {PERF_LOG_USERS} -Member {user_sid()} -ErrorAction Stop }} "
              "catch { if ($_.FullyQualifiedErrorId -notlike 'MemberExists*') { exit 1 } }")
    comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)  # ShellExecuteEx may use COM
    info = SHELLEXECUTEINFO(size=ctypes.sizeof(SHELLEXECUTEINFO), mask=0x40, hwnd=hwnd, verb="runas",  # NOCLOSEPROCESS
                            file="powershell.exe", show=0,  # SW_HIDE
                            parameters="-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand "
                                       + base64.b64encode(script.encode("utf-16-le")).decode())
    if not shell32.ShellExecuteExW(byref(info)):
        JOINED = ctypes.get_last_error()
        return
    kernel32.WaitForSingleObject(info.process, 0xFFFFFFFF)
    code = DWORD()
    kernel32.GetExitCodeProcess(info.process, byref(code))
    kernel32.CloseHandle(info.process)
    JOINED = code.value


KS = frozenset()  # {("microphone", device name, pid)}: the kernel-streaming recordings of the latest scan
_ks_error = None
_ks_hung = set()  # pids whose handles kept a scan waiting: not read again
_file_type = None  # the ObjectTypeIndex of File objects in handle tables
_KS_CAPTURE, _KS_AUDIO = GUID("{65E8773D-8F56-11D0-A3B9-00A0C9223196}"), GUID("{6994AD04-93EF-11D0-A3CC-00A0C9223196}")
_KS_PIN, _KS_CONNECTION = GUID("{8C134960-51AD-11CF-878A-94F801C10000}"), GUID("{1D58C920-AC9B-11CF-A5D6-28DB04C10000}")


class KSPROPERTY(ctypes.Structure):
    _fields_ = [("set", GUID), ("id", ULONG), ("flags", ULONG)]


class KSP_PIN(ctypes.Structure):
    _fields_ = [("property", KSPROPERTY), ("pin", ULONG), ("reserved", ULONG)]


class OVERLAPPED(ctypes.Structure):
    _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t), ("offset", DWORD),
                ("offset_high", DWORD), ("event", HANDLE)]


class IO_STATUS_BLOCK(ctypes.Structure):
    _fields_ = [("status", c_void_p), ("information", ctypes.c_size_t)]


class DEVPROPKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", ULONG)]


_IF_NAME = DEVPROPKEY(GUID("{026e516e-b814-414b-83cd-856d6fef4822}"), 2)  # DEVPKEY_DeviceInterface_FriendlyName
_INSTANCE = DEVPROPKEY(GUID("{78c34fc8-104a-4aca-9ea4-524d52996e57}"), 256)  # DEVPKEY_Device_InstanceId
_DEV_NAME = DEVPROPKEY(GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14)  # DEVPKEY_Device_FriendlyName
_DEV_DESC = DEVPROPKEY(GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 2)  # DEVPKEY_Device_DeviceDesc
cfgmgr32 = ctypes.WinDLL("cfgmgr32")
ntdll.NtQueryInformationProcess.argtypes = ntdll.NtQueryObject.argtypes = [HANDLE, ULONG, c_void_p, ULONG, POINTER(ULONG)]
ntdll.NtQueryVolumeInformationFile.argtypes = [HANDLE, POINTER(IO_STATUS_BLOCK), c_void_p, ULONG, ULONG]
ntdll.NtQueryInformationProcess.restype = ntdll.NtQueryObject.restype = ntdll.NtQueryVolumeInformationFile.restype = LONG
kernel32.DuplicateHandle.argtypes = [HANDLE, HANDLE, HANDLE, POINTER(HANDLE), DWORD, BOOL, DWORD]
kernel32.DeviceIoControl.argtypes = [HANDLE, DWORD, c_void_p, DWORD, c_void_p, DWORD, POINTER(DWORD), POINTER(OVERLAPPED)]
kernel32.CreateEventW.restype = HANDLE
kernel32.GetOverlappedResult.argtypes = [HANDLE, POINTER(OVERLAPPED), POINTER(DWORD), BOOL]
kernel32.CancelIoEx.argtypes = [HANDLE, POINTER(OVERLAPPED)]
kernel32.GetProcessHandleCount.argtypes = [HANDLE, POINTER(DWORD)]
kernel32.QueryDosDeviceW.argtypes = [LPCWSTR, LPWSTR, DWORD]


def _ks_number(h, prop, size=4, index=0):
    """A ULONG of an IOCTL_KS_PROPERTY get on handle h (the index-th, of size bytes), or None; a driver that takes over
    a second is cancelled."""
    out, got, ov = ctypes.create_string_buffer(size), DWORD(), OVERLAPPED()
    ov.event = kernel32.CreateEventW(None, True, False, None)
    try:
        ok = kernel32.DeviceIoControl(h, 0x2F0003, byref(prop), ctypes.sizeof(prop), out, size, byref(got), byref(ov))
        if not ok and ctypes.get_last_error() == 997:  # ERROR_IO_PENDING
            if kernel32.WaitForSingleObject(ov.event, 1000):
                kernel32.CancelIoEx(h, byref(ov))
            ok = kernel32.GetOverlappedResult(h, byref(ov), byref(got), True)
        end = 4 * index + 4
        return int.from_bytes(out.raw[end - 4:end], "little") if ok and got.value >= end else None
    finally:
        kernel32.CloseHandle(ov.event)


def _pin_number(h, prop_id, pin, size=4, index=0):  # KSPROPERTY_PIN_*, GET
    return _ks_number(h, KSP_PIN(KSPROPERTY(_KS_PIN, prop_id, 1), pin, 0), size, index)


def capture_pin_open(pins):
    """Whether a filter has a capture pin open: of its pin factories, as (dataflow, communication, current instances),
    one whose data flows out of the filter (KSPIN_DATAFLOW_OUT = 2) to a client (KSPIN_COMMUNICATION_SINK = 1 or
    BOTH = 3) with an instance."""
    return any(flow == 2 and comm in (1, 3) and current for flow, comm, current in pins)


def _filter_pins(h):
    """(dataflow, communication, current instances) of each pin factory of the filter handle h."""
    return [(_pin_number(h, 2, pin), _pin_number(h, 7, pin), _pin_number(h, 0, pin, 8, 1))  # DATAFLOW, COMMUNICATION,
            for pin in range(min(_pin_number(h, 1, 0) or 0, 64))]                         # CINSTANCES; of CTYPES


def _handles(process, type_index=None):
    """(value, access, object type index) of the handles of a process (NtQueryInformationProcess,
    ProcessHandleInformation), only those of type type_index if given; or []."""
    size = 0x8000
    while size < 1 << 26:
        buf, need = ctypes.create_string_buffer(size), ULONG()
        status = ntdll.NtQueryInformationProcess(process, 51, buf, size, byref(need))
        if status == -0x3FFFFFFC:  # STATUS_INFO_LENGTH_MISMATCH
            size = max(size * 2, need.value + 0x1000)
            continue
        if status:
            return []
        # a 16-byte header (the count), then PROCESS_HANDLE_TABLE_ENTRY_INFO of 40 bytes: HandleValue, HandleCount,
        # PointerCount (8 bytes each), GrantedAccess, ObjectTypeIndex, HandleAttributes, Reserved (4 each); read
        # as raw numbers, since one ctypes object per handle cost 0.05 s per scan of all processes
        raw = buf.raw[:16 + 40 * ctypes.c_size_t.from_buffer(buf).value]
        words, quads = memoryview(raw).cast("I"), memoryview(raw).cast("Q")
        return [(quads[2 + 5 * i], words[10 + 10 * i], kind) for i, kind in enumerate(words[11::10].tolist())
                if type_index in (None, kind)]
    return []


def _duplicate(process, value):
    copy = HANDLE()
    return copy if kernel32.DuplicateHandle(process, value, kernel32.GetCurrentProcess(), byref(copy), 0, False, 2) else None


def _ks_device(h):
    """The NT name of the device the file handle h is open on, if a kernel-streaming or sound device (else None)."""
    io, info = IO_STATUS_BLOCK(), (ULONG * 2)()
    if ntdll.NtQueryVolumeInformationFile(h, byref(io), info, 8, 4) or info[0] not in (0x1D, 0x22, 0x2F):
        return None  # FileFsDeviceInformation; FILE_DEVICE_SOUND, _UNKNOWN (USB audio), _KS
    return _object_name(h)


def _object_name(h):
    """The NT name of the object handle h is open on, or None (unnamed, or not readable)."""
    buf = ctypes.create_string_buffer(0x1000)
    if ntdll.NtQueryObject(h, 1, buf, 0x1000, None):  # ObjectNameInformation: a UNICODE_STRING, then its text
        return None
    length, text = ctypes.c_ushort.from_buffer(buf).value, c_void_p.from_buffer(buf, 8).value
    return ctypes.wstring_at(text, length // 2) if text else None


def _interfaces(category):
    size = ULONG()
    cfgmgr32.CM_Get_Device_Interface_List_SizeW(byref(size), byref(category), None, 0)
    buf = create_unicode_buffer(size.value + 1)
    if cfgmgr32.CM_Get_Device_Interface_ListW(byref(category), None, buf, size.value + 1, 0):
        return []
    return [path for path in buf[:size.value].split("\0") if path]


def _text(get, *args):
    kind, size, buf = ULONG(), ULONG(2048), ctypes.create_string_buffer(2048)
    return None if get(*args, byref(kind), buf, byref(size), 0) else ctypes.wstring_at(buf)


def _ks_devices():
    """NT device name -> friendly name, for the devices of the audio capture filters (in KSCATEGORY_CAPTURE and in
    KSCATEGORY_AUDIO: a webcam's filter is a capture one too): the filter's name if the device's filters have one
    name, else the device's."""
    def filter_of(path):  # the path holds the category's GUID: \\?\<device instance>#{category}\<reference>
        return path.lower().split("#{")[0] + path.lower().rsplit("}", 1)[-1]

    audio, target, names, paths = {filter_of(p) for p in _interfaces(_KS_AUDIO)}, create_unicode_buffer(1024), {}, {}
    for path in _interfaces(_KS_CAPTURE):
        if filter_of(path) in audio and kernel32.QueryDosDeviceW(path[4:].split("\\")[0], target, 1024):
            names.setdefault(target.value, set()).add(_text(cfgmgr32.CM_Get_Device_Interface_PropertyW, path, byref(_IF_NAME)))
            paths.setdefault(target.value, path)
    out = {}
    for dev, found in names.items():
        node = DWORD()
        instance = _text(cfgmgr32.CM_Get_Device_Interface_PropertyW, paths[dev], byref(_INSTANCE))
        own = (instance and not cfgmgr32.CM_Locate_DevNodeW(byref(node), instance, 0)
               and (_text(cfgmgr32.CM_Get_DevNode_PropertyW, node, byref(_DEV_NAME))
                    or _text(cfgmgr32.CM_Get_DevNode_PropertyW, node, byref(_DEV_DESC))))
        out[dev] = (found.pop() if len(found) == 1 and None not in found else own) or "a sound card (kernel streaming)"
    return out


def _file_type_index():
    with open(__file__, "rb") as f:
        mine = msvcrt.get_osfhandle(f.fileno())
        return next((kind for value, _, kind in _handles(kernel32.GetCurrentProcess()) if value == mine), None)


VCAM_QUEUE = "\\BaseNamedObjects\\OBSVirtualCamVideo"  # OBS's virtual camera frames (win-dshow/shared-memory-queue.c)
_section_type = None  # the ObjectTypeIndex of Section objects in handle tables
_vcam = {"cache": {}, "emptied": -math.inf}  # what _vcam_scan kept of each process, and when it was last emptied
kernel32.CreateFileMappingW.restype = HANDLE
kernel32.CreateFileMappingW.argtypes = [HANDLE, c_void_p, DWORD, DWORD, DWORD, LPCWSTR]


def _section_type_index():
    mine = kernel32.CreateFileMappingW(HANDLE(-1), None, 4, 0, 4096, None)  # an unnamed PAGE_READWRITE section of ours
    try:
        return next((kind for value, _, kind in _handles(kernel32.GetCurrentProcess()) if value == mine), None)
    finally:
        kernel32.CloseHandle(mine)


def _vcam_scan(cache, queue=VCAM_QUEUE):
    """The pids of the programs reading OBS's virtual camera: those with a read-only handle on the section whose name
    ends with queue (OBS's own handle has full access). cache: pid -> (handle count, {(handle value, access): whether
    it is on that section}) of the earlier scans, so that only new handles are copied and named."""
    global _section_type
    if _section_type is None:
        _section_type = _section_type_index()
    pids, got, found = (DWORD * 8192)(), DWORD(), set()
    psapi.EnumProcesses(pids, ctypes.sizeof(pids), byref(got))
    alive = set(pids[:got.value // 4]) - {0, os.getpid()}
    for pid in cache.keys() - alive:
        del cache[pid]
    for pid in alive:
        if not (process := kernel32.OpenProcess(0x0440, False, pid)):  # QUERY_INFORMATION | DUP_HANDLE
            continue
        try:
            count, (old_count, old) = DWORD(), cache.get(pid, (None, {}))
            if (kernel32.GetProcessHandleCount(process, byref(count)) and count.value == old_count
                    and not any(old.values())):
                continue  # the same handles as before, none on the queue (the shortcut in _vcam_readers)
            seen = {}
            for value, access, _ in _handles(process, _section_type):
                if access != 4:  # SECTION_MAP_READ alone: FILE_MAP_READ, as OBS's filter opens the queue
                    continue
                key = (value, access)
                if key not in old and (h := _duplicate(process, value)):
                    try:
                        seen[key] = (_object_name(h) or "").endswith(queue)
                    finally:
                        kernel32.CloseHandle(h)
                else:
                    seen[key] = old.get(key, False)
            cache[pid] = count.value, seen
            if any(seen.values()):
                found.add(pid)
        finally:
            kernel32.CloseHandle(process)
    return found


def _vcam_readers():
    """{("webcam", "OBS Virtual Camera", pid)}: the programs reading OBS's virtual camera now. Its DirectShow filter
    runs inside the reading program, so the camera monitor does not see it; it keeps OBS's frame queue open, read
    only, while it streams, and closes it when the stream or OBS's virtual camera stops."""
    # shortcut: a program whose handle count stays the same is not read again, so one that opens the queue while
    # closing as many other handles shows at its next count change, or when the cache is emptied, every 30 s
    if time.monotonic() - _vcam["emptied"] >= 30:
        _vcam.update(cache={}, emptied=time.monotonic())
    return {("webcam", "OBS Virtual Camera", pid) for pid in _vcam_scan(_vcam["cache"])}


def _process_ks(pid, devices, known=None):
    """(the devices on which process pid has a kernel-streaming pin running (KSPROPERTY_CONNECTION_STATE =
    KSSTATE_RUN) while one of its filter handles on the same device (where that property fails) shows a capture pin
    open, what to keep for the next scan). known: what the earlier scan kept, (handle count, {(handle value, access):
    the handle's device, None if not an audio capture filter's}), so that only new handles are copied and asked."""
    running, capturing = set(), set()
    if not (process := kernel32.OpenProcess(0x0440, False, pid)):  # QUERY_INFORMATION | DUP_HANDLE
        return set(), None
    try:
        count, (old_count, old) = DWORD(), known or (None, {})
        if kernel32.GetProcessHandleCount(process, byref(count)) and count.value == old_count:
            # shortcut: a process whose handle count is the same is taken to hold the same handles, and only those on
            # audio capture devices are asked again; as many closed as opened between two scans are seen when the
            # cache is emptied, every 30 s. Reading every table each time cost 0.12-0.2 s of processor per scan
            keys, seen = [key for key, dev in old.items() if dev in devices], old
        else:
            keys, seen = [(value, access) for value, access, _ in _handles(process, _file_type)], {}
        for key in keys:
            if key in old and old[key] not in devices:
                seen[key] = old[key]
            elif h := _duplicate(process, key[0]):
                try:
                    seen[key] = dev = old[key] if key in old else _ks_device(h)
                    if dev in devices:
                        if (state := _ks_number(h, KSPROPERTY(_KS_CONNECTION, 0, 1))) == 3:
                            running.add(dev)
                        elif state is None and capture_pin_open(_filter_pins(h)):
                            capturing.add(dev)
                finally:
                    kernel32.CloseHandle(h)
        return running & capturing, (count.value, seen)
    finally:
        kernel32.CloseHandle(process)


def _ks_scan(now, cache, devices=None):
    """{("microphone", device name, pid)}: the kernel-streaming recordings of the processes this account can read;
    now["pid"] is the process being read; cache: pid -> what _process_ks kept of it; devices: those of _ks_devices(),
    read again if not given."""
    global _file_type
    if _file_type is None:
        _file_type = _file_type_index()
    devices, found, pids, got = _ks_devices() if devices is None else devices, set(), (DWORD * 8192)(), DWORD()
    psapi.EnumProcesses(pids, ctypes.sizeof(pids), byref(got))
    alive = set(pids[:got.value // 4])
    for pid in cache.keys() - alive:
        del cache[pid]
    for pid in alive - {0, os.getpid()} - _ks_hung:
        now["pid"] = pid
        recording, cache[pid] = _process_ks(pid, devices, cache.get(pid))
        found |= {("microphone", devices[dev], pid) for dev in recording}
    return found


def _watch_ks():
    """Thread: the kernel-streaming recordings, every SCANS["kernel_streaming"] seconds. A query on a synchronous
    handle waits as long as the program's own I/O on it (a pipe being read), so each scan runs in a thread of its own:
    one that has not ended in 5 s is left waiting, and the program it was reading is not read again."""
    global KS, _ks_error
    emptied = -math.inf
    while True:
        if not SCANS["kernel_streaming"]["on"]:
            KS, _ks_error = frozenset(), None
            time.sleep(0.5)
            continue
        # shortcut: a handle closed and its value reused with the same access between two scans keeps the old
        # handle's device, and a sound card plugged in is not seen, until the cache is emptied and the devices read
        # again, every 30 s; ask every handle and device each time if it matters
        if (start := time.monotonic()) - emptied >= 30:
            cache, devices, emptied = {}, {}, start
        result, now = [], {"pid": None}

        def scan(cache=cache, devices=devices):
            try:
                if not devices:
                    devices.update(_ks_devices())
                result.append(_ks_scan(now, cache, devices))
            except Exception:
                result.append(traceback.format_exc())

        thread = threading.Thread(target=scan, daemon=True)
        thread.start()
        thread.join(5)
        if not result:
            _ks_hung.add(now["pid"])  # shortcut: kept by pid, so a later process with that pid is not read; rare
            cache = {}  # the stuck scan still holds the old one
        elif isinstance(result[0], str):
            _ks_error = result[0]
        else:
            KS, _ks_error = frozenset(result[0]), None
        _pause("kernel_streaming", start)


_mic_names = {}  # endpoint id -> friendly name


def _capture_endpoints():
    enum = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
    endpoints = enum.EnumAudioEndpoints(EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value)
    return [endpoints.Item(i) for i in range(endpoints.GetCount())]


def sessions():
    """{(kind, device name, pid)}: every capture stream, camera stream and screen capture running now."""
    if _screen_error:
        raise RuntimeError("screen capture watch: " + _screen_error)
    if _ks_error:
        raise RuntimeError("kernel streaming watch: " + _ks_error)
    out = set(CAMS) | SCREENS | KS | _every("audio_sessions", _audio_sessions)
    out |= _every("desktop_duplication", lambda: {("screen", "Desktop Duplication", pid) for pid in _duplicators()})
    out |= _every("virtual_camera", _vcam_readers)
    now = time.monotonic()
    out |= {("screen", "GDI", pid) for pid in gdi_readers(GDI_READS, now)}
    out |= {("screen", "GDI window copy", pid) for pid in window_copiers(COPIES, now)}
    return out


def _audio_sessions():
    """{("microphone", device name, pid)}: the Active audio sessions of every capture endpoint."""
    out = set()
    for dev in _capture_endpoints():
        dev_id = dev.GetId()
        if dev_id not in _mic_names:
            _mic_names[dev_id] = AudioUtilities.CreateDevice(dev).FriendlyName
        manager = dev.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None)
        streams = manager.QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
        for j in range(streams.GetCount()):
            s = streams.GetSession(j).QueryInterface(IAudioSessionControl2)
            if s.GetState() == 1 and s.GetProcessId():  # AudioSessionStateActive; pid 0 = system sounds
                out.add(("microphone", _mic_names[dev_id], s.GetProcessId()))
    return out


def program(pid):
    if not pid:
        return "unknown program (elevated, or another user's)"
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return f"PID {pid}"
    try:
        buf, size = create_unicode_buffer(1024), ULONG(1024)
        return buf.value if kernel32.QueryFullProcessImageNameW(h, 0, buf, byref(size)) else f"PID {pid}"
    finally:
        kernel32.CloseHandle(h)


def idle_seconds(fresh=True):  # always read now: one call, no process to start
    """Seconds since the last mouse, keyboard or touch input in this session."""
    info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO))
    if not user32.GetLastInputInfo(byref(info)):
        return None
    return ((kernel32.GetTickCount() - info.time) & 0xFFFFFFFF) / 1000  # both wrap after 49.7 days


wtsapi32 = ctypes.WinDLL("wtsapi32")
wtsapi32.WTSQuerySessionInformationW.argtypes = [HANDLE, DWORD, c_int, POINTER(c_void_p), POINTER(DWORD)]
wtsapi32.WTSFreeMemory.argtypes = [c_void_p]


def away():
    """What hides the session now: "screensaver" while a screensaver runs, "lock" while the session is locked."""
    states, running, info, size = set(), BOOL(), c_void_p(), DWORD()
    if user32.SystemParametersInfoW(0x72, 0, byref(running), 0) and running:  # SPI_GETSCREENSAVERRUNNING
        states.add("screensaver")
    if wtsapi32.WTSQuerySessionInformationW(None, 0xFFFFFFFF, 25, byref(info), byref(size)):  # this session's WTSINFOEXW
        try:  # Level, then (8-byte aligned) SessionId, SessionState, SessionFlags: 0 locked, 1 unlocked
            if ctypes.c_long.from_address(info.value + 16).value == 0:
                states.add("lock")
        finally:
            wtsapi32.WTSFreeMemory(info)
    return states


def unmute_microphones(ids):
    """Unmute the microphones an older version muted when it turned everything off."""
    for dev in AudioUtilities.GetAllDevices(EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value):
        if dev.id in ids:
            dev.EndpointVolume.SetMute(0, None)


def play(path):
    """Play a WAV file without waiting."""
    winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)


def close_program(pid):
    """End the process (TerminateProcess); return why not, or None once done."""
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as e:
        return str(e)
    return None


def promote(tooltip):
    """Keep our tray icons out of the overflow area: every entry Explorer created for them."""
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\NotifyIconSettings") as key:
        for i in range(winreg.QueryInfoKey(key)[0]):
            with winreg.OpenKey(key, winreg.EnumKey(key, i), 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                try:
                    if winreg.QueryValueEx(k, "InitialTooltip")[0] != tooltip:
                        continue
                except OSError:
                    continue
                winreg.SetValueEx(k, "IsPromoted", 0, winreg.REG_DWORD, 1)
