"""JSON-lines stdio protocol server: the engine side of the Tauri sidecar.

One JSON object per line. Requests (stdin) carry an "id" that the response
echoes; events carry no id. stdout is reserved for protocol lines - the
caller rebinds sys.stdout to sys.stderr before anything else prints, so all
legacy print() calls become log lines.

    {"id": 7, "cmd": "set_config", "params": {"hotkey": "copilot"}}
    {"id": 7, "ok": true, "result": {"config": {...}}}
    {"event": "state", "state": "LISTENING", "detail": "release to transcribe"}
"""

import json
import sys
import threading
import time
from pathlib import Path

from ezstt import __version__, audio, paths, transcript
from ezstt.app import App, console_printer
from ezstt.config import CHOICES, DEFAULTS, raw_dict, save_config, validate_value
from ezstt.forward import Forwarder
from ezstt.hotkeys import parse_hotkey
from ezstt.models import ModelManager
from ezstt.stream import StreamController, StreamError
from ezstt.transcriber import is_model_dir, model_type

PROTOCOL_VERSION = 1
LEVEL_HZ = 30
STREAM_LEVEL_HZ = 15  # the pill samples its meter at ~16 Hz; 30 is wasted for hours
IDLE_POLL_S = 0.25  # level-pump wake interval while nothing consumes levels


class ProtocolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _require_id(params, what) -> str:
    model_id = params.get("id")
    if not model_id or not isinstance(model_id, str):
        raise ProtocolError("bad_request", f"{what} needs an 'id'")
    if (Path(model_id).name != model_id or model_id in (".", "..")
            or ":" in model_id or "\\" in model_id or model_id.rstrip(" .") != model_id
            or (paths.models_dir() / model_id).resolve().parent != paths.models_dir().resolve()):
        raise ProtocolError("bad_request", "Invalid model ID")
    return model_id


class _DeadSource:
    """Stand-in when the microphone cannot be opened: the app keeps serving
    (settings can pick another mic); recordings just come back empty."""
    level = 0.0

    error = "Microphone unavailable"

    def start(self):
        raise RuntimeError(self.error)

    def stop(self):
        import numpy as np
        return np.zeros(0, dtype=np.float32)

    def close(self):
        pass


class _DisabledSource(_DeadSource):
    error = None

    def start(self):
        raise RuntimeError("Microphone disabled")


class Server:
    def __init__(self, cfg, make_source, out):
        self.cfg = cfg
        self._make_source = make_source
        self._out = out
        self._out_lock = threading.Lock()
        self._state = "LOADING"
        self.last_error = None
        self.preview_deadline = 0
        self._preview = False
        self._shutdown = threading.Event()
        self.app: App | None = None
        self.models = ModelManager(self._send, on_installed=self._model_installed)
        # streaming mode: continuous transcription, optionally forwarded to a server
        self.stream = StreamController(self._send, lambda: self.app, cfg)
        self.forwarder: Forwarder | None = None

    # -- output --------------------------------------------------------------

    def _send(self, obj):
        line = json.dumps(obj, ensure_ascii=False)
        with self._out_lock:
            try:
                self._out.write(line + "\n")
                self._out.flush()
            except OSError:
                # the shell is gone (pipe closed) while a worker still emits
                # - e.g. a recording flushing during shutdown; nothing to do
                if not self._shutdown.is_set():
                    raise

    def _on_state(self, state, detail):
        source = getattr(self.app, "source", None)
        if state in {"IDLE", "READY"} and (not self.cfg.mic_enabled or getattr(self.app, "paused", False)):
            state, detail = "PAUSED", ""
        if state in {"READY", "IDLE"} and getattr(source, "error", None):
            state, detail = "ERROR", source.error
        if state == "ERROR":
            self.last_error = detail
        self._state = state
        self._send({"event": "state", "state": state, "detail": detail})

    @staticmethod
    def _log_state(state, detail):
        """State transitions -> stderr -> engine.log, so 'it cut off' reports
        come with evidence (timestamps, capture durations). The transcript
        itself stays out of the log."""
        if state == "INJECTED":
            detail = "(text redacted)"
        console_printer(state, detail)

    # -- boot ------------------------------------------------------------------

    def run(self):
        self._send({"event": "hello", "version": __version__,
                    "protocol": PROTOCOL_VERSION})
        self._restart_forwarder()
        self._emit_config()  # seeds the shell's tray tooltip and the webviews
        threading.Thread(target=self._boot, daemon=True).start()
        threading.Thread(target=self._level_pump, daemon=True).start()
        self._stdin_loop()

    def _boot(self):
        try:
            source = self._make_source() if self.cfg.mic_enabled else _DisabledSource()
        except Exception as e:
            print(f"[server] microphone unavailable, captures will be empty: {e}")
            self._send({"event": "state", "state": "ERROR",
                        "detail": f"microphone: {e}"})
            source = _DeadSource()
        if self._shutdown.is_set():
            source.close()
            return
        if (isinstance(source, audio.MicSource) and isinstance(self.cfg.input_device, str)
                and source.name and source.name != self.cfg.input_device):
            self.cfg.input_device = source.name
            try:
                save_config(self.cfg)
            except OSError:
                self._on_state("ERROR", "Could not save microphone settings")
            self._emit_config()
        app = App(self.cfg, source, None)
        app.subscribe(self._on_state)
        app.subscribe(self._log_state)
        have_model = is_model_dir(self.cfg.model_dir)
        if have_model:
            app._loading = True  # block the hotkey until the swap below lands
        self.app = app
        app.start()
        if have_model:
            app.swap_transcriber(self.cfg.model_dir, self.cfg.device)
        self._cmd_list_ov_devices(None)  # pre-warm the 100-500 ms OpenVINO probe

    def _level_pump(self):
        while not self._shutdown.is_set():
            app = self.app
            if self._preview and time.monotonic() > self.preview_deadline:
                self._cmd_mic_preview({"on": False})
            if app:
                current = (getattr(app.source, "active", False), getattr(app.source, "error", None))
                if current != getattr(self, "_mic_status", None):
                    self._mic_status = current
                    self._send({"event": "capture", "active": current[0]})
                    if current[1]:
                        if app.is_capturing:
                            app.hotkey.notify_forced_stop()
                            app.cancel()
                        if self._preview:
                            self._cmd_mic_preview({"on": False})
                        if self.stream.live:
                            self.stream.stop()
                        self._on_state("ERROR", current[1])
            # gate on the capture flag, not the state label: a stale result
            # flash landing mid-hold (worker lags the hotkey thread) would
            # otherwise freeze the pump for the rest of that hold
            if app is not None and (app.is_capturing or self._preview):
                hz = LEVEL_HZ
            elif app is not None and self.stream.live and self.cfg.overlay:
                hz = STREAM_LEVEL_HZ  # a running session: the overlay's resting meter
            else:
                self._shutdown.wait(IDLE_POLL_S)  # idle: don't wake at 30 Hz
                continue
            level = float(getattr(app.source, "level", 0.0))
            self._send({"event": "level", "value": round(level, 6), "rms": getattr(app.source, "rms", 0)})
            self._shutdown.wait(1.0 / hz)

    # -- request loop ----------------------------------------------------------

    def _stdin_loop(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError:
                print("[server] dropping unparseable request line")
                continue
            rid = req.get("id")
            cmd = req.get("cmd")
            handler = getattr(self, f"_cmd_{cmd}", None) if isinstance(cmd, str) else None
            if handler is None:
                self._send({"id": rid, "ok": False, "error": {
                    "code": "unknown_cmd", "message": f"unknown command {cmd!r}"}})
                continue
            try:
                result = handler(req.get("params") or {})
            except ProtocolError as e:
                self._send({"id": rid, "ok": False,
                            "error": {"code": e.code, "message": str(e)}})
            except Exception as e:
                print(f"[server] command failed: {type(e).__name__}")
                self._send({"id": rid, "ok": False,
                            "error": {"code": "internal", "message": str(e)}})
            else:
                self._send({"id": rid, "ok": True, "result": result})
                if cmd == "shutdown":
                    break
        self._shutdown.set()
        try:
            self.stream.stop()
            self._stop_forwarder()
        finally:
            self.stream.hub.close()
            if self.app is not None:
                self.app.shutdown()

    # -- config ------------------------------------------------------------------

    def _cmd_toggle_pause(self, params):
        if not self.app:
            raise ProtocolError("loading", "LOADING")
        self.app.pause(not self.app.paused)
        self._send({"event": "pause", "paused": self.app.paused})
        return {"paused": self.app.paused}

    def _cmd_ping(self, params):
        return {}

    def _cmd_shutdown(self, params):
        # finish a running recording (one flush chunk) BEFORE answering: the
        # shell only waits a few seconds for this response, and the transcript
        # files must be complete when the process goes away
        if self.app:
            self.app.pause(True)
            self._cmd_mic_preview({"on": False})
        self.stream.stop()
        self._stop_forwarder()
        return {}

    def _config_payload(self):
        cfg = self.cfg
        language = cfg.ui_language
        if language == "auto":
            import ctypes
            language = "ru" if sys.platform == "win32" and ctypes.windll.kernel32.GetUserDefaultUILanguage() & 1023 == 25 else "en"
        return {
            "locale": language,
            "config": {**{k: v for k, v in raw_dict(cfg).items() if k != "forward_token"},
                       "token_saved": bool(cfg.forward_token)},
            "resolved": {
                "model_dir": cfg.model_dir,
                "model_installed": is_model_dir(cfg.model_dir),
                "cache_dir": cfg.cache_dir,
                "config_path": str(cfg.path),
                "models_dir": str(paths.models_dir()),
                "transcripts_dir": str(paths.transcripts_dir()),
            },
            "state": self._state,
            "version": __version__,
        }

    def _cmd_get_config(self, params):
        return self._config_payload()

    def _emit_config(self):
        """Config (possibly) changed: broadcast so every window stays in sync."""
        payload = self._config_payload()
        self._send({"event": "config", **payload})
        return payload

    def _cmd_set_config(self, params):
        if not isinstance(params, dict) or not params:
            raise ProtocolError("bad_request", "set_config needs a non-empty object")
        unknown = sorted(set(params) - set(DEFAULTS))
        if unknown:
            raise ProtocolError("unknown_key", f"unknown config keys: {', '.join(unknown)}")
        patch = self._validate_patch(params)
        if patch.get("offline_only", self.cfg.offline_only):
            if patch.get("forward_enabled"):
                raise ProtocolError("offline", "Disable Offline Only first")
            patch["forward_enabled"] = False
        if "forward_url" in patch and patch["forward_url"] != self.cfg.forward_url:
            patch.setdefault("forward_token", "")
            patch.setdefault("forward_enabled", False)
        if patch.get("forward_enabled") and not patch.get("forward_url", self.cfg.forward_url):
            raise ProtocolError("configuration", "Enter an HTTPS server URL first")
        cfg, app = self.cfg, self.app

        if app and patch.get("mic_enabled") is not False and (app.is_capturing or self.stream.live) and set(patch) & {
            "input_device", "keep_mic_open", "model", "device", "hotkey", "mode"
        }:
            raise ProtocolError("busy", "Stop recording first")
        before = raw_dict(cfg)
        changed = {key for key, value in patch.items() if value != before[key]}
        for key, value in patch.items():
            setattr(cfg, key, value)  # model/cache_dir re-resolve on assignment
        try:
            save_config(cfg)
        except Exception as e:
            for key, value in before.items():
                setattr(cfg, key, value)
            raise ProtocolError("io_error", "Could not save protected settings") from e

        if app is not None:
            if changed & {"hotkey", "mode"}:
                app.apply_hotkey(cfg.hotkey, cfg.mode)
            if changed & {"language"}:
                app.apply_language(cfg.language)
            if "mic_enabled" in changed and not cfg.mic_enabled:
                app.hotkey.notify_forced_stop()
                app.cancel()
                self._cmd_mic_preview({"on": False})
                self.stream.stop()
            if changed & {"mic_enabled", "input_device", "keep_mic_open"}:
                self._swap_mic()
            if changed & {"model", "device"}:
                if is_model_dir(cfg.model_dir):
                    app.swap_transcriber(cfg.model_dir, cfg.device)
                else:
                    self._send({"event": "state", "state": "NO_MODEL",
                                "detail": f"model {cfg.model!r} is not installed"})
        if changed & {"offline_only", "forward_enabled", "forward_url", "forward_token", "forward_device"}:
            self._restart_forwarder()
        return self._emit_config()

    def _validate_patch(self, params):
        patch = {}
        for key, value in params.items():
            if key == "hotkey":
                try:
                    value = validate_value(key, value)
                    parse_hotkey(value)
                except ValueError as e:
                    raise ProtocolError("invalid_hotkey", str(e))
            else:
                try:
                    value = validate_value(key, value)
                except ValueError as e:
                    raise ProtocolError("invalid_value", str(e))
            patch[key] = value
        return patch

    # -- audio ---------------------------------------------------------------------

    def _swap_mic(self):
        app = self.app
        old = app.source
        if isinstance(old, audio.WavSource):
            return  # WAV test source - leave it alone
        try:
            new = audio.MicSource.from_config(self.cfg) if self.cfg.mic_enabled else _DisabledSource()
        except Exception as e:
            raise ProtocolError("mic_error", str(e))
        self._preview = False
        app.replace_source(new)
        if new.error:
            self._on_state("ERROR", new.error)
        elif app.transcriber and not app.is_loading:
            self._on_state("READY", "")

    def _cmd_list_mics(self, params):
        try:
            default_in = audio.default_input_index()
        except Exception:
            default_in = None
        mics, seen = [], set()
        for index, name in audio.list_input_devices():
            if name in seen:
                continue
            seen.add(name)
            mics.append({"name": name, "default": index == default_in})
        return {"mics": mics}

    _ov_devices = None

    def _cmd_list_ov_devices(self, params):
        # openvino.Core() does plugin discovery (100-500 ms); cache it
        if Server._ov_devices is None:
            try:
                import openvino
                available = openvino.Core().available_devices
                # offer only devices the config schema accepts (no GPU support)
                Server._ov_devices = (
                    [d for d in CHOICES["device"] if d in available] or ["CPU"])
            except Exception:
                Server._ov_devices = ["NPU", "CPU"]
        return {"devices": Server._ov_devices}

    def _cmd_mic_preview(self, params):
        on = params.get("on") is True
        if on and not self.cfg.mic_enabled:
            raise ProtocolError("disabled", "Microphone disabled")
        source = self.app.source if self.app else None
        if isinstance(source, audio.MicSource):
            try:
                source.set_monitor(on)
            except Exception as exc:
                source.error = str(exc)
                self._on_state("ERROR", str(exc))
                raise ProtocolError("mic_error", str(exc))
        elif on:
            raise ProtocolError("mic_error", "Microphone unavailable")
        self.preview_deadline = time.monotonic() + 30
        self._preview = on
        return {"preview": on}

    def _cmd_calibrate(self, params):
        try:
            return {"threshold": audio.recommend_threshold(params["noise"], params["speech"])}
        except ValueError as exc:
            raise ProtocolError("calibration", str(exc))

    def _cmd_diagnostics(self, params):
        app = self.app
        source = getattr(app, "source", None)
        model = getattr(app, "transcriber", None)
        return dict(version=__version__, state=self._state, error=self.last_error,
                    model=getattr(app, "active_model", None) if model else None,
                    device=getattr(model, "device", None), loading=bool(app and app.is_loading),
                    mic=getattr(source, "name", None), active=getattr(source, "active", False),
                    preview=self._preview, offline=self.cfg.offline_only,
                    **getattr(app, "metrics", {}))

    # -- models ------------------------------------------------------------------

    def _installed_models(self):
        """Installed model dirs: the managed models dir plus, in dev, any
        models/ dir beside the config file."""
        seen = {}
        for root in (paths.models_dir(), self.cfg.base_dir / "models"):
            if not root.is_dir():
                continue
            for d in sorted(root.iterdir()):
                if d.name not in seen and is_model_dir(d):
                    seen[d.name] = d
        return seen

    def _cmd_list_models(self, params):
        """Manifest entries (with download status) merged with any local
        model dirs the manifest doesn't know about (dev exports)."""
        active = str(Path(self.cfg.model_dir)) if self.cfg.model_dir else None
        installed = self._installed_models()
        models, seen = [], set()
        for entry in self.models.manifest_models():
            mid = entry["id"]
            seen.add(mid)
            status = self.models.status(mid)
            path = installed.get(mid)
            if status == "not_installed" and path is not None:
                status = "installed"  # same-named local export counts
            models.append({
                "id": mid,
                "label": entry.get("label", mid),
                "description": entry.get("description", ""),
                "size_bytes": entry.get("size_bytes"),
                "recommended": bool(entry.get("recommended")),
                "type": entry.get("type", "whisper"),
                "status": status,
                "path": str(path) if path else None,
                "active": path is not None and str(path) == active,
            })
        for name, d in installed.items():
            if name in seen:
                continue
            models.append({
                "id": name, "label": name, "description": "local model",
                "size_bytes": None, "recommended": False,
                "type": model_type(d) or "whisper", "status": "installed",
                "path": str(d), "active": str(d) == active,
            })
        return {"models": models}

    def _manifest_entry(self, model_id):
        for entry in self.models.manifest_models():
            if entry["id"] == model_id:
                return entry
        raise ProtocolError("unknown_model", f"{model_id!r} is not in the model list")

    def _adopt_model(self, raw, device=None):
        """Point the config at a model and reload the pipeline."""
        cfg = self.cfg
        cfg.model = raw
        if device:
            cfg.device = device
        save_config(cfg)
        payload = self._emit_config()
        self.app.swap_transcriber(cfg.model_dir, cfg.device)
        return payload

    def _cmd_download_model(self, params):
        model_id = _require_id(params, "download_model")
        entry = self._manifest_entry(model_id)
        if params.get("confirmed") is not True:
            raise ProtocolError("confirmation", "Confirm the internet download first")
        try:
            # ModelManager._claim atomically rejects an in-flight duplicate
            self.models.start_download(entry, self.cfg.device, self.cfg.cache_dir)
        except RuntimeError as e:
            raise ProtocolError("busy", str(e))
        return {"started": model_id}

    def _cmd_cancel_download(self, params):
        self.models.cancel(_require_id(params, "cancel_download"))
        return {}

    def _cmd_verify_model(self, params):
        model_id = _require_id(params, "verify_model")
        if self.models.status(model_id) not in ("installed", "broken"):
            raise ProtocolError("not_installed", f"{model_id!r} is not installed")
        try:
            self.models.start_verify(model_id, self.cfg.device, self.cfg.cache_dir)
        except RuntimeError as e:
            raise ProtocolError("busy", str(e))
        return {"started": model_id}

    def _deselect_active_model(self):
        """Clear the selection and drop the pipeline (no model loaded)."""
        self.cfg.model = ""
        save_config(self.cfg)
        if self.app is not None:
            self.app.unload_transcriber()

    def _cmd_unload_model(self, params):
        self._deselect_active_model()
        return self._emit_config()

    def _cmd_delete_model(self, params):
        import gc
        import shutil
        model_id = _require_id(params, "delete_model")
        target = paths.models_dir() / model_id
        if not target.is_dir():
            raise ProtocolError("not_installed",
                                f"{model_id!r} has no managed install to delete")
        if self.models.status(model_id) == "downloading":
            raise ProtocolError("busy", f"{model_id} is downloading, cancel first")
        if self.cfg.model_dir and str(target.resolve()) == str(Path(self.cfg.model_dir)):
            self._deselect_active_model()  # deleting the active model deselects it
            self._emit_config()
            gc.collect()  # release mapped weights before rmtree (Windows locks)
        try:
            shutil.rmtree(target)
        except PermissionError:
            time.sleep(0.5)  # give the runtime a beat to close file handles
            gc.collect()
            shutil.rmtree(target)
        return {}

    def _model_installed(self, model_id):
        """A download finished verification: adopt it if nothing is loaded
        yet (first-run) or if the config already points at it."""
        app = self.app
        if app is None:
            return
        if app.transcriber is None or self.cfg.model == model_id:
            self._adopt_model(model_id)

    def _cmd_select_model(self, params):
        model_id = _require_id(params, "select_model")
        installed = self._installed_models()
        if model_id not in installed:
            raise ProtocolError("not_installed", f"model {model_id!r} is not installed")
        path = installed[model_id]
        raw = model_id if path.parent == paths.models_dir() else str(path)
        return self._adopt_model(raw, params.get("device"))

    # -- streaming mode ----------------------------------------------------------------

    def _cmd_stream_start(self, params):
        if not self.cfg.mic_enabled:
            raise ProtocolError("disabled", "Microphone disabled")
        try:
            session = self.stream.start(params.get("title"))
        except StreamError as e:
            if e.code == "mic_error":
                self._on_state("ERROR", str(e))
            raise ProtocolError(e.code, str(e))
        return {"session": session}

    def _cmd_stream_stop(self, params):
        session = self.stream.stop()
        if session is None:
            raise ProtocolError("no_session", "no recording is running")
        return {"session": session}

    def _cmd_stream_status(self, params):
        # the overlay only needs live/elapsed: skip the (growing) text
        return {**self.stream.status(with_text=params.get("text", True) is not False),
                "forward": self._forward_payload()}

    def _cmd_list_transcripts(self, params):
        return {"transcripts": transcript.list_sessions(paths.transcripts_dir())}

    # -- forwarding to a server --------------------------------------------------------

    def _forward_payload(self):
        if self.forwarder is not None:
            return self.forwarder.payload()
        return {"enabled": bool(self.cfg.forward_enabled), "url": self.cfg.forward_url,
                "device": self.cfg.forward_device, "state": "disabled", "error": None,
                "acked_seq": 0, "last_sync_at": None}

    def _stop_forwarder(self):
        if self.forwarder is not None:
            self.forwarder.stop()
            self.forwarder = None

    def _restart_forwarder(self):
        self._stop_forwarder()
        if not self.cfg.offline_only and self.cfg.forward_enabled and self.cfg.forward_url:
            self.forwarder = Forwarder(self.stream.hub, self.cfg, self._send)
            self.forwarder.start()

        self._send({"event": "forward", **self._forward_payload()})


def serve(cfg, make_source, out):
    Server(cfg, make_source, out).run()
