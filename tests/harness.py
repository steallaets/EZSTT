"""Shared test plumbing: the JSON-protocol client and process helpers.

Every protocol-level test spawns `engine/main.py --serve` against a scratch
RECHNIK_DIR and speaks the same JSON-lines protocol; Client is that logic in
one place (line pump, id-matched requests, event queue with predicates).
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
TEST_WAV = TESTS / "test_phrase.wav"
# the dev exports the model-loading tests use, and the device they load on
# (the NPU by default; EZSTT_TEST_DEVICE=CPU on a machine without one)
UNIFIED_MODEL = REPO / "models" / "parakeet-unified-en-0.6b"
DEVICE = os.environ.get("EZSTT_TEST_DEVICE", "NPU")

_checks = 0


def ok(label):
    """Count and print one passed check (the tests' running tally)."""
    global _checks
    _checks += 1
    print(f"  ok {_checks:2d}  {label}")


def passed(what):
    print(f"\nPASS: {_checks} {what} green")


def fail(msg, proc=None):
    print(f"\nFAIL: {msg}", flush=True)
    if proc is not None and proc.poll() is None:
        proc.kill()
    sys.exit(1)


class Client:
    """Spawns `main.py --serve` in a scratch RECHNIK_DIR and speaks the protocol."""

    def __init__(self, scratch, engine_args=()):
        env = dict(os.environ, RECHNIK_DIR=str(scratch))
        self.proc = subprocess.Popen(
            [sys.executable, str(REPO / "engine" / "main.py"), "--serve",
             *engine_args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
            text=True, encoding="utf-8", cwd=REPO, env=env)
        self.events: queue.Queue = queue.Queue()
        self.responses: dict[int, dict] = {}
        self._resp_cv = threading.Condition()
        self._next_id = 0
        self.first_line: dict | None = None
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                fail(f"non-JSON line on protocol stdout: {line!r}")
            if self.first_line is None:
                self.first_line = msg
            if "event" in msg:
                self.events.put(msg)
            else:
                with self._resp_cv:
                    self.responses[msg.get("id")] = msg
                    self._resp_cv.notify_all()

    def request(self, cmd, params=None, timeout=15):
        self._next_id += 1
        rid = self._next_id
        req = {"id": rid, "cmd": cmd}
        if params is not None:
            req["params"] = params
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        deadline = time.time() + timeout
        with self._resp_cv:
            while rid not in self.responses:
                remaining = deadline - time.time()
                if remaining <= 0:
                    fail(f"no response to {cmd} within {timeout}s", self.proc)
                self._resp_cv.wait(remaining)
            return self.responses.pop(rid)

    def wait_event(self, pred, timeout, what):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                ev = self.events.get(timeout=0.2)
            except queue.Empty:
                if self.proc.poll() is not None:
                    fail(f"engine exited (code {self.proc.returncode}) "
                         f"while waiting for {what}")
                continue
            if pred(ev):
                return ev
        fail(f"did not see {what} within {timeout}s", self.proc)

    def wait_state(self, state, timeout, what=None):
        return self.wait_event(lambda e: e.get("state") == state, timeout,
                               what or f"state {state}")

    def drain_events(self):
        try:
            while True:
                self.events.get_nowait()
        except queue.Empty:
            pass

    def shutdown_and_wait(self, timeout=3.0):
        """Request shutdown; returns the exit code (or None if it hung)."""
        r = self.request("shutdown")
        if not r.get("ok"):
            fail(f"shutdown: {r}", self.proc)
        deadline = time.time() + timeout
        while self.proc.poll() is None and time.time() < deadline:
            time.sleep(0.05)
        return self.proc.poll()

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()


def children_named(parent_pid, name):
    """PIDs of direct children with the given image name."""
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"(Get-CimInstance Win32_Process -Filter 'ParentProcessId={parent_pid}' "
         f"| Where-Object Name -eq '{name}').ProcessId"],
        capture_output=True, text=True).stdout
    return [int(p) for p in out.split() if p.strip().isdigit()]
