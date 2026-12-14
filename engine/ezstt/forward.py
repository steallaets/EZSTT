"""Outbound-only live segments. Never replay a previous session."""
import json
import threading
import time
import urllib.request

from .network import outbound

SYNC_PATH = "/api/ingest/sync"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Forwarder:
    def __init__(self, hub, cfg, send):
        self.hub = hub
        self.cfg = cfg
        self.send = send
        self.url = cfg.forward_url
        self.token = cfg.forward_token
        self.device = cfg.forward_device or "Rechnik"
        self.generation = hub.gen
        self.acked_seq = 0
        self.state = "connecting"
        self.error = self.last_sync_at = None
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.hub.wake()
        self.thread.join(timeout=6)

    def payload(self):
        return dict(enabled=True, url=self.url, device=self.device, state=self.state,
                    error=self.error, acked_seq=self.acked_seq, last_sync_at=self.last_sync_at)

    def pending(self):
        with self.hub.cond:
            if (self.stopping.is_set() or not self.cfg.forward_enabled or self.cfg.offline_only
                    or not self.hub.live or self.hub.gen <= self.generation):
                return None
            if getattr(self, "session_gen", None) != self.hub.gen:
                self.session_gen = self.hub.gen
                self.acked_seq = 0
            snap = self.hub.snapshot(self.acked_seq)
            if not snap["committed"]:
                return None
            return dict(v=1, device=self.device, live=True, gen=self.session_gen,
                        session=snap["session"], committed=snap["committed"],
                        since=self.acked_seq, seq=snap["seq"], audio_s=snap["audio_s"])

    def _run(self):
        opener = urllib.request.build_opener(NoRedirect())
        while not self.stopping.is_set():
            self.hub.wait_for(lambda: self.stopping.is_set() or self.pending() is not None, 1)
            body = self.pending()
            if not body:
                continue
            headers = {"Content-Type": "application/json"}
            if self.token:
                headers["Authorization"] = "Bearer " + self.token
            try:
                req = urllib.request.Request(self.url + SYNC_PATH, headers=headers,
                                             data=json.dumps(body).encode())
                if self.pending() is None or body["gen"] != self.hub.gen:
                    continue
                with outbound(), opener.open(req, timeout=5) as response:
                    ack = json.loads(response.read(65536))["ack"]
                if type(ack) is not int or not self.acked_seq < ack <= body["seq"]:
                    raise ValueError()
                self.acked_seq = ack
                self.last_sync_at = time.time()
                self.state, self.error = "connected", None
            except Exception:
                self.state, self.error = "error", "Synchronization failed"
            if not self.stopping.is_set():
                self.send({"event": "forward", **self.payload()})
                self.stopping.wait(3 if self.error else 0.3)
