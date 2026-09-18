"""Forwarding to a server, end to end: the engine runs with the WAV source
and Parakeet on the NPU (EZSTT_TEST_DEVICE=CPU without one), and a fake sync
server in this process plays the receiving end: it answers heartbeats, hands
out start/stop commands, drops requests for a while (outage), and checks
that what arrives is dense and replayed from its ack.

    engine\\.venv\\Scripts\\python tests\\test_forward.py

Needs models/parakeet-unified-en-0.6b (the dev export); no hotkey.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from harness import DEVICE, TEST_WAV, UNIFIED_MODEL as DEV_MODEL, Client, fail, ok, passed

TOKEN = "test-token-123"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeServer:
    """Just enough of /api/ingest/sync: stores segments per session, acks the
    dense prefix, queues commands, records results, can go dark."""

    def __init__(self, port):
        self.port = port
        self.lock = threading.Condition()
        self.syncs = []            # every body received
        self.segments = {}         # session id -> {seq: seg}
        self.results = []
        self.commands = []         # pending {id, cmd, title}
        self.dark = False
        self.unauthorized = False
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else {}
                if self.path != "/api/ingest/sync":
                    return self._json(404, {"error": "not_found"})
                if srv.unauthorized or self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._json(401, {"error": "unauthorized"})
                if srv.dark:
                    time.sleep(12)  # longer than the forwarder's timeout
                    return
                with srv.lock:
                    srv.syncs.append(body)
                    ack, sid = 0, None
                    if body.get("live") and body.get("session"):
                        sid = body["session"]["id"]
                        store = srv.segments.setdefault(sid, {})
                        for seg in body.get("committed", []):
                            store[seg["seq"]] = seg
                        while (ack + 1) in store:
                            ack += 1
                    srv.results.extend(body.get("results", []))
                    done = {r["id"] for r in body.get("results", [])}
                    srv.commands = [c for c in srv.commands if c["id"] not in done]
                    cmds = list(srv.commands)
                    srv.lock.notify_all()
                self._json(200, {"ack": ack, "session": sid, "commands": cmds, "interval_ms": 1000})

            def _json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def wait(self, pred, timeout, what):
        deadline = time.time() + timeout
        with self.lock:
            while not pred():
                left = deadline - time.time()
                if left <= 0:
                    fail(f"timeout waiting for {what}")
                self.lock.wait(min(left, 1.0))

    def command(self, cmd, **kw):
        cid = f"c-{len(self.results) + len(self.commands) + 1}"
        with self.lock:
            self.commands.append({"id": cid, "cmd": cmd, **kw})
        return cid

    def result(self, cid):
        return next((r for r in self.results if r["id"] == cid), None)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not DEV_MODEL.is_dir():
        fail(f"needs the dev Parakeet export at {DEV_MODEL}")
    port = free_port()
    server = FakeServer(port)
    url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="ezstt-forward-") as scratch:
        c = Client(scratch, ["--wav", str(TEST_WAV)])
        watchdog = threading.Timer(420, lambda: (print("FAIL: timeout"), c.kill(), os._exit(1)))
        watchdog.daemon = True
        watchdog.start()
        try:
            c.wait_event(lambda e: e.get("event") == "config", 15, "config event")
            r = c.request("set_config", {"model": str(DEV_MODEL), "device": DEVICE})
            if not r["ok"]:
                fail(f"set_config: {r}")
            c.wait_state("READY", 600, f"parakeet-unified on {DEVICE}")
            ok(f"READY with parakeet-unified on {DEVICE}")

            # off by default: no traffic, status says disabled
            st = c.request("stream_status")["result"]
            if st["forward"]["state"] != "disabled" or server.syncs:
                fail(f"forward should be off: {st['forward']} syncs={len(server.syncs)}")
            ok("forwarding is off by default (stream_status.forward.state = disabled)")

            r = c.request("set_config", {"forward_url": "transcripts.example.com"})
            if r["ok"]:
                fail("forward_url without a scheme was accepted")
            ok("forward_url must have a scheme")

            # turn it on: heartbeats arrive while idle, UI event says connected
            r = c.request("set_config", {"forward_enabled": True, "forward_url": url + "/",
                                         "forward_token": TOKEN, "forward_device": "testbox"})
            if not r["ok"]:
                fail(f"set_config forward: {r}")
            if r["result"]["config"]["forward_url"] != url:
                fail(f"forward_url not normalized: {r['result']['config']['forward_url']}")
            server.wait(lambda: len(server.syncs) >= 2, 15, "two idle heartbeats")
            first = server.syncs[0]
            if first["device"] != "testbox" or first["live"] or first["v"] != 1 or first["engine"]["state"] != "READY":
                fail(f"heartbeat shape: {first}")
            ev = c.wait_event(lambda e: e.get("event") == "forward" and e.get("state") == "connected", 10,
                              "forward connected event")
            if ev["url"] != url or ev["device"] != "testbox":
                fail(f"forward event: {ev}")
            ok("idle heartbeats every ~2 s, forward event: connected")

            # a start command from the server begins a recording; segments follow, dense from 1
            cid = server.command("start", title="From the server")
            server.wait(lambda: server.result(cid) is not None, 15, "start result")
            res = server.result(cid)
            if not res["ok"] or not res.get("session"):
                fail(f"start result: {res}")
            sid = res["session"]
            started = c.wait_event(lambda e: e.get("event") == "stream" and e.get("kind") == "started", 5,
                                   "stream started event")
            if started["session"]["id"] != sid or started["session"]["title"] != "From the server":
                fail(f"started: {started['session']}")
            ok("server command start -> recording, result carries the session id")

            server.wait(lambda: len(server.segments.get(sid, {})) >= 2, 60, "two committed segments forwarded")
            segs = server.segments[sid]
            if sorted(segs) != list(range(1, max(segs) + 1)):
                fail(f"segments not dense: {sorted(segs)}")
            live_syncs = [s for s in server.syncs if s.get("live") and s.get("session", {}).get("id") == sid]
            if not any(s["audio_s"] > 0 for s in live_syncs):
                fail("live syncs carry no audio clock")
            if any(s["session"].get("files") for s in live_syncs):
                fail("session payload leaks file paths")
            ok(f"live: {len(segs)} dense segments, audio_s advancing, ~1 s cadence")

            # outage: the server goes dark, the forwarder backs off, then replays from ack 0 on recovery
            got = max(segs)
            server.dark = True
            time.sleep(16)
            server.dark = False
            before = len(server.syncs)
            server.wait(lambda: len(server.syncs) > before + 1, 40, "syncs after the outage")
            segs = server.segments[sid]
            if sorted(segs) != list(range(1, max(segs) + 1)) or max(segs) <= got:
                fail(f"after outage not dense/continued: max {max(segs)} (had {got})")
            ok(f"outage of 16 s: recovered, still dense (now {max(segs)} segments)")

            # stop from the server: the end record arrives once, live goes false
            cid = server.command("stop")
            server.wait(lambda: server.result(cid) is not None, 40, "stop result")
            if not server.result(cid)["ok"]:
                fail(f"stop result: {server.result(cid)}")
            server.wait(lambda: any((not s["live"]) and s.get("ended") for s in server.syncs[-6:]), 15, "ended record")
            ended = [s for s in server.syncs if s.get("ended")]
            if len(ended) != 1 or not ended[0]["ended"].get("ended_at") or ended[0]["session"]["id"] != sid:
                fail(f"ended records: {[e['ended'] for e in ended]}")
            ok("server command stop -> ended record delivered exactly once")

            # a bad token: error state, no hammering
            server.unauthorized = True
            ev = c.wait_event(lambda e: e.get("event") == "forward" and e.get("state") == "error"
                              and "401" in (e.get("error") or ""), 15, "forward error on 401")
            n = len(server.syncs)
            time.sleep(4)
            if len(server.syncs) > n + 1:
                fail(f"kept hammering after 401: {len(server.syncs) - n} requests in 4 s")
            server.unauthorized = False
            ok("401 -> error state with a long backoff")

            # off again: traffic stops, status disabled
            r = c.request("set_config", {"forward_enabled": False})
            if not r["ok"]:
                fail(f"disable: {r}")
            n = len(server.syncs)
            time.sleep(5)
            if len(server.syncs) != n:
                fail("syncs continued after disabling")
            if c.request("stream_status")["result"]["forward"]["state"] != "disabled":
                fail("state not disabled after turning off")
            ok("disabled: no more traffic")

            c.shutdown_and_wait()
            passed("forwarder checks")
        finally:
            watchdog.cancel()
            server.httpd.shutdown()
            if c.proc.poll() is None:
                c.proc.kill()


if __name__ == "__main__":
    main()
