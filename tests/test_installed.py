"""Installer smoke test: silent-install the NSIS setup, launch the installed
app against scratch config/data dirs, and verify first-run behavior without
any console access (the release exe is windowed):

  - the bundled rechnik-engine.exe child process comes up
  - NO_MODEL auto-opens the Settings window (title match)
  - quitting via taskkill leaves no engine orphan
  - silent uninstall removes the install dir

    engine\\.venv\\Scripts\\python tests\\test_installed.py [--setup path\\to\\-setup.exe]

Uses the RECHNIK_DIR override, so the user's real config and models are
untouched.
"""

import argparse
import ctypes
import glob
import os
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes

from harness import children_named

ROOT = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(ROOT)

user32 = ctypes.WinDLL("user32", use_last_error=True)


def fail(msg):
    print(f"\nFAIL: {msg}", flush=True)
    sys.exit(1)


def find_window_titled(fragment):
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        if fragment.lower() in buf.value.lower():
            found.append(hwnd)
        return True

    user32.EnumWindows(cb, 0)
    return found


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--setup", default=None)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    # a running Rechnik poisons everything downstream: the silent install can't
    # replace locked files, and single-instance forwards our launches to it
    check = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-Process rechnik, rechnik-engine -ErrorAction SilentlyContinue).Path"],
        capture_output=True, text=True)
    running = [p.strip() for p in check.stdout.splitlines() if p.strip()]
    if running:
        fail("a Rechnik instance is running - quit it before this test:\n  "
             + "\n  ".join(running))

    setup = args.setup
    if not setup:
        candidates = sorted(
            glob.glob(os.path.join(REPO, "src-tauri", "target", "release",
                                   "bundle", "nsis", "Rechnik_*-setup.exe")),
            key=os.path.getmtime)
        if not candidates:
            fail("no NSIS setup exe found - run scripts\\build.ps1 first")
        setup = candidates[-1]
    if not os.path.basename(setup).lower().startswith("rechnik_"):
        fail("Expected a Rechnik installer")
    print(f"installer: {setup}")

    print("silent install...")
    r = subprocess.run([setup, "/S"], timeout=300)
    if r.returncode != 0:
        fail(f"installer exited {r.returncode}")
    time.sleep(2)

    exe = None
    for base in (os.path.join(os.environ["LOCALAPPDATA"], "Programs", "Rechnik"),
                 os.path.join(os.environ["LOCALAPPDATA"], "Rechnik"),
                 os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Rechnik")):
        cand = os.path.join(base, "Rechnik.exe")
        if os.path.exists(cand):
            exe = cand
            break
    if not exe:
        fail("installed Rechnik.exe not found in expected locations")
    install_dir = os.path.dirname(exe)
    print(f"installed at: {install_dir}")

    engine_res = os.path.join(install_dir, "engine", "rechnik-engine.exe")
    if not os.path.exists(engine_res):
        fail(f"bundled engine missing: {engine_res}")
    print("  ok  bundled engine present")

    with tempfile.TemporaryDirectory(prefix="ezstt-installed-") as scratch:
        env = dict(os.environ, RECHNIK_DIR=scratch)
        env.pop("EZSTT_ENGINE_CMD", None)
        proc = subprocess.Popen([exe], env=env, cwd=install_dir)
        try:
            deadline = time.time() + 60
            engine_up, settings_up = False, False
            while time.time() < deadline and not (engine_up and settings_up):
                if proc.poll() is not None:
                    fail(f"installed app exited early ({proc.returncode})")
                if not engine_up and children_named(proc.pid, "rechnik-engine.exe"):
                    engine_up = True
                    print("  ok  engine child process running")
                # the settings window is titled "Rechnik" (set both by
                # main.rs open_settings and settings.html); it is the app's only
                # visible titled window, the overlay is separate
                if not settings_up and find_window_titled("Rechnik"):
                    settings_up = True
                    print("  ok  Settings window auto-opened (first-run NO_MODEL)")
                time.sleep(1.0)
            if not engine_up:
                fail("bundled engine never started")
            if not settings_up:
                fail("Settings window did not auto-open on first run")
            if not os.path.exists(os.path.join(scratch, "logs", "engine.log")):
                fail("engine.log missing from the scratch data dir")
            print("  ok  engine.log lands in the data dir")

            # hard-kill ONLY the shell (simulates a crash): the engine must
            # notice its stdin closing and exit by itself - a leaked engine
            # keeps the global keyboard hook alive
            engine_pids = children_named(proc.pid, "rechnik-engine.exe")
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/F"],
                           capture_output=True)
            deadline = time.time() + 15
            while time.time() < deadline:
                alive = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {engine_pids[0]}"],
                    capture_output=True, text=True).stdout
                if "rechnik-engine.exe" not in alive.lower():
                    break
                time.sleep(1.0)
            else:
                fail("engine orphan survived shell death (stdin-EOF exit broken)")
            print("  ok  engine exits by itself when the shell dies")
        finally:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True)

    print("silent uninstall...")
    uninst = os.path.join(install_dir, "uninstall.exe")
    if not os.path.exists(uninst):
        fail(f"uninstaller not found at {uninst}")
    r = subprocess.run([uninst, "/S"], timeout=300)
    if r.returncode != 0:
        fail(f"uninstaller exited {r.returncode}")
    for _ in range(30):  # NSIS /S spawns a copy and returns; wait for the dir
        if not os.path.exists(exe):
            break
        time.sleep(1)
    if os.path.exists(exe):
        fail("Rechnik.exe still present after uninstall")
    print("  ok  uninstalled cleanly")
    print("\nPASS: installer smoke test")


if __name__ == "__main__":
    main()
