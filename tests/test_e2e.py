"""End-to-end self-test for EZSTT (run inside .venv).

Spawns the app with a WAV file standing in for the microphone, waits until the
model is loaded, opens a local text window, simulates the Right Ctrl hotkey,
and verifies the transcript lands in the window. Exercises the full real path:
global hook -> capture -> NPU inference -> injection into a focused window.

    python test_e2e.py [--method paste|type] [--wav test_phrase.wav]

NOTE: this briefly takes keyboard focus and injects text; don't type while it runs.
"""

import argparse
import ctypes
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes

from pynput.keyboard import Controller, Key

ROOT = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(ROOT)
EXPECTED = "quick brown fox"

def take_foreground(root) -> bool:
    """Move foreground focus to our window. Plain SetForegroundWindow is refused
    for background processes; a synthetic ALT press lifts that restriction.
    Returns True only if our process really owns the foreground afterwards."""
    user32 = ctypes.windll.user32
    root.update()
    GA_ROOT = 2
    hwnd = user32.GetAncestor(root.winfo_id(), GA_ROOT)
    VK_MENU, VK_ESCAPE, KEYEVENTF_KEYUP = 0x12, 0x1B, 0x0002
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.SetForegroundWindow(hwnd)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    # a lone ALT-up arms menu mode on the (now ours) foreground window; the
    # next root.update() would then block in the native modal menu loop.
    # ESC cancels menu mode before we pump events.
    user32.keybd_event(VK_ESCAPE, 0, 0, 0)
    user32.keybd_event(VK_ESCAPE, 0, KEYEVENTF_KEYUP, 0)
    for _ in range(20):
        root.update()
        time.sleep(0.05)
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
    return pid.value == os.getpid()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--method", choices=["paste", "type"], default="paste")
    parser.add_argument("--wav", default=os.path.join(ROOT, "test_phrase.wav"))
    parser.add_argument("--model-dir", default=None, help="override config model_dir")
    parser.add_argument("--serve", action="store_true",
                        help="drive the engine in --serve (JSON protocol) mode")
    args = parser.parse_args()

    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    cmd = [sys.executable, os.path.join(REPO, "engine", "main.py")]
    cmd += ["--wav", args.wav, "--injection", args.method,
            "--hotkey", "right ctrl"]  # the harness presses synthetic Right Ctrl
    if args.serve:
        cmd += ["--serve"]  # READY then arrives as a JSON state event; the
        # substring matching below works for both output formats
    if args.model_dir:
        cmd += ["--model-dir", args.model_dir]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", cwd=REPO)

    def _watchdog():  # the harness must never hang (e.g. a blocked modal loop)
        print("\nFAIL: harness watchdog timeout (test exceeded 240s)", flush=True)
        proc.terminate()
        os._exit(3)

    watchdog = threading.Timer(240, _watchdog)
    watchdog.daemon = True
    watchdog.start()

    lines: queue.Queue[str] = queue.Queue()

    def pump_stdout():
        for line in proc.stdout:
            line = line.rstrip()
            lines.put(line)
            print("  app|", line, flush=True)

    threading.Thread(target=pump_stdout, daemon=True).start()

    def wait_for(substring, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"app exited early with code {proc.returncode}")
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                continue
            if substring in line:
                return line
        raise TimeoutError(f"did not see {substring!r} within {timeout}s")

    try:
        print("waiting for the app to load the model (first NPU compile can take a while)...")
        wait_for("READY", timeout=600)

        root = tk.Tk()
        root.title("EZSTT e2e target - do not touch")
        root.geometry("700x220+200+200")
        text = tk.Text(root, font=("Consolas", 12))
        text.pack(fill="both", expand=True)
        root.attributes("-topmost", True)
        root.update()
        text.focus_set()
        if not take_foreground(root):
            root.destroy()
            print("\nFAIL: could not move foreground focus to the target window; "
                  "not pressing the hotkey (the paste would land in your active app). "
                  "Leave mouse/keyboard idle and re-run.")
            sys.exit(2)

        keyboard = Controller()
        keyboard.press(Key.ctrl_r)
        time.sleep(0.4)  # "hold" - the WAV source returns the file regardless of duration
        root.update()
        keyboard.release(Key.ctrl_r)
        t_release = time.perf_counter()

        injected = None
        deadline = time.time() + 120
        while time.time() < deadline:
            root.update()
            content = text.get("1.0", "end").strip()
            if EXPECTED in content.lower():
                injected = content
                break
            time.sleep(0.01)
        latency = time.perf_counter() - t_release
        root.destroy()

        if injected is None:
            print(f"\nFAIL ({args.method}): expected {EXPECTED!r} was not injected within 120s")
            sys.exit(1)
        print(f"\nPASS ({args.method}): injected text: {injected!r}")
        print(f"latency key-release -> text visible in window: {latency:.2f}s")
    finally:
        proc.terminate()


if __name__ == "__main__":
    main()
