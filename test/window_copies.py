# /// script
# requires-python = ">=3.12"
# dependencies = ["pycaw", "comtypes"]
# ///
"""Windows: watch every GDI copy of a window across the system (the graphics kernel's event 103 with the Reason our
own 1-pixel read of a window logs), and show for each copying thread its visible windows and whether the light counts
it: only a thread owning no visible window counts (backend_windows.window_copiers).

    uv run --script test/window_copies.py [SECONDS]
    uv run --script test/window_copies.py SECONDS --desktop COMMAND [ARGUMENT...]

--desktop runs COMMAND and the watch on a desktop of their own, which is never shown, so the program tested opens
no window on yours (SumatraPDF, say, with its own -appdata folder, driven by posted messages). Two catches: OBS's
Window Capture copies nothing there, and the light, which runs on your desktop, cannot see that desktop's windows, so
it counts every copy made there. Needs what the light's GDI watch needs: your account in Performance Log Users, or
administrator rights."""
import collections
import ctypes
import subprocess
import sys
import threading
import time
from ctypes import byref, c_uint64, c_void_p, wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import backend_windows as b  # noqa: E402

SESSION, DESKTOP = "on_air_watch", "on_air_watch_desktop"
user32 = b.user32
user32.GetClassNameW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, ctypes.c_int]
ENUM = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.LPARAM)
events = []  # (pid, thread id, reason) of every event 103


@ctypes.WINFUNCTYPE(None, c_void_p)
def on_event(record):
    data = c_void_p.from_address(record + 96).value  # EVENT_RECORD.UserData
    if b.USHORT.from_address(record + 40).value == 103 and data and b.USHORT.from_address(record + 86).value >= 4:
        events.append((b.ULONG.from_address(record + 12).value, b.ULONG.from_address(record + 8).value,
                       b.ULONG.from_address(data).value))


def windows(tid):
    """The classes of the visible top-level windows thread tid owns on this desktop."""
    found, name = [], ctypes.create_unicode_buffer(256)
    user32.EnumThreadWindows(tid, ENUM(lambda h, _: found.append(h) or True), 0)
    classes = collections.Counter()
    for h in found:
        if user32.IsWindowVisible(h):
            user32.GetClassNameW(h, name, 256)
            classes[name.value] += 1
    return dict(classes)


def watch(seconds):
    handle = c_uint64()
    b.advapi32.ControlTraceW(0, SESSION, byref(b._trace_properties()), 1)  # one a killed run left
    if err := b.advapi32.StartTraceW(byref(handle), SESSION, byref(b._trace_properties())):
        sys.exit(f"Windows refused the event trace (error {err}): see the light's settings, Performance Log Users")
    ids = b.EVENT_IDS(keep=1, count=1, id=103)
    only = b.FILTER(ctypes.addressof(ids), ctypes.sizeof(ids), 0x80000200)
    try:
        if err := b.advapi32.EnableTraceEx2(handle, byref(b.DXGKRNL), 1, 5, 0x1, 0, 0,
                                            b.TRACE_PARAMETERS(version=2, filter=ctypes.addressof(only), filters=1)):
            sys.exit(f"Windows refused the graphics kernel's events (error {err})")
        log = b.TRACE_LOGFILE(name=SESSION, mode=0x10000100, callback=ctypes.cast(on_event, c_void_p).value)
        trace = c_uint64(b.advapi32.OpenTraceW(byref(log)))
        threading.Thread(target=lambda: b.advapi32.ProcessTrace(byref(trace), 1, None, None), daemon=True).start()
        time.sleep(1)
        # the Reason a copy logs: the commonest one of our own thread while it reads a window of ours 20 times
        me, tid = b.os.getpid(), b.kernel32.GetCurrentThreadId()
        hwnd = user32.CreateWindowExW(0x08000080, "STATIC", None, 0x80000000, 0, 0, 8, 8, None, None, None, None)
        b.dwmapi.DwmSetWindowAttribute(hwnd, 13, byref(wintypes.BOOL(1)), 4)  # cloaked: never on the screen
        user32.ShowWindow(hwnd, 4)
        for _ in range(20):
            dc = user32.GetDC(hwnd)
            b.gdi32.GetPixel(dc, 0, 0)
            user32.ReleaseDC(hwnd, dc)
            time.sleep(0.02)
        user32.DestroyWindow(hwnd)
        time.sleep(2)  # events arrive about a second late
        own = collections.Counter(r for p, t, r in events if p == me and t == tid)
        if not own:
            sys.exit("our own copy of a window was not seen")
        reason = own.most_common(1)[0][0]
        print(f"copies log Reason {reason:#x}; watching for {seconds:g} s", flush=True)
        seen, total, verdicts = len(events), collections.Counter(), {}
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            time.sleep(1)
            new, seen = events[seen:], len(events)
            for (pid, thread), n in sorted(collections.Counter((p, t) for p, t, r in new if r == reason
                                                                and p != me).items()):
                if (pid, thread) not in verdicts:  # judged once, while the thread still runs
                    owned = windows(thread)
                    verdicts[pid, thread] = owned, "left out" if owned else "COUNTED"
                owned, verdict = verdicts[pid, thread]
                total[pid, thread] += n
                print(f"{time.strftime('%H:%M:%S')} {Path(b.program(pid)).name} pid {pid} thread {thread}: {n}/s, "
                      f"{verdict}; visible windows {owned or 'none'}", flush=True)
        print("total (program, pid, thread, copies, the light):", flush=True)
        for (pid, thread), n in total.most_common():
            print(f"  {Path(b.program(pid)).name} {pid} {thread} {n} {verdicts[pid, thread][1]}", flush=True)
    finally:
        b.advapi32.ControlTraceW(0, SESSION, byref(b._trace_properties()), 1)


class STARTUPINFO(ctypes.Structure):  # STARTUPINFOW
    _fields_ = [("cb", wintypes.DWORD), ("reserved", wintypes.LPWSTR), ("desktop", wintypes.LPWSTR),
                ("title", wintypes.LPWSTR), ("rest", wintypes.DWORD * 7), ("flags", wintypes.DWORD),
                ("show", wintypes.WORD), ("r2", wintypes.WORD), ("r3", c_void_p), ("handles", wintypes.HANDLE * 3)]


assert ctypes.sizeof(STARTUPINFO) == 104


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE), ("pid", wintypes.DWORD),
                ("tid", wintypes.DWORD)]


def on_desktop(seconds, command, log):
    """Run the watch (output to log) and command on a desktop of their own; end command when the watch ends."""
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    b.kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, c_void_p, wintypes.DWORD, wintypes.DWORD,
                                      c_void_p]
    if not (desk := user32.CreateDesktopW(DESKTOP, None, None, 0, 0x10000000, None)):  # GENERIC_ALL
        sys.exit(f"no desktop (error {ctypes.GetLastError()})")
    started = []
    try:
        for line in ([sys.executable, "-X", "utf8", __file__, str(seconds), "--log", log], command):
            si, pi = STARTUPINFO(cb=ctypes.sizeof(STARTUPINFO), desktop=DESKTOP), PROCESS_INFORMATION()
            if not b.kernel32.CreateProcessW(None, ctypes.create_unicode_buffer(subprocess.list2cmdline(line)), None,
                                             None, False, 0x08000000, None, None, byref(si), byref(pi)):
                sys.exit(f"could not start {line[0]} (error {ctypes.GetLastError()})")
            started.append(pi)
        b.kernel32.WaitForSingleObject(started[0].process, int((seconds + 30) * 1000))
    finally:
        for pi in reversed(started):  # the command first: it may outlive the watch
            b.kernel32.TerminateProcess(pi.process, 1)
            b.kernel32.CloseHandle(pi.process)
            b.kernel32.CloseHandle(pi.thread)
        user32.CloseDesktop(desk)
    print(Path(log).read_text(encoding="utf-8"), end="")


if __name__ == "__main__":
    args = sys.argv[1:]
    seconds = float(args.pop(0)) if args and not args[0].startswith("--") else 60
    if args[:1] == ["--log"]:
        sys.stdout = open(args[1], "w", encoding="utf-8", buffering=1)
        watch(seconds)
    elif args[:1] == ["--desktop"] and args[1:]:
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            on_desktop(seconds, args[1:], str(Path(folder) / "watch.log"))
    elif not args:
        watch(seconds)
    else:
        sys.exit(__doc__)
