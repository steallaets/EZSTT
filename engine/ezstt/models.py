"""Model manifest, downloads, and post-download NPU verification.

Models are fetched file-by-file from Hugging Face resolve URLs (pinned
revisions from the embedded manifest, sha256-checked while streaming) into
`<models>/<id>.partial`, atomically renamed into place, then verified by
actually compiling + running them on the configured device. Verification IS
the one-time NPU compile, so it doubles as cache priming: the swap that
follows hits the blob cache in seconds.

A model that loads but fails at generate() with the openvino-genai
"invalid unordered_map<K, T> key" signature was exported with a
transformers/optimum-intel stack too old for this genai release - surfaced
as `model_incompatible` (the manifest must point at a fresher export).
"""

import hashlib
import json
import shutil
import threading
import time
import urllib.request
from pathlib import Path

from ezstt import paths
from ezstt.transcriber import create_transcriber, is_model_dir, model_type

from .network import outbound

UNVERIFIED_MARKER = ".unverified"
_EMBEDDED = Path(__file__).parent / "models_manifest.json"
_CHUNK = 1 << 20
_UA = {"User-Agent": "Rechnik"}


_embedded_manifest: dict | None = None


def load_manifest() -> dict:
    global _embedded_manifest
    if _embedded_manifest is None:  # immutable at runtime; parse once
        _embedded_manifest = json.loads(_EMBEDDED.read_text(encoding="utf-8"))
    return _embedded_manifest


def verify_files(folder, entry):
    for item in entry["files"]:
        path = folder / item["name"]
        if path.is_symlink() or not path.is_file() or path.stat().st_size != item["size"]:
            raise ValueError(f"Missing or invalid model file: {path.name}")
        with path.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != item.get("sha256"):
                raise ValueError(f"SHA-256 mismatch: {path.name}")


def verify_model(folder):
    entry = next((m for m in load_manifest()["models"] if m["id"] == folder.name), None)
    if entry:
        verify_files(folder, entry)
    else:
        raise ValueError("Model has no trusted manifest")



class Cancelled(Exception):
    pass


class VerifyError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ModelManager:
    """Owns download/verify worker threads; emits `download` protocol events."""

    def __init__(self, emit, on_installed=None):
        self._emit = emit                  # thread-safe event sender
        self._on_installed = on_installed  # fn(model_id) after verify succeeds
        self._active: dict[str, threading.Event] = {}  # id -> cancel flag
        self._lock = threading.Lock()

    def manifest_models(self) -> list[dict]:
        return load_manifest().get("models", [])

    def status(self, model_id: str) -> str:
        """not_installed | downloading | installed | broken"""
        with self._lock:
            if model_id in self._active:
                return "downloading"
        d = paths.models_dir() / model_id
        if not is_model_dir(d):
            return "not_installed"
        return "broken" if (d / UNVERIFIED_MARKER).exists() else "installed"

    def start_download(self, entry: dict, device: str, cache_dir: str) -> None:
        self._claim(entry["id"])
        threading.Thread(target=self._download_job,
                         args=(entry, device, cache_dir), daemon=True).start()

    def start_verify(self, model_id: str, device: str, cache_dir: str) -> None:
        """Re-verify an existing (broken) install without redownloading."""
        self._claim(model_id)
        threading.Thread(target=self._verify_job,
                         args=(model_id, device, cache_dir), daemon=True).start()

    def cancel(self, model_id: str) -> None:
        with self._lock:
            flag = self._active.get(model_id)
        if flag:
            flag.set()

    def _claim(self, model_id: str) -> threading.Event:
        with self._lock:
            if model_id in self._active:
                raise RuntimeError(f"{model_id} is already being processed")
            flag = threading.Event()
            self._active[model_id] = flag
            return flag

    # -- workers ---------------------------------------------------------------

    def _download_job(self, entry, device, cache_dir):
        model_id = entry["id"]
        cancel = self._active[model_id]
        final = paths.models_dir() / model_id
        partial = paths.models_dir() / f"{model_id}.partial"
        try:
            if final.exists():
                raise FileExistsError("Model already exists. Verify it or remove it manually.")
            self._download_all(entry, partial, cancel)
            partial.rename(final)
            (final / UNVERIFIED_MARKER).touch()
            self._verify(model_id, final, device, cache_dir)
        except Cancelled:
            shutil.rmtree(partial, ignore_errors=True)
            self._emit({"event": "download", "id": model_id, "phase": "cancelled"})
        except VerifyError as e:  # files + marker kept for re-verify/delete
            self._emit({"event": "download", "id": model_id, "phase": "error",
                        "error": {"code": e.code, "message": str(e)}})
        except Exception as e:
            shutil.rmtree(partial, ignore_errors=True)
            self._emit({"event": "download", "id": model_id, "phase": "error",
                        "error": {"code": "download_failed", "message": str(e)}})
        finally:
            with self._lock:
                self._active.pop(model_id, None)

    def _verify_job(self, model_id, device, cache_dir):
        final = paths.models_dir() / model_id
        try:
            self._verify(model_id, final, device, cache_dir)
        except VerifyError as e:
            self._emit({"event": "download", "id": model_id, "phase": "error",
                        "error": {"code": e.code, "message": str(e)}})
        finally:
            with self._lock:
                self._active.pop(model_id, None)

    # -- download --------------------------------------------------------------

    def _download_all(self, entry, partial, cancel):
        files = entry["files"]
        total = sum(int(f.get("size", 0)) for f in files)
        shutil.rmtree(partial, ignore_errors=True)
        partial.mkdir(parents=True)
        done_before = 0
        throttle = {"t": 0.0}
        for f in files:
            for attempt in range(3):
                try:
                    self._fetch(entry, f, partial, cancel, done_before, total, throttle)
                    break
                except (Cancelled, ValueError):
                    raise
                except Exception as e:
                    print(f"[models] {f['name']} attempt {attempt + 1} failed: {e}")
                    if attempt == 2:
                        raise
                    time.sleep(1.5)
            done_before += int(f.get("size", 0))

    def _fetch(self, entry, f, partial, cancel, done_before, total, throttle):
        # `subdir`: the repo folder the files live in (an export that ships
        # several precisions / modes); the model dir itself stays flat
        remote = f"{entry['subdir']}/{f['name']}" if entry.get("subdir") else f["name"]
        url = (f"https://huggingface.co/{entry['repo']}"
               f"/resolve/{entry['revision']}/{remote}")
        dest = partial / f["name"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        written = 0
        req = urllib.request.Request(url, headers=_UA)
        with outbound(), urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as out:
            while True:
                if cancel.is_set():
                    raise Cancelled()
                chunk = resp.read(_CHUNK)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                written += len(chunk)
                now = time.monotonic()
                if total and now - throttle["t"] > 0.25:
                    throttle["t"] = now
                    self._emit({"event": "download", "id": entry["id"],
                                "phase": "downloading",
                                "progress": round((done_before + written) / total, 4),
                                "bytes": done_before + written, "total": total})
        want = f.get("sha256")
        if digest.hexdigest() != want:
            raise ValueError(f"SHA-256 mismatch for {f['name']}")
        size = int(f.get("size", 0))
        if size and written != size:
            raise ValueError(f"size mismatch for {f['name']}: got {written}, want {size}")

    # -- verification ------------------------------------------------------------

    def _verify(self, model_id, final, device, cache_dir):
        """Compile + run on the target device. For NPU this is the one-time
        multi-minute compile; heartbeats keep the UI honest."""
        stop = threading.Event()
        t0 = time.monotonic()

        def heartbeat():
            while not stop.wait(2.0):
                self._emit({"event": "download", "id": model_id, "phase": "verifying",
                            "elapsed_s": round(time.monotonic() - t0, 1),
                            "device": device})

        self._emit({"event": "download", "id": model_id, "phase": "verifying",
                    "elapsed_s": 0, "device": device})
        threading.Thread(target=heartbeat, daemon=True).start()
        try:
            t = create_transcriber(str(final), device=device, cache_dir=cache_dir)
            t.warmup()
            del t
        except Exception as e:
            # the stale-export signature is specific to genai's Whisper pipeline
            if "unordered_map" in str(e) and model_type(final) == "whisper":
                raise VerifyError(
                    "model_incompatible",
                    "This model export is not compatible with the NPU runtime "
                    "(stale export); check for an updated model list.")
            raise VerifyError("model_verify_failed", str(e))
        finally:
            stop.set()
        (final / UNVERIFIED_MARKER).unlink(missing_ok=True)
        self._emit({"event": "download", "id": model_id, "phase": "done",
                    "seconds": round(time.monotonic() - t0, 1)})
        if self._on_installed:
            self._on_installed(model_id)
