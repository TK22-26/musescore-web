"""Ask the MuseScore of one instance to close, the way closing its window would.

The session manager stops an instance whose tab has gone (after the grace
period), one the user closes from the instance list, and every instance when the
container stops. MuseScore has no handler for SIGTERM: a signal ends it without
saving its workspaces or session. A window close does both, and for a score with
unsaved changes MuseScore asks whether to save it instead of closing; its
autosave then stays in place for recovery.

This program finds the MuseScore processes of the instance (those running
MuseScore's executable whose environment carries MSW_INSTANCE_ID), connects to the instance's X display with the
instance's own Xauthority (both from that environment), sends WM_DELETE_WINDOW
to MuseScore's visible top-level windows, and waits for the processes to exit.

Exit status: 0 when no MuseScore of the instance is running (any more), 1 when
one is still running at the deadline, 2 on an error (reported on stderr).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

# What a MuseScore process runs (the image build checks it is there). Its name in /proc/PID/comm is
# no use: MuseScore names its main thread "main", and that is the process's name.
MUSESCORE_EXECUTABLE = "/opt/musescore/bin/mscore4portable"
INSTANCE_ID = re.compile(r"^[0-9a-f]{32}$")
POLL_SECONDS = 0.2

# Xlib constants (X11/X.h)
CLIENT_MESSAGE = 33
IS_VIEWABLE = 2
ANY_PROPERTY_TYPE = 0
SUCCESS = 0
NO_EVENT_MASK = 0
CURRENT_TIME = 0


class CloseError(RuntimeError):
    """The instance cannot be asked to close, with a message for the log."""


@dataclass(frozen=True)
class MuseScoreProcess:
    pid: int
    display: str
    xauthority: str


def read_environ(entry: Path) -> dict[str, str] | None:
    """The environment of the process whose /proc entry this is, or None if it has gone or is not
    ours."""
    try:
        raw = (entry / "environ").read_bytes()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    env: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        name, sep, value = entry.partition(b"=")
        if sep:
            env[name.decode(errors="replace")] = value.decode(errors="replace")
    return env


def musescore_processes(instance_id: str, proc: Path = Path("/proc")) -> list[MuseScoreProcess]:
    """MuseScore processes running in the instance's session."""
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            executable = os.readlink(entry / "exe")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue  # gone, a zombie, or not ours
        if executable != MUSESCORE_EXECUTABLE:
            continue
        env = read_environ(entry)
        if env is None or env.get("MSW_INSTANCE_ID") != instance_id:
            continue
        display = env.get("DISPLAY", "")
        xauthority = env.get("XAUTHORITY", "")
        if not display or not xauthority:
            raise CloseError(f"MuseScore process {entry.name} has no DISPLAY or XAUTHORITY in its environment")
        found.append(MuseScoreProcess(int(entry.name), display, xauthority))
    return found


class XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int), ("y", ctypes.c_int),
        ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("border_width", ctypes.c_int), ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p), ("root", ctypes.c_ulong),
        ("class_", ctypes.c_int), ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int), ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong), ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int), ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int), ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long), ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long), ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int), ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int), ("data", ctypes.c_long * 5),
    ]


class XEvent(ctypes.Union):
    _fields_ = [("xclient", XClientMessageEvent), ("pad", ctypes.c_long * 24)]


def load_xlib() -> ctypes.CDLL:
    name = ctypes.util.find_library("X11")
    if name is None:
        raise CloseError("libX11 is not installed")
    xlib = ctypes.CDLL(name)
    xlib.XOpenDisplay.restype = ctypes.c_void_p
    xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    xlib.XDefaultRootWindow.restype = ctypes.c_ulong
    xlib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    xlib.XInternAtom.restype = ctypes.c_ulong
    xlib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    xlib.XQueryTree.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)), ctypes.POINTER(ctypes.c_uint),
    ]
    xlib.XGetWindowProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long, ctypes.c_int,
        ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
    ]
    xlib.XGetWMProtocols.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
        ctypes.POINTER(ctypes.c_int),
    ]
    xlib.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(XWindowAttributes)]
    xlib.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.POINTER(XEvent)]
    xlib.XFree.argtypes = [ctypes.c_void_p]
    xlib.XFlush.argtypes = [ctypes.c_void_p]
    xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    xlib.XSetErrorHandler.restype = ctypes.c_void_p
    return xlib


# A window can disappear while it is being inspected; Xlib's default error
# handler would end the program for that. Errors are ignored and every call's
# own status is checked instead.
_ERROR_HANDLER_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_ignore_x_errors = _ERROR_HANDLER_TYPE(lambda display, event: 0)


def close_windows(xlib: ctypes.CDLL, display_name: str, pids: set[int]) -> int:
    """Send WM_DELETE_WINDOW to the visible top-level windows of `pids`; the number sent."""
    xlib.XSetErrorHandler(_ignore_x_errors)
    display = xlib.XOpenDisplay(display_name.encode())
    if not display:
        raise CloseError(f"cannot open X display {display_name}")
    try:
        net_wm_pid = xlib.XInternAtom(display, b"_NET_WM_PID", 1)
        wm_protocols = xlib.XInternAtom(display, b"WM_PROTOCOLS", 1)
        wm_delete = xlib.XInternAtom(display, b"WM_DELETE_WINDOW", 1)
        if not (net_wm_pid and wm_protocols and wm_delete):
            return 0  # no client has set these atoms yet: no closable window
        sent = 0
        for window in all_windows(xlib, display, xlib.XDefaultRootWindow(display)):
            if window_pid(xlib, display, window, net_wm_pid) not in pids:
                continue
            attributes = XWindowAttributes()
            if not xlib.XGetWindowAttributes(display, window, ctypes.byref(attributes)):
                continue
            if attributes.map_state != IS_VIEWABLE or attributes.override_redirect:
                continue
            if wm_delete not in window_protocols(xlib, display, window):
                continue
            event = XEvent()
            event.xclient.type = CLIENT_MESSAGE
            event.xclient.window = window
            event.xclient.message_type = wm_protocols
            event.xclient.format = 32
            event.xclient.data[0] = wm_delete
            event.xclient.data[1] = CURRENT_TIME
            if xlib.XSendEvent(display, window, 0, NO_EVENT_MASK, ctypes.byref(event)):
                sent += 1
        xlib.XFlush(display)
        return sent
    finally:
        xlib.XCloseDisplay(display)


def all_windows(xlib: ctypes.CDLL, display: int, root: int) -> list[int]:
    windows, pending = [], [root]
    while pending:
        parent = pending.pop()
        root_return, parent_return = ctypes.c_ulong(), ctypes.c_ulong()
        children = ctypes.POINTER(ctypes.c_ulong)()
        count = ctypes.c_uint()
        if not xlib.XQueryTree(display, parent, ctypes.byref(root_return), ctypes.byref(parent_return),
                               ctypes.byref(children), ctypes.byref(count)):
            continue
        found = [children[i] for i in range(count.value)]
        if children:
            xlib.XFree(children)
        windows.extend(found)
        pending.extend(found)
    return windows


def window_pid(xlib: ctypes.CDLL, display: int, window: int, net_wm_pid: int) -> int | None:
    actual_type, actual_format = ctypes.c_ulong(), ctypes.c_int()
    items, after = ctypes.c_ulong(), ctypes.c_ulong()
    data = ctypes.POINTER(ctypes.c_ubyte)()
    status = xlib.XGetWindowProperty(display, window, net_wm_pid, 0, 1, 0, ANY_PROPERTY_TYPE,
                                     ctypes.byref(actual_type), ctypes.byref(actual_format),
                                     ctypes.byref(items), ctypes.byref(after), ctypes.byref(data))
    if status != SUCCESS or not data:
        return None
    try:
        if actual_format.value != 32 or items.value != 1:
            return None
        # format-32 properties are returned as an array of C long
        return ctypes.cast(data, ctypes.POINTER(ctypes.c_long))[0]
    finally:
        xlib.XFree(data)


def window_protocols(xlib: ctypes.CDLL, display: int, window: int) -> set[int]:
    protocols = ctypes.POINTER(ctypes.c_ulong)()
    count = ctypes.c_int()
    if not xlib.XGetWMProtocols(display, window, ctypes.byref(protocols), ctypes.byref(count)):
        return set()
    try:
        return {protocols[i] for i in range(count.value)}
    finally:
        xlib.XFree(protocols)


def wait_until_gone(pids: set[int], deadline: float) -> bool:
    while time.monotonic() < deadline:
        if not any(Path(f"/proc/{pid}").exists() for pid in pids):
            return True
        time.sleep(POLL_SECONDS)
    return not any(Path(f"/proc/{pid}").exists() for pid in pids)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not INSTANCE_ID.match(argv[0]) or not argv[1].isdigit() or int(argv[1]) < 1:
        print("usage: musescore-web-instance-close <instance id> <timeout seconds>", file=sys.stderr)
        return 2
    instance_id, timeout = argv[0], int(argv[1])
    deadline = time.monotonic() + timeout
    try:
        processes = musescore_processes(instance_id)
        if not processes:
            return 0
        displays = {(p.display, p.xauthority) for p in processes}
        if len(displays) != 1:
            raise CloseError(f"MuseScore processes of instance {instance_id} are on several displays: {sorted(displays)}")
        display_name, xauthority = displays.pop()
        os.environ["XAUTHORITY"] = xauthority
        pids = {p.pid for p in processes}
        sent = close_windows(load_xlib(), display_name, pids)
    except CloseError as error:
        print(f"musescore-web-instance-close: {error}", file=sys.stderr)
        return 2
    print(f"musescore-web-instance-close: asked {sent} MuseScore window(s) of {instance_id[:8]} to close")
    return 0 if wait_until_gone(pids, deadline) else 1
