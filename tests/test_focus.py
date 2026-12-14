"""Focus-regression + E2E test for the Tauri shell (the M2 gate).

Launches the built debug rechnik.exe (Rust shell + real engine via the venv,
WAV standing in for the mic), moves focus to a local text window, dictates,
and asserts BOTH that the text lands AND that the foreground window never
changes while the overlay appears/animates/hides. The overlay stealing focus
is the fatal failure mode: dictation targets the focused window.

    engine\\.venv\\Scripts\\python tests\\test_focus.py

NOTE: briefly takes keyboard focus and injects text; don't type while it runs.
"""

import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes

from pynput.keyboard import Controller, Key

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_e2e import take_foreground  # noqa: E402  (reuse the ALT trick)

ROOT = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(ROOT)
EXE = os.path.join(REPO, "src-tauri", "target", "debug", "rechnik.exe")
EXPECTED = "quick brown fox"

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def input_idle_seconds() -> float:
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    user32.GetLastInputInfo(ctypes.byref(lii))
    return (kernel32.GetTickCount() - lii.dwTime) / 1000.0


def window_desc(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(128)
    user32.GetWindowTextW(hwnd, buf, 128)
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return f"hwnd={hwnd:#x} pid={pid.value} title={buf.value!r}"


def wait_for_user_idle(min_idle=8.0, max_wait=240.0):
    """The user actively working would both break take_foreground and look
    exactly like a focus steal - wait for the machine to go quiet."""
    deadline = time.time() + max_wait
    warned = False
    while time.time() < deadline:
        if input_idle_seconds() >= min_idle:
            return
        if not warned:
            print(f"waiting for {min_idle:.0f}s of keyboard/mouse idle "
                  "(user activity would corrupt the test)...", flush=True)
            warned = True
        time.sleep(1.0)
    fail(f"machine never went idle for {min_idle:.0f}s within {max_wait:.0f}s")


def fail(msg, proc=None):
    print(f"\nFAIL: {msg}", flush=True)
    if proc is not None:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True)
    sys.exit(1)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    if not os.path.exists(EXE):
        fail(f"{EXE} not built - run: npm run tauri build -- --debug --no-bundle")

    # a previous instance of THIS app would swallow the launch via the
    # single-instance plugin (an installed copy is a different exe and may
    # keep running - match by path, not image name)
    check = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-Process rechnik -ErrorAction SilentlyContinue).Path"],
        capture_output=True, text=True)
    running = [p.strip().lower() for p in check.stdout.splitlines() if p.strip()]
    if os.path.abspath(EXE).lower() in running:
        fail(f"{EXE} is already running - quit it first")

    env = dict(os.environ)
    env["EZSTT_ENGINE_CMD"] = json.dumps([
        os.path.join(REPO, "engine", ".venv", "Scripts", "python.exe"),
        os.path.join(REPO, "engine", "main.py"),
        "--serve",
        "--wav", os.path.join(ROOT, "test_phrase.wav"),
        "--hotkey", "right ctrl",
        "--injection", "paste",
    ])
    proc = subprocess.Popen([EXE], cwd=REPO, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")

    # generous: model load + waiting out user activity + the test itself
    watchdog = threading.Timer(900, lambda: fail("watchdog timeout (900s)", proc))
    watchdog.daemon = True
    watchdog.start()

    lines: queue.Queue[str] = queue.Queue()

    def pump():
        for line in proc.stdout:
            line = line.rstrip()
            lines.put(line)
            print("  app|", line, flush=True)

    threading.Thread(target=pump, daemon=True).start()

    def wait_for(substring, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                fail(f"app exited early with code {proc.returncode}")
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                continue
            if substring in line:
                return line
        fail(f"did not see {substring!r} within {timeout}s", proc)

    try:
        print("waiting for the engine to load the model...")
        wait_for("warmup inference", timeout=600)  # engine stderr, echoed in debug
        time.sleep(2.0)  # give the READY event + overlay time to settle
        wait_for_user_idle()

        root = tk.Tk()
        root.title("EZSTT focus-test target - do not touch")
        root.geometry("700x220+200+200")
        text = tk.Text(root, font=("Consolas", 12))
        text.pack(fill="both", expand=True)
        root.attributes("-topmost", True)
        root.update()
        text.focus_set()
        if not take_foreground(root):
            root.destroy()
            fail("could not move foreground focus to the target window; "
                 "leave mouse/keyboard idle and re-run", proc)

        GA_ROOT = 2
        target_hwnd = user32.GetAncestor(root.winfo_id(), GA_ROOT)

        keyboard = Controller()
        keyboard.press(Key.ctrl_r)
        # the overlay fades in + animates during the hold: prime window for a
        # focus steal - sample the foreground the whole time
        violations = []

        def check_foreground(phase):
            fg = user32.GetForegroundWindow()
            if fg != target_hwnd:
                violations.append((phase, window_desc(fg)))

        for _ in range(40):  # 0.4s hold
            check_foreground("listening")
            root.update()
            time.sleep(0.01)
        keyboard.release(Key.ctrl_r)

        injected = None
        deadline = time.time() + 120
        while time.time() < deadline:
            check_foreground("transcribe/inject")
            root.update()
            content = text.get("1.0", "end").strip()
            if EXPECTED in content.lower():
                injected = content
                break
            time.sleep(0.01)
        # keep sampling through the INJECTED flash + fade-out
        for _ in range(150):  # 1.5s
            check_foreground("flash/fade")
            root.update()
            time.sleep(0.01)
        root.destroy()

        if violations:
            phases = ", ".join(sorted({p for p, _ in violations}))
            intruders = ", ".join(sorted({d for _, d in violations}))
            fail(f"FOREGROUND CHANGED during: {phases} "
                 f"({len(violations)} samples) -> {intruders}", proc)
        if injected is None:
            fail(f"expected {EXPECTED!r} was not injected within 120s", proc)

        print(f"\nPASS: text injected ({injected!r})")
        print("PASS: foreground window never changed while the overlay "
              "appeared, animated, flashed, and faded")
    finally:
        watchdog.cancel()
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True)


if __name__ == "__main__":
    main()
