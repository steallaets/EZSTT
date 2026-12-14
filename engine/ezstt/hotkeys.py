"""Global hotkey listening via pynput's low-level keyboard hook (no admin needed).

Keys are matched by Windows virtual-key code, which stays stable regardless of
which modifiers are held (matching by character breaks for combos like
ctrl+alt+v, where the reported char becomes a control character).

Known Windows limitation (UIPI): an unelevated hook receives no keystrokes
while an *elevated* window has focus, so the hotkey won't work there.
"""

import ctypes
import threading
import traceback

from pynput import keyboard, mouse
from pynput.keyboard import Key

# each hotkey part maps to the set of virtual-key codes that satisfy it
_NAMED = {
    "mouse4": {5}, "mouse5": {6},
    "ctrl": {Key.ctrl_l, Key.ctrl_r},
    "left ctrl": {Key.ctrl_l},
    "right ctrl": {Key.ctrl_r},
    "shift": {Key.shift_l, Key.shift_r},
    "left shift": {Key.shift_l},
    "right shift": {Key.shift_r},
    "alt": {Key.alt_l, Key.alt_gr},
    "left alt": {Key.alt_l},
    "right alt": {Key.alt_gr},
    "win": {Key.cmd, Key.cmd_r},
    "space": {Key.space},
    "tab": {Key.tab},
    "esc": {Key.esc},
    "caps lock": {Key.caps_lock},
    "scroll lock": {Key.scroll_lock},
    "num lock": {Key.num_lock},
    "pause": {Key.pause},
    "insert": {Key.insert},
    "delete": {Key.delete},
    "home": {Key.home},
    "end": {Key.end},
    "page up": {Key.page_up},
    "page down": {Key.page_down},
    "menu": {Key.menu},
}
for _i in range(1, 21):
    _NAMED[f"f{_i}"] = {getattr(Key, f"f{_i}")}
# f21-f24 exist as virtual keys (0x84-0x87) but not in pynput's Key enum;
# they only appear on macro keys and key chords (e.g. the Copilot key)
for _i in range(21, 25):
    _NAMED[f"f{_i}"] = {0x70 + _i - 1}

# the Copilot key is not a real key: it emits the chord Win+Shift+F23
_ALIASES = {"copilot": "win+shift+f23"}

# swallowing F13-F24 system-wide is safe (no physical keys, no app bindings)
# and stops Windows from opening Copilot when the hotkey includes them
_SUPPRESSIBLE_VKS = set(range(0x7C, 0x88))


# private handle: ctypes.windll.user32 is a process-wide cache whose function
# prototypes other libraries (e.g. pynput) may have altered
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.VkKeyScanW.argtypes = [ctypes.c_wchar]
_user32.VkKeyScanW.restype = ctypes.c_short
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short


def _char_to_vk(ch: str) -> int:
    res = _user32.VkKeyScanW(ch)
    if res == -1:
        raise ValueError(f"No virtual-key code for character {ch!r} on this keyboard layout")
    return res & 0xFF


def parse_hotkey(spec: str) -> list[frozenset[int]]:
    """'ctrl+alt+space' -> [frozenset of vks per part]. Raises ValueError on unknown keys."""
    spec = _ALIASES.get(spec.strip().lower(), spec)
    combo = []
    for part in (p.strip().lower() for p in spec.split("+")):
        if part in _NAMED:
            combo.append(frozenset(
                k if isinstance(k, int) else k.value.vk for k in _NAMED[part]
            ))
        elif len(part) == 1:
            combo.append(frozenset({_char_to_vk(part)}))
        else:
            raise ValueError(
                f"Unknown key {part!r} in hotkey {spec!r}. "
                f"Use a single character or one of: {', '.join(sorted(_NAMED))}"
            )
    if not combo:
        raise ValueError(f"Empty hotkey: {spec!r}")
    return combo


def _vk_of(key) -> int | None:
    if isinstance(key, Key):
        return key.value.vk
    return getattr(key, "vk", None)


def _fire_safely(callback):
    """An exception escaping a pynput callback kills the listener thread and
    silently disables the hotkey - contain it instead."""
    if callback is None:
        return
    try:
        callback()
    except Exception:
        traceback.print_exc()


class HotkeyListener:
    """Fires on_activate/on_deactivate around the configured hotkey.

    hold mode:   activate while all combo keys are down, deactivate on release.
    toggle mode: each full combo press flips between activate and deactivate.
    Key auto-repeat is filtered out by tracking the currently-down set.
    """

    def __init__(self, hotkey: str, mode: str, on_activate, on_deactivate, on_cancel=None):
        self._mouse = None
        self._on_cancel = on_cancel
        self._combo = parse_hotkey(hotkey)
        # the hook filter runs for every keystroke system-wide: ignore keys
        # that can never affect the combo before taking the lock
        self._relevant = frozenset().union(*self._combo)
        self._mode = mode
        self._on_activate = on_activate
        self._on_deactivate = on_deactivate
        self._down: set[int] = set()
        self._satisfied = False
        self._active = False
        self._lock = threading.Lock()
        self._listener = None
        # keys we swallow system-wide (fed to the state machine via the win32
        # filter instead), e.g. F23 so the Copilot key doesn't open Copilot
        self._suppress_vks = {
            vk for part in self._combo for vk in part if vk in _SUPPRESSIBLE_VKS
        }

    def _combo_satisfied(self) -> bool:
        return all(self._down & part for part in self._combo)

    def _handle_press(self, key):
        if key == Key.esc and self._active and self._on_cancel:
            self.notify_forced_stop()
            _fire_safely(self._on_cancel)
            return
        self._press_vk(_vk_of(key))

    def _handle_release(self, key):
        self._release_vk(_vk_of(key))

    def _press_vk(self, vk):
        if vk is None or vk not in self._relevant:
            return
        fire = None
        with self._lock:
            if vk in self._down:  # auto-repeat
                return
            self._down.add(vk)
            if not self._satisfied and self._combo_satisfied():
                self._satisfied = True
                fire = self._edge(pressed=True)
        _fire_safely(fire)

    def _release_vk(self, vk):
        if vk is None or vk not in self._relevant:
            return
        fire = None
        with self._lock:
            self._down.discard(vk)
            if self._satisfied and not self._combo_satisfied():
                self._satisfied = False
                fire = self._edge(pressed=False)
        _fire_safely(fire)

    def _win32_filter(self, msg, data):
        """Runs inside the low-level hook for every key event. Suppressed keys
        are handled here directly because suppress_event() skips the normal
        on_press/on_release callbacks."""
        if data.vkCode in self._suppress_vks:
            WM_KEYDOWN, WM_SYSKEYDOWN = 0x0100, 0x0104
            if msg in (WM_KEYDOWN, WM_SYSKEYDOWN):
                self._press_vk(data.vkCode)
            else:
                self._release_vk(data.vkCode)
            self._listener.suppress_event()  # raises; stops OS propagation
        return True

    def _edge(self, pressed: bool):
        """State transition on a combo press/release edge; returns callback to fire."""
        if self._mode == "hold":
            if pressed and not self._active:
                self._active = True
                return self._on_activate
            if not pressed and self._active:
                self._active = False
                return self._on_deactivate
        elif pressed:  # toggle mode reacts to press edges only
            self._active = not self._active
            return self._on_activate if self._active else self._on_deactivate
        return None

    def notify_forced_stop(self):
        """Recording was stopped externally (e.g. max-duration watchdog)."""
        with self._lock:
            self._active = False

    def _stale_interaction(self) -> bool:
        """The mirror (_down/_active) says keys are held, but is that still
        true? A hook that died mid-hold ate the release edge, so the mirror
        can never clear itself - check the keyboard's async state instead.
        Only physical, non-suppressed keys are verifiable (suppressed F13-F24
        never reach the async key table), and a toggle-mode capture is
        legitimately active with no keys down, so neither counts as stale."""
        if self._mode != "hold":
            return False
        checkable = self._relevant - self._suppress_vks
        if not checkable:
            return False  # fully suppressed combo: no ground truth, assume live
        return not any(_user32.GetAsyncKeyState(vk) & 0x8000 for vk in checkable)

    def rearm_if_idle(self):
        """Re-register the hook unless an interaction is genuinely in flight.

        Windows silently removes a low-level hook whose callback stalls past
        LowLevelHooksTimeout (~300 ms) - e.g. any keypress while the GIL is
        held through a model compile - and pynput never notices. A periodic
        re-arm makes a dead hotkey heal itself instead of needing an app
        restart. If the hook died mid-hold (or an elevated window ate the
        release, see the UIPI note above), the eaten release edge is
        delivered first so the capture completes instead of sticking."""
        with self._lock:
            busy = self._active or bool(self._down)
        if busy:
            if not self._stale_interaction():
                return  # real hold in flight: a restart would eat its release
            with self._lock:
                self._down.clear()
                fire = None
                if self._satisfied:
                    self._satisfied = False
                    fire = self._edge(pressed=False)
            _fire_safely(fire)
        self.start()

    def start(self):
        """(Re)install the hook. Idempotent: an existing listener is replaced
        and the key state reset - keys may have been released while unhooked."""
        self.stop()
        with self._lock:
            self._down.clear()
            self._satisfied = False
            self._active = False
        kwargs = {}
        if self._suppress_vks:
            kwargs["win32_event_filter"] = self._win32_filter
        self._listener = keyboard.Listener(
            on_press=self._handle_press, on_release=self._handle_release, **kwargs
        )
        self._listener.start()
        if self._relevant.intersection({5, 6}):
            self._mouse = mouse.Listener(on_click=self._click)
            self._mouse.start()

    def _click(self, x, y, button, pressed, *args):
        vk = {"x1": 5, "x2": 6}.get(button.name)
        if vk in self._relevant:
            (self._press_vk if pressed else self._release_vk)(vk)

    def stop(self):
        if self._mouse is not None:
            self._mouse.stop()
            self._mouse = None
        if self._listener is not None:
            self._listener.stop()
            self._listener = None
