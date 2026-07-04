"""Live hotkey swap check, incl. the copilot chord (Win+Shift+F23).

Runs --serve with NO model installed: pressing the active hotkey then emits
a NO_MODEL state event, which proves the hook fired without transcribing or
injecting anything. Swaps right ctrl -> copilot at runtime and synthesizes
the chord (Shift between Win-down/up keeps the Start menu closed; F23 is
swallowed by the hook's win32 filter).

    engine\\.venv\\Scripts\\python tests\\test_hotkey_swap.py
"""

import queue
import sys
import tempfile
import time
import wave
from pathlib import Path

from pynput.keyboard import Controller, Key, KeyCode

from harness import Client, fail

VK_F23 = 0x86


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    with tempfile.TemporaryDirectory(prefix="ezstt-hotkey-") as scratch:
        silence = Path(scratch) / "silence.wav"
        with wave.open(str(silence), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 16000)

        c = Client(scratch, ["--wav", str(silence), "--hotkey", "right ctrl"])
        kb = Controller()
        try:
            c.wait_state("NO_MODEL", 20, "boot without model")
            time.sleep(0.5)
            c.drain_events()

            # 1) initial hotkey works
            kb.press(Key.ctrl_r)
            time.sleep(0.15)
            kb.release(Key.ctrl_r)
            c.wait_state("NO_MODEL", 5, "right ctrl press")
            print("  ok  right ctrl fires")

            # 2) live swap to copilot
            r = c.request("set_config", {"hotkey": "copilot"})
            if not r.get("ok"):
                fail(f"set_config hotkey=copilot failed: {r}", c.proc)
            time.sleep(0.5)
            c.drain_events()

            # 3) old hotkey must be dead
            kb.press(Key.ctrl_r)
            time.sleep(0.15)
            kb.release(Key.ctrl_r)
            time.sleep(0.8)
            stale = False
            try:
                while True:
                    if c.events.get_nowait().get("state") == "NO_MODEL":
                        stale = True
            except queue.Empty:
                pass
            if stale:
                fail("right ctrl still fires after swapping to copilot", c.proc)
            print("  ok  right ctrl no longer fires")

            # 4) the copilot chord fires (Shift between Win down/up blocks Start)
            f23 = KeyCode.from_vk(VK_F23)
            kb.press(Key.cmd)
            kb.press(Key.shift_l)
            kb.press(f23)
            time.sleep(0.15)
            kb.release(f23)
            kb.release(Key.shift_l)
            kb.release(Key.cmd)
            c.wait_state("NO_MODEL", 5, "copilot chord press")
            print("  ok  copilot chord fires after live swap (F23 filter re-armed)")

            c.request("shutdown")
            print("\nPASS: live hotkey swap incl. copilot chord")
        finally:
            time.sleep(0.5)
            c.kill()


if __name__ == "__main__":
    main()
