"""Supervisor check: killing the engine mid-run must auto-restart it.

Launches the debug rechnik.exe, waits for the engine to come up, hard-kills the
python engine process, and expects the supervisor to spawn a fresh engine
(a second model load). Repeats once. The 3-strikes circuit breaker is NOT
exercised here - it pops a blocking dialog, which has no place in automation.

    engine\\.venv\\Scripts\\python tests\\test_restart.py
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time

from harness import children_named

ROOT = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(ROOT)
EXE = os.path.join(REPO, "src-tauri", "target", "debug", "rechnik.exe")


def fail(msg, proc=None):
    print(f"\nFAIL: {msg}", flush=True)
    if proc is not None:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True)
    sys.exit(1)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    env = dict(os.environ)
    env["EZSTT_ENGINE_CMD"] = json.dumps([
        os.path.join(REPO, "engine", ".venv", "Scripts", "python.exe"),
        os.path.join(REPO, "engine", "main.py"),
        "--serve",
        "--wav", os.path.join(ROOT, "test_phrase.wav"),
        "--hotkey", "right ctrl",
    ])
    proc = subprocess.Popen([EXE], cwd=REPO, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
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
        for round_no in (1, 2):
            wait_for("warmup inference", timeout=600)
            pids = children_named(proc.pid, "python.exe")
            if not pids:
                fail("no python engine child found", proc)
            print(f"\n-- round {round_no}: killing engine pid {pids[0]}")
            subprocess.run(["taskkill", "/PID", str(pids[0]), "/F"],
                           capture_output=True)
            # the supervisor should respawn: a fresh engine prints its banner
            wait_for("Rechnik - local dictation", timeout=15)
        print("\nPASS: engine auto-restarted after being killed (x2)")
    finally:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True)


if __name__ == "__main__":
    main()
