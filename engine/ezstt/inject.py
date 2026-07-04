"""Text injection at the cursor. Win32 via ctypes only - no extra dependencies.

Primary method ("paste"): save clipboard text, put the transcript on the
clipboard, send Ctrl+V, wait for the target app to read it, restore the
previous clipboard text. Most reliable across GUI apps and terminals.

Fallback method ("type"): SendInput with KEYEVENTF_UNICODE - types the text
as keystrokes. Works even where Ctrl+V isn't bound, but is slower and
some apps with odd IME handling may drop characters.
"""

import ctypes
import threading
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.restype = wintypes.BOOL
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL


def _open_clipboard(retries=20, delay=0.01) -> bool:
    # the clipboard is a contended global resource; another process may hold it briefly
    for _ in range(retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(delay)
    return False


def get_clipboard_text() -> str | None:
    """Current clipboard text, or None if the clipboard holds no text."""
    if not _open_clipboard():
        return None
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text: str) -> bool:
    data = text.encode("utf-16-le") + b"\x00\x00"
    if not _open_clipboard():
        return False
    try:
        if not user32.EmptyClipboard():
            return False
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            kernel32.GlobalFree(handle)
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)  # on success the system owns the handle
            return False
        return True
    finally:
        user32.CloseClipboard()


# ---- SendInput ----------------------------------------------------------

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_CONTROL = 0x11
VK_RETURN = 0x0D
VK_V = 0x56

ULONG_PTR = ctypes.c_size_t


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT


def _key_event(vk=0, scan=0, flags=0) -> INPUT:
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.u.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _send(events: list[INPUT]) -> bool:
    ok = True
    for i in range(0, len(events), 256):
        batch = events[i:i + 256]
        arr = (INPUT * len(batch))(*batch)
        sent = user32.SendInput(len(batch), arr, ctypes.sizeof(INPUT))
        ok = ok and (sent == len(batch))
    return ok


def send_unicode_text(text: str) -> bool:
    """Type text via KEYEVENTF_UNICODE; newlines become real Enter presses."""
    events: list[INPUT] = []
    for ch in text.replace("\r\n", "\n"):
        if ch == "\n":
            events.append(_key_event(vk=VK_RETURN))
            events.append(_key_event(vk=VK_RETURN, flags=KEYEVENTF_KEYUP))
            continue
        units = ch.encode("utf-16-le")
        for i in range(0, len(units), 2):
            unit = int.from_bytes(units[i:i + 2], "little")
            events.append(_key_event(scan=unit, flags=KEYEVENTF_UNICODE))
            events.append(_key_event(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
    return _send(events)


def _send_ctrl_v():
    _send([
        _key_event(vk=VK_CONTROL),
        _key_event(vk=VK_V),
        _key_event(vk=VK_V, flags=KEYEVENTF_KEYUP),
        _key_event(vk=VK_CONTROL, flags=KEYEVENTF_KEYUP),
    ])


# deferred clipboard-restore state: the target app needs paste_delay_ms to read
# the clipboard, but that wait must not block the caller (it would inflate the
# reported latency and delay the next queued utterance)
_restore_lock = threading.Lock()
_pending_restore: tuple[threading.Timer, str] | None = None


def inject_text(text: str, method="paste", restore_clipboard=True, paste_delay_ms=250):
    global _pending_restore
    if not text:
        return
    if method == "type":
        send_unicode_text(text)
        return

    with _restore_lock:
        if _pending_restore is not None:
            # a restore from the previous injection hasn't fired yet: adopt its
            # saved ORIGINAL clipboard rather than snapshotting our own transcript
            timer, previous = _pending_restore
            timer.cancel()
            _pending_restore = None
        else:
            previous = get_clipboard_text() if restore_clipboard else None

    if not set_clipboard_text(text):
        send_unicode_text(text)  # clipboard unavailable - degrade to typing
        return
    time.sleep(0.05)
    _send_ctrl_v()

    if restore_clipboard and previous is not None:
        def _restore():
            global _pending_restore
            with _restore_lock:
                if _pending_restore is None or _pending_restore[0] is not timer:
                    return  # superseded by a newer injection
                _pending_restore = None
            set_clipboard_text(previous)

        timer = threading.Timer(max(paste_delay_ms, 50) / 1000.0, _restore)
        timer.daemon = True
        with _restore_lock:
            _pending_restore = (timer, previous)
        timer.start()
