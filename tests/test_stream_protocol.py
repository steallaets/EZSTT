"""Streaming mode end to end through the protocol: the engine runs with the
WAV source (which replays tests/test_phrase.wav on a loop into the recording
tap), Parakeet-Unified on the NPU (EZSTT_TEST_DEVICE=CPU to run without one).

    engine\\.venv\\Scripts\\python tests\\test_stream_protocol.py

Needs models/parakeet-unified-en-0.6b (the dev export); no hotkey.
"""

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

from harness import DEVICE, TEST_WAV, UNIFIED_MODEL as DEV_MODEL, Client, fail, ok, passed

PHRASE_WORDS = ("quick", "brown", "fox")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not DEV_MODEL.is_dir():
        fail(f"needs the dev Parakeet export at {DEV_MODEL}")
    with tempfile.TemporaryDirectory(prefix="ezstt-stream-") as scratch:
        c = Client(scratch, ["--wav", str(TEST_WAV)])
        watchdog = threading.Timer(300, lambda: (print("FAIL: timeout"), c.kill(), os._exit(1)))
        watchdog.daemon = True
        watchdog.start()
        try:
            c.wait_event(lambda e: e.get("event") == "config", 15, "config event")
            r = c.request("set_config", {"model": str(DEV_MODEL), "device": DEVICE})
            if not r["ok"]:
                fail(f"set_config: {r}")
            if "transcripts_dir" not in r["result"]["resolved"]:
                fail(f"resolved.transcripts_dir: {r['result']['resolved']}")
            ok("config payload carries resolved.transcripts_dir")

            c.wait_state("READY", 600, f"parakeet-unified on {DEVICE}")
            ok(f"READY with parakeet-unified on {DEVICE}")

            st = c.request("stream_status")["result"]
            if st["live"] or st["forward"]["state"] != "disabled":
                fail(f"stream_status idle: {st}")
            r = c.request("stream_stop")
            if r["ok"] or r["error"]["code"] != "no_session":
                fail(f"stream_stop while idle should be no_session: {r}")
            ok("idle: stream_status not live, stream_stop -> no_session")

            # -- record via the protocol ------------------------------------------
            c.drain_events()
            r = c.request("stream_start", {"title": "Protocol test"})
            if not r["ok"]:
                fail(f"stream_start: {r}")
            session = r["result"]["session"]
            started = c.wait_event(lambda e: e.get("event") == "stream" and e.get("kind") == "started",
                                   5, "stream started event")
            if started["session"]["id"] != session["id"] or session["title"] != "Protocol test":
                fail(f"started: {started} vs {session}")
            ok(f"stream_start -> session {session['id']} (started event)")

            r = c.request("stream_start")
            if r["ok"] or r["error"]["code"] != "already_recording":
                fail(f"second stream_start should be already_recording: {r}")
            ok("start while recording -> already_recording")

            commits = []
            t0 = time.monotonic()
            while len(commits) < 2 and time.monotonic() - t0 < 60:
                ev = c.wait_event(lambda e: e.get("event") == "stream" and e.get("kind") == "committed",
                                  60, "committed event")
                commits.append(ev)
            if len(commits) < 2:
                fail("fewer than 2 committed events in 60s")
            text = "".join(e["text"] for e in commits)
            if not any(w in text for w in PHRASE_WORDS):
                fail(f"committed text unexpected: {text!r}")
            if commits[0]["seq"] != 1 or commits[1]["seq"] != 2 or commits[0]["t1"] > commits[1]["t0"] + 0.01:
                fail(f"seq/timestamps: {commits}")
            ok(f"2 committed events in {time.monotonic() - t0:.1f}s: {text.strip()[:60]!r}")

            st = c.request("stream_status")["result"]
            if not st["live"] or st["seq"] < 2 or not st["text"]:
                fail(f"stream_status live: {st}")
            if not any(w in st["text"] for w in PHRASE_WORDS):
                fail(f"stream_status text: {st['text']!r}")
            slim = c.request("stream_status", {"text": False})["result"]
            if slim["text"] or slim["elapsed_s"] is None:
                fail(f"stream_status text=false: {slim}")
            ok("stream_status: live, seq, committed text (and the overlay's text-less form)")

            r = c.request("stream_stop")
            if not r["ok"]:
                fail(f"stream_stop: {r}")
            final = r["result"]["session"]
            c.wait_event(lambda e: e.get("event") == "stream" and e.get("kind") == "stopped",
                         5, "stopped event")
            files = final["files"]
            for key in ("jsonl", "md"):
                if not Path(files[key]).is_file():
                    fail(f"missing {key}: {files}")
            if files["wav"] is not None:
                fail("wav written although stream_save_audio is off")
            md = Path(files["md"]).read_text(encoding="utf-8")
            if "Protocol test" not in md or not any(w in md for w in PHRASE_WORDS):
                fail(f"md content: {md[:300]!r}")
            if final["words"] < 5 or final["duration_s"] <= 0:
                fail(f"final session: {final}")
            ok(f"stream_stop -> {final['words']} words, jsonl + md written, stopped event")

            r = c.request("list_transcripts")
            ids = [t["id"] for t in r["result"]["transcripts"]]
            if not r["ok"] or session["id"] not in ids or not r["result"]["transcripts"][0]["complete"]:
                fail(f"list_transcripts: {r}")
            st = c.request("stream_status")["result"]
            if st["live"] or st["last_session_id"] != session["id"]:
                fail(f"stream_status after stop: {st}")
            ok("list_transcripts has the session; stream_status.last_session_id points at it")

            # -- a second recording, with audio saving -----------------------------
            r = c.request("set_config", {"stream_save_audio": True})
            if not r["ok"]:
                fail(f"set_config save_audio: {r}")
            r = c.request("stream_start", {"title": "With audio"})
            if not r["ok"] or r["result"]["session"]["title"] != "With audio":
                fail(f"stream_start: {r}")
            c.wait_event(lambda e: e.get("event") == "stream" and e.get("kind") == "committed",
                         60, "committed (second session)")
            r = c.request("stream_stop")
            if not r["ok"] or not r["result"]["session"]["files"]["wav"]:
                fail(f"stream_stop: {r}")
            wav = Path(r["result"]["session"]["files"]["wav"])
            if not wav.is_file() or wav.stat().st_size < 44 + 16000 * 2:
                fail(f"wav missing/short: {wav}")
            ok("second session with stream_save_audio -> playable wav")

            code = c.shutdown_and_wait()
            if code != 0:
                fail(f"engine exit code {code}")
            ok("shutdown -> clean exit 0")
        finally:
            watchdog.cancel()
            c.kill()
    passed("stream protocol checks")


if __name__ == "__main__":
    main()
