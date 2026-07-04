"""Scripted conversation against `main.py --serve` (no GUI needed).

Runs the engine against a scratch EZSTT_DIR, exercising: hello line, NO_MODEL
first-run path, config validation errors, config persistence, a real model
load through swap_transcriber (CPU, using the repo's dev model if present),
mic preview level events, and clean shutdown.

    python tests/test_protocol.py
"""

import json
import sys
import tempfile
import threading
from pathlib import Path

from harness import REPO, TEST_WAV, Client, fail

DEV_MODEL = REPO / "models" / "whisper-base-int8"


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    checks = 0

    def ok(label):
        nonlocal checks
        checks += 1
        print(f"  ok {checks:2d}  {label}", flush=True)

    with tempfile.TemporaryDirectory(prefix="ezstt-proto-") as scratch:
        scratch = Path(scratch)
        c = Client(scratch, ["--wav", str(TEST_WAV)])
        watchdog = threading.Timer(180, lambda: (c.kill(), fail("watchdog 180s")))
        watchdog.daemon = True
        watchdog.start()
        try:
            c.wait_event(lambda e: True, 15, "any first message")
            # hello must be the very first protocol line
            if not (c.first_line and c.first_line.get("event") == "hello"
                    and c.first_line.get("protocol") == 1):
                fail(f"first line was not a protocol-1 hello: {c.first_line}")
            ok("hello is first line, protocol 1")

            c.wait_state("NO_MODEL", 15)
            ok("NO_MODEL emitted for empty data dir")

            if not c.request("ping")["ok"]:
                fail("ping failed")
            ok("ping")

            r = c.request("get_config")
            if not r["ok"] or r["result"]["config"]["hotkey"] != "right ctrl":
                fail(f"get_config defaults wrong: {r}")
            if r["result"]["resolved"]["model_installed"]:
                fail("model_installed should be false in scratch dir")
            ok("get_config defaults + resolved paths")

            r = c.request("set_config", {"hotkey": "copilott"})
            if r["ok"] or r["error"]["code"] != "invalid_hotkey":
                fail(f"bad hotkey not rejected: {r}")
            ok("invalid hotkey -> invalid_hotkey error")

            r = c.request("set_config", {"paste_delay_ms": 999999})
            if r["ok"] or r["error"]["code"] != "invalid_value":
                fail(f"out-of-range value not rejected: {r}")
            ok("out-of-range value -> invalid_value error")

            r = c.request("set_config", {"frobnicate": 1})
            if r["ok"] or r["error"]["code"] != "unknown_key":
                fail(f"unknown key not rejected: {r}")
            ok("unknown key -> unknown_key error")

            r = c.request("set_config",
                          {"hotkey": "f9", "paste_delay_ms": 100, "overlay_opacity": 0.8})
            if not r["ok"]:
                fail(f"valid set_config failed: {r}")
            saved = json.loads((scratch / "config.json").read_text(encoding="utf-8"))
            if saved["hotkey"] != "f9" or saved["paste_delay_ms"] != 100:
                fail(f"config.json not persisted correctly: {saved}")
            if "model_dir" in saved or "model" not in saved:
                fail(f"config.json should use the 'model' key: {sorted(saved)}")
            ok("set_config applies + persists (new 'model' schema)")

            # cache_dir is raw-vs-resolved: a raw write must round-trip
            r = c.request("set_config", {"cache_dir": "custom-cache"})
            if not r["ok"] or r["result"]["config"]["cache_dir"] != "custom-cache":
                fail(f"cache_dir raw value did not round-trip: {r}")
            resolved = r["result"]["resolved"]["cache_dir"]
            if not resolved.endswith("custom-cache"):
                fail(f"cache_dir not re-resolved on assignment: {resolved}")
            saved = json.loads((scratch / "config.json").read_text(encoding="utf-8"))
            if saved["cache_dir"] != "custom-cache":
                fail(f"cache_dir not persisted raw: {saved['cache_dir']}")
            c.request("set_config", {"cache_dir": None})
            ok("cache_dir assignment re-resolves and persists raw")

            r = c.request("list_mics")
            if not r["ok"] or not isinstance(r["result"]["mics"], list):
                fail(f"list_mics: {r}")
            ok("list_mics")

            r = c.request("list_models")
            models = r["result"]["models"]
            if not r["ok"] or not models:
                fail(f"list_models should offer manifest entries: {r}")
            if any(m["status"] != "not_installed" or m["active"] for m in models):
                fail(f"scratch dir must have nothing installed/active: {models}")
            if not any(m["recommended"] for m in models):
                fail(f"manifest should flag a recommended model: {models}")
            ok("list_models offers manifest entries (nothing installed)")

            r = c.request("download_model", {"id": "no-such-model"})
            if r["ok"] or r["error"]["code"] != "unknown_model":
                fail(f"unknown model id not rejected: {r}")
            ok("download_model rejects unknown id")

            r = c.request("mic_preview", {"on": True})
            if not r["ok"]:
                fail(f"mic_preview: {r}")
            c.wait_event(lambda e: e.get("event") == "level", 5,
                         "level event during preview")
            c.request("mic_preview", {"on": False})
            ok("mic preview streams level events")

            if DEV_MODEL.is_dir():
                r = c.request("set_config",
                              {"model": str(DEV_MODEL), "device": "CPU"})
                if not r["ok"]:
                    fail(f"set_config model failed: {r}")
                c.wait_state("LOADING", 10, "LOADING after model set")
                c.wait_state("READY", 120, "READY after CPU load")
                r = c.request("get_config")
                if not r["result"]["resolved"]["model_installed"]:
                    fail("model_installed should be true after load")
                ok("model swap: LOADING -> READY on CPU")
            else:
                print(f"  --    skipped model-load check ({DEV_MODEL} not present)")

            if c.shutdown_and_wait() != 0:
                fail("engine did not exit 0 within 3s of shutdown")
            ok("shutdown -> clean exit 0 within 3s")
        finally:
            watchdog.cancel()
            c.kill()

    print(f"\nPASS: {checks} protocol checks green")


if __name__ == "__main__":
    main()
