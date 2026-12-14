"""First-run model download E2E (network + NPU required).

Clean scratch RECHNIK_DIR -> NO_MODEL -> download the model from the pinned
manifest revision -> post-download verification compiles and runs it on the
target device -> engine auto-selects it -> READY. This is the exact first-run
user flow, and the release gate for every manifest entry.

    engine\\.venv\\Scripts\\python tests\\test_model_download.py [--model id] [--device CPU]
"""

import argparse
import sys
import tempfile
import time

from harness import TEST_WAV, Client, fail


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", default=None,
                        help="override verify/load device (default: config NPU)")
    parser.add_argument("--model", default="whisper-base-int8",
                        help="manifest id to download (default: whisper-base-int8)")
    args = parser.parse_args()
    model_id = args.model

    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    with tempfile.TemporaryDirectory(prefix="ezstt-dl-") as scratch:
        engine_args = ["--wav", str(TEST_WAV)]
        if args.device:
            engine_args += ["--device", args.device]
        c = Client(scratch, engine_args)
        try:
            c.wait_state("NO_MODEL", 20, "first-run NO_MODEL")
            print("  ok  NO_MODEL on clean data dir")

            r = c.request("download_model", {"id": model_id, "confirmed": True})
            if not r.get("ok"):
                fail(f"download_model: {r}", c.proc)

            saw_progress = False
            t0 = time.time()
            timeout = 900
            while True:
                ev = c.wait_event(lambda e: e.get("event") == "download",
                                  timeout, "download progress")
                phase = ev.get("phase")
                if phase == "downloading":
                    if not saw_progress:
                        print(f"  ok  downloading ({ev.get('total', 0) / 1e6:.0f} MB)")
                    saw_progress = True
                elif phase == "verifying":
                    # genai's WhisperPipeline ctor holds the GIL, starving the
                    # verify heartbeat thread for the whole NPU compile - the
                    # next event can legitimately be tens of minutes away
                    timeout = 2400
                    print(f"  ..  verifying on {ev.get('device')} "
                          f"({ev.get('elapsed_s')}s)", end="\r", flush=True)
                elif phase == "done":
                    print(f"\n  ok  verified in {ev.get('seconds')}s "
                          f"(total {time.time() - t0:.0f}s)")
                    break
                elif phase in ("error", "cancelled"):
                    fail(f"download ended with {phase}: {ev.get('error')}", c.proc)
            if not saw_progress:
                fail("no downloading progress events seen", c.proc)

            # engine must adopt the model (first-run auto-select) and go READY
            c.wait_state("READY", 300, "READY after install")
            print("  ok  auto-selected and READY")

            r = c.request("get_config")
            cfgr = r["result"]
            if cfgr["config"]["model"] != model_id:
                fail(f"config.model not adopted: {cfgr['config']['model']}", c.proc)
            if not cfgr["resolved"]["model_installed"]:
                fail("model_installed false after install", c.proc)
            print("  ok  config points at the downloaded model")

            r = c.request("list_models")
            entry = next(m for m in r["result"]["models"] if m["id"] == model_id)
            if entry["status"] != "installed" or not entry["active"]:
                fail(f"list_models entry wrong: {entry}", c.proc)
            print("  ok  list_models: installed + active")

            # deleting the active model must unload it first, then remove it
            r = c.request("delete_model", {"id": model_id})
            if not r.get("ok"):
                fail(f"delete of active model failed: {r}", c.proc)
            c.wait_state("NO_MODEL", 15, "NO_MODEL after deleting active model")
            r = c.request("get_config")
            if r["result"]["config"]["model"] != "":
                fail(f"model not deselected after delete: {r['result']['config']['model']}",
                     c.proc)
            r = c.request("list_models")
            entry = next(m for m in r["result"]["models"] if m["id"] == model_id)
            if entry["status"] != "not_installed" or entry["active"]:
                fail(f"list_models entry after delete wrong: {entry}", c.proc)
            print("  ok  deleting the active model unloads and removes it")

            c.request("shutdown")
            print("\nPASS: first-run download -> verify -> READY")
        finally:
            time.sleep(0.5)
            c.kill()


if __name__ == "__main__":
    main()
