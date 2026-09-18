"""Forward the streaming session to a server (docs/forwarding.md).

One daemon thread follows the Hub and POSTs to `<forward_url>/api/ingest/sync`:
committed segments and the tentative tail go up, `start`/`stop` commands come
back, and the server's `ack` says how far it has stored so a reconnect (or a
server restart) replays from there. Stdlib only (urllib), like the model
downloader.

State machine as seen by the UI: disabled -> connecting -> connected | error.
"""

import json
import socket
import threading
import time
import urllib.error
import urllib.request

from . import __version__
from .stream import StreamError

SYNC_PATH = "/api/ingest/sync"
TIMEOUT_S = 10
LIVE_WAIT_S = 1.0       # wake at least this often while recording (the audio clock)
IDLE_WAIT_S = 2.0       # heartbeat when idle
COALESCE_S = 0.3        # let a burst of segments pile up before the next POST
BACKOFF_MAX_S = 30.0


class Forwarder:
    def __init__(self, hub, controller, cfg, status_fn, send):
        self.hub = hub
        self.controller = controller
        self.cfg = cfg
        self._status_fn = status_fn      # -> {"state", "model", "device", ...}
        self._send = send                # protocol event sink
        self.url = str(cfg.forward_url).rstrip("/")
        self.token = str(cfg.forward_token)
        self.device = str(cfg.forward_device).strip() or socket.gethostname()
        self._stopping = threading.Event()
        self._dirty = threading.Event()  # command results waiting to be reported
        self._thread = None
        self._lock = threading.Lock()
        self.state = "connecting"
        self.error = None
        self.acked_seq = 0
        self.last_sync_at = None

    # -- lifecycle --------------------------------------------------------------

    def start(self):
        self._thread = threading.Thread(target=self._run, name="ezstt-forward", daemon=True)
        self._thread.start()

    def stop(self):
        self._stopping.set()
        self.hub.wake()
        if self._thread is not None:
            self._thread.join(timeout=TIMEOUT_S + 1)

    def payload(self):
        return {"enabled": True, "url": self.url, "device": self.device, "state": self.state,
                "error": self.error, "acked_seq": self.acked_seq, "last_sync_at": self.last_sync_at}

    def _set_state(self, state, error=None):
        if state == self.state and error == self.error:
            return
        self.state, self.error = state, error
        self._send({"event": "forward", **self.payload()})

    # -- the loop -----------------------------------------------------------------------

    def _run(self):
        hub = self.hub
        ack = 0                      # what the server confirmed for the current session
        sent_gen, sent_seq, sent_tent = hub.gen, -1, None
        ended = None                 # the end record to deliver once after a stop
        results = []
        backoff = 1.0
        while not self._stopping.is_set():
            hub.wait_for(
                lambda: hub.seq != sent_seq or hub.gen != sent_gen or hub.tentative != sent_tent
                or hub.closed or self._stopping.is_set() or self._dirty.is_set(),
                timeout=LIVE_WAIT_S if hub.live else IDLE_WAIT_S)
            if hub.closed or self._stopping.is_set():
                break
            self._dirty.clear()
            if hub.gen != sent_gen:
                # a session started or stopped: replay from the beginning of the current one
                sent_gen = hub.gen
                ack = 0
                if not hub.live:
                    ended = _end_record(hub.snapshot().get("session"))
            snap = hub.snapshot(ack)
            body = self._body(snap, ack, ended, results)
            try:
                resp = self._post(body)
            except _Rejected as e:
                self._set_state("error", str(e))
                self._stopping.wait(BACKOFF_MAX_S)
                continue
            except Exception as e:  # URLError, timeout, bad JSON, connection reset
                self._set_state("error", _brief(e))
                self._stopping.wait(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_S)
                continue
            backoff = 1.0
            self.last_sync_at = time.time()
            sent_seq, sent_tent = snap["seq"], snap["tentative"]
            results = []
            ended = None
            new_ack = int(resp.get("ack", ack) or 0)
            live_id = snap["session"]["id"] if snap["live"] and snap["session"] else None
            if resp.get("session") not in (None, live_id):
                new_ack = 0  # the server is on a different session: send ours from the start
            ack = min(new_ack, snap["seq"]) if live_id else 0
            self.acked_seq = ack
            self._set_state("connected")
            results.extend(self._run_commands(resp.get("commands") or []))
            if results:
                self._dirty.set()
            elif hub.live:
                self._stopping.wait(COALESCE_S)
        self._set_state("disabled" if self._stopping.is_set() else "error", self.error)

    def _body(self, snap, since, ended, results):
        st = self._status_fn()
        return {
            "v": 1,
            "device": self.device,
            "engine": {"version": __version__, "state": st.get("state"), "model": st.get("model"),
                       "device": st.get("device")},
            "gen": self.hub.gen,
            "live": snap["live"],
            "session": _public_session(snap["session"]),
            "audio_s": snap["audio_s"],
            "seq": snap["seq"],
            "since": since,
            "committed": snap["committed"],
            "tentative": snap["tentative"],
            "ended": ended,
            "results": results,
        }

    def _post(self, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": f"EZSTT/{__version__}"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url + SYNC_PATH, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise _Rejected("server rejected the token (401/403)")
            if e.code == 503:
                raise _Rejected("forwarding is not configured on the server (503)")
            detail = ""
            try:
                detail = json.loads(e.read().decode("utf-8")).get("message", "")
            except Exception:
                pass
            raise RuntimeError(f"HTTP {e.code} {detail}".strip())

    def _run_commands(self, commands):
        out = []
        for c in commands:
            cid, cmd = c.get("id"), c.get("cmd")
            try:
                if cmd == "start":
                    meta = self.controller.start(c.get("title"))
                    out.append({"id": cid, "ok": True, "session": meta["id"]})
                elif cmd == "stop":
                    session = self.controller.stop()
                    if session is None:
                        out.append({"id": cid, "ok": False, "error": "no_session", "message": "no recording is running"})
                    else:
                        out.append({"id": cid, "ok": True, "session": session.get("id")})
                else:
                    out.append({"id": cid, "ok": False, "error": "unknown_command", "message": str(cmd)})
            except StreamError as e:
                out.append({"id": cid, "ok": False, "error": e.code, "message": str(e)})
            except Exception as e:  # never let a command kill the loop
                out.append({"id": cid, "ok": False, "error": "internal", "message": _brief(e)})
        return out


class _Rejected(Exception):
    """A definitive server answer: back off for a long time rather than hammer it."""


def _public_session(session):
    if not session:
        return None
    return {k: session.get(k) for k in ("id", "title", "started_at", "model", "device")}


def _end_record(session):
    if not session or "ended_at" not in session:
        return None
    rec = {"ended_at": session.get("ended_at"), "duration_s": session.get("duration_s"),
           "words": session.get("words")}
    if session.get("error"):
        rec["error"] = session["error"]
    return rec


def _brief(e):
    s = str(e) or e.__class__.__name__
    return s if len(s) < 200 else s[:197] + "..."
