"""Application core shared by the console and GUI frontends.

App owns the hotkey -> capture -> transcribe -> inject state machine and
notifies subscribers of state changes: fn(state, detail) with state one of
LOADING | READY | LISTENING | TRANSCRIBING | INJECTED | NOSPEECH | IDLE | ERROR.
"""

import ctypes
import queue
import sys
import threading
import time
from pathlib import Path

from ezstt import inject
from ezstt.audio import voiced_seconds
from ezstt.hotkeys import HotkeyListener
from ezstt.transcriber import create_transcriber

GREEN, YELLOW, CYAN, RED, DIM, RESET = (
    "\x1b[32m", "\x1b[33m", "\x1b[36m", "\x1b[31m", "\x1b[2m", "\x1b[0m",
)
_STATE_COLOR = {
    "READY": GREEN, "LISTENING": YELLOW, "TRANSCRIBING": CYAN,
    "INJECTED": GREEN, "IDLE": DIM, "ERROR": RED, "LOADING": CYAN,
    "NOSPEECH": DIM,
}
_STATE_MARK = {"LISTENING": "● ", "INJECTED": "✓ "}


def enable_ansi():
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # VT processing
    except Exception:
        pass


def console_printer(state, detail):
    label = _STATE_MARK.get(state, "") + state
    stamp = time.strftime("%H:%M:%S")
    if getattr(sys.stdout, "isatty", lambda: False)():
        color = _STATE_COLOR.get(state, "")
        print(f"{DIM}[{stamp}]{RESET} {color}{label:<13}{RESET}{detail}", flush=True)
    else:  # piped output or ezstt.log - no ANSI noise
        print(f"[{stamp}] {label:<13}{detail}", flush=True)


def build_transcriber(cfg, device=None, model_dir=None):
    device = device or cfg.device
    model_dir = model_dir or cfg.model_dir
    print(f"Loading {Path(model_dir).name} on {device} "
          f"(first load compiles for the NPU and can take a while; later runs hit the cache) ...")
    t = create_transcriber(
        model_dir=model_dir,
        device=device,
        language=cfg.language,
        cache_dir=cfg.cache_dir,
    )
    print(f"  model loaded/compiled in {t.load_seconds:.1f}s")
    print(f"  warmup inference: {t.warmup():.2f}s")
    return t


class App:
    def __init__(self, cfg, source, transcriber):
        self.cfg = cfg
        self.source = source
        self.transcriber = transcriber
        self._queue = queue.Queue()
        self._capturing = False
        self._loading = False
        self._lock = threading.Lock()
        self._watchdog = None
        self._observers = []
        self.hotkey = HotkeyListener(
            cfg.hotkey, cfg.mode, self._on_activate, self._on_deactivate
        )

    # -- observers ---------------------------------------------------------

    def subscribe(self, fn):
        self._observers.append(fn)

    def _emit(self, state, detail=""):
        for fn in list(self._observers):
            try:
                fn(state, detail)
            except Exception:
                pass

    def _ready_detail(self) -> str:
        action = "Hold" if self.cfg.mode == "hold" else "Press"
        return f"{action} [{self.cfg.hotkey}] and speak."

    # -- state machine ------------------------------------------------------

    def _on_activate(self):
        if self._loading:
            self._emit("LOADING", "model is still loading, try again in a moment")
            return
        if self.transcriber is None:
            self._emit("NO_MODEL", "no model loaded — open Settings to download one")
            return
        with self._lock:
            if self._capturing:
                return
            self._capturing = True
            self.source.start()
            if self.cfg.max_duration_s > 0:  # 0 = unlimited, no watchdog
                self._watchdog = threading.Timer(self.cfg.max_duration_s, self._force_stop)
                self._watchdog.daemon = True
                self._watchdog.start()
        self._emit("LISTENING",
                   "release to transcribe" if self.cfg.mode == "hold" else "press again to stop")

    def _on_deactivate(self):
        with self._lock:
            if not self._capturing:
                return
            self._capturing = False
            if self._watchdog is not None:
                self._watchdog.cancel()
                self._watchdog = None
            samples = self.source.stop()
        duration = len(samples) / self.cfg.sample_rate
        if duration < self.cfg.min_duration_s:
            self._emit("NOSPEECH", f"recording too short ({duration:.2f}s), ignored")
            self._idle_after_result()
            return
        voiced = voiced_seconds(samples, self.cfg.sample_rate, self.cfg.silence_threshold)
        if voiced < self.cfg.min_speech_s:
            # silence must never reach Whisper - it hallucinates ("Thank you.")
            self._emit("NOSPEECH", f"no speech detected ({voiced:.2f}s above the "
                                   f"{self.cfg.silence_threshold} RMS gate), ignored")
            self._idle_after_result()
            return
        self._emit("TRANSCRIBING", f"{duration:.1f}s of audio ...")
        self._queue.put((samples, time.perf_counter()))

    def _idle_after_result(self, detail=""):
        """Result flashes (NOSPEECH/INJECTED/ERROR) are transient; always chase
        them with the persistent IDLE so clients never have to guess what to
        show after the flash - unless a new hold is already capturing (worker
        thread lags the hotkey thread), where a trailing IDLE would override
        the fresh LISTENING everywhere (overlay hides, level pump stops, tray
        flips), so its LISTENING must win."""
        if not self._capturing:
            self._emit("IDLE", detail)

    def _force_stop(self):
        self._emit("LISTENING", f"max duration {self.cfg.max_duration_s:.0f}s reached, stopping")
        self.hotkey.notify_forced_stop()
        self._on_deactivate()

    def _run_worker(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            samples, t_released = item
            try:
                text, infer_s = self.transcriber.transcribe(samples)
            except Exception as e:
                self._emit("ERROR", f"transcription failed: {e}")
                self._idle_after_result()
                continue
            if not text:
                self._emit("NOSPEECH", "(no speech detected)")
                self._idle_after_result()
                continue
            inject.inject_text(
                text,
                method=self.cfg.injection_method,
                restore_clipboard=self.cfg.restore_clipboard,
                paste_delay_ms=self.cfg.paste_delay_ms,
            )
            total_s = time.perf_counter() - t_released
            preview = text if len(text) <= 80 else text[:77] + "..."
            self._emit("INJECTED", f'"{preview}"')
            self._idle_after_result(
                f"latency {total_s:.2f}s total ({infer_s:.2f}s inference "
                f"on {self.transcriber.device})")

    # -- lifecycle -----------------------------------------------------------

    def start(self):
        threading.Thread(target=self._run_worker, daemon=True).start()
        self.hotkey.start()
        if self.transcriber is not None:
            self._emit("READY", self._ready_detail())
        elif not self._loading:  # serve mode boots without a model installed
            self._emit("NO_MODEL", "no model installed — open Settings to download one")

    def shutdown(self):
        self.hotkey.stop()
        self._queue.put(None)
        self.source.close()

    def run_console(self):
        self.start()
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print()
        finally:
            self.shutdown()

    # -- settings mutators (used by the GUI) ---------------------------------

    def apply_hotkey(self, spec: str, mode: str):
        """Swap the global hotkey live. Caller must have validated spec."""
        new = HotkeyListener(spec, mode, self._on_activate, self._on_deactivate)
        old = self.hotkey
        new.start()
        self.hotkey = new
        if old is not None:
            old.stop()
        self.cfg.hotkey = spec
        self.cfg.mode = mode
        self._emit("READY", self._ready_detail())

    def apply_language(self, language: str):
        self.cfg.language = language
        if self.transcriber is not None:
            self.transcriber.set_language(language)

    def unload_transcriber(self):
        """Drop the loaded model (the user deselected or deleted it)."""
        self.transcriber = None
        self._emit("NO_MODEL", "no model loaded — open Settings to download one")

    def swap_transcriber(self, model_dir: str, device: str):
        """Reload the pipeline in the background (used when model/device change)."""
        def work():
            self._loading = True
            self._emit("LOADING", f"loading {Path(model_dir).name} on {device} ...")
            try:
                t = build_transcriber(self.cfg, device=device, model_dir=model_dir)
            except Exception as e:
                self._emit("ERROR", f"model load failed: {e}")
            else:
                self.transcriber = t
                self.cfg.device = device
                self._emit("READY", self._ready_detail())
            finally:
                self._loading = False

        threading.Thread(target=work, daemon=True).start()
