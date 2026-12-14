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
import traceback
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


REARM_INTERVAL_S = 90.0  # idle hotkey-hook re-register cadence (self-heal)


class App:
    def __init__(self, cfg, source, transcriber):
        self.cfg = cfg
        self.source = source
        self.transcriber = transcriber
        self.paused = False
        self.metrics = {}
        self._queue = queue.Queue()
        self._capturing = False
        self._loading = False
        self._lock = threading.Lock()
        self._hotkey_lock = threading.Lock()  # serializes listener stop/start
        # OpenVINO compiled models share one infer request each: the dictation
        # worker and a streaming-mode streamer must never infer concurrently
        self.infer_lock = threading.Lock()
        self._stop = threading.Event()
        self._watchdog = None
        self._observers = []
        self.hotkey = HotkeyListener(
            cfg.hotkey, cfg.mode, self._on_activate, self._on_deactivate, self.cancel
        )

    # -- observers ---------------------------------------------------------

    @property
    def is_capturing(self) -> bool:
        """Whether a hold/toggle capture is in flight (authoritative, unlike
        the state-label stream, where a stale result flash can land mid-hold)."""
        return self._capturing

    @property
    def is_loading(self) -> bool:
        """A model load/swap is in flight (hotkey parked, transcriber stale)."""
        return self._loading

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

    def replace_source(self, new):
        with self._lock:
            if self._capturing:
                self.hotkey.notify_forced_stop()
                self._capturing = False
                if self._watchdog:
                    self._watchdog.cancel()
            old, self.source = self.source, new
            old.close()

    def cancel(self):
        self._on_deactivate(cancel=True)

    def pause(self, paused):
        with self._hotkey_lock:
            self.paused = paused
            if paused:
                self.hotkey.stop()
                self.cancel()
            elif not self._loading:
                self.hotkey.start()
        self._emit("PAUSED" if paused else ("READY" if self.transcriber else "NO_MODEL"))

    def _on_activate(self):
        if self.paused or not self.cfg.mic_enabled:
            return
        if self._loading:
            self._emit("LOADING", "model is still loading, try again in a moment")
            return
        if self.transcriber is None:
            self._emit("NO_MODEL", "no model loaded: open Settings to download one")
            return
        with self._lock:
            if self._capturing:
                return
            if self._stop.is_set() or self.paused or not self.cfg.mic_enabled:
                return
            try:
                self.source.start()
            except Exception as exc:
                self.hotkey.notify_forced_stop()
                self._emit("ERROR", f"microphone: {exc}")
                return
            self._capturing = True
            if self.cfg.max_duration_s > 0:  # 0 = unlimited, no watchdog
                self._watchdog = threading.Timer(self.cfg.max_duration_s, self._force_stop)
                self._watchdog.daemon = True
                self._watchdog.start()
        self._emit("LISTENING",
                   "release to transcribe" if self.cfg.mode == "hold" else "press again to stop")

    def _on_deactivate(self, cancel=False):
        """Runs inside the low-level keyboard hook (pynput fires callbacks on
        the hook thread), where Windows silently removes the hook if we stall
        past LowLevelHooksTimeout - so only the atomic buffer handoff happens
        here; gating and everything that scales with recording length moves
        to the worker."""
        with self._lock:
            if not self._capturing:
                return
            self._capturing = False
            if self._watchdog is not None:
                self._watchdog.cancel()
                self._watchdog = None
            try:
                samples = self.source.stop()
            except Exception as exc:
                self._emit("ERROR", f"microphone: {exc}")
                return
        if cancel:
            self._emit("IDLE")
            return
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
            duration = len(samples) / self.cfg.sample_rate
            self.metrics = {"duration": round(duration, 3)}
            if not len(samples):
                self._emit("ERROR", "Microphone delivered no audio")
                continue
            if duration < self.cfg.min_duration_s:
                self._emit("NOSPEECH", f"recording too short ({duration:.2f}s), ignored")
                self._idle_after_result()
                continue
            voiced = voiced_seconds(samples, self.cfg.sample_rate, self.cfg.silence_threshold)
            if voiced < self.cfg.min_speech_s:
                # silence must never reach Whisper - it hallucinates ("Thank you.")
                self._emit("NOSPEECH", f"no speech detected ({voiced:.2f}s above the "
                                       f"{self.cfg.silence_threshold} RMS gate), ignored")
                self._idle_after_result()
                continue
            self._emit("TRANSCRIBING", f"{duration:.1f}s of audio ...")
            try:
                with self.infer_lock:
                    text, infer_s = self.transcriber.transcribe(samples)
            except Exception as e:
                self._emit("ERROR", f"transcription failed: {e}")
                self._idle_after_result()
                continue
            if not text:
                self._emit("NOSPEECH", "(no speech detected)")
                self._idle_after_result()
                continue
            if self._stop.is_set():
                return
            inject.inject_text(
                text,
                method=self.cfg.injection_method,
                restore_clipboard=self.cfg.restore_clipboard,
                paste_delay_ms=self.cfg.paste_delay_ms,
            )
            total_s = time.perf_counter() - t_released
            self.metrics.update(inference=round(infer_s, 3), latency=round(total_s, 3))
            preview = text if len(text) <= 80 else text[:77] + "..."
            self._emit("INJECTED", f'"{preview}"')
            self._idle_after_result(
                f"latency {total_s:.2f}s total ({infer_s:.2f}s inference "
                f"on {self.transcriber.device})")

    # -- lifecycle -----------------------------------------------------------

    def start(self):
        threading.Thread(target=self._run_worker, daemon=True).start()
        threading.Thread(target=self._hotkey_watchdog, daemon=True).start()
        if not self._loading:  # a pending swap installs the hook when it lands
            self.hotkey.start()
        if self.transcriber is not None:
            self._emit("READY", self._ready_detail())
        elif not self._loading:  # serve mode boots without a model installed
            self._emit("NO_MODEL", "no model installed: open Settings to download one")

    def _hotkey_watchdog(self):
        """Periodically re-register the keyboard hook: Windows drops low-level
        hooks whose callbacks stall (see rearm_if_idle), and a dead hook is
        otherwise indistinguishable from silence - this makes the hotkey (and
        with it the overlay) heal without an app restart. rearm_if_idle skips
        genuinely-live interactions itself; only a model load (hook parked on
        purpose) is knowledge it doesn't have."""
        while not self._stop.wait(REARM_INTERVAL_S):
            if self._loading or self.paused:
                continue
            try:
                with self._hotkey_lock:
                    self.hotkey.rearm_if_idle()
            except Exception:
                traceback.print_exc()

    def shutdown(self):
        self._stop.set()
        try:
            self.hotkey.stop()
        finally:
            self._on_deactivate(cancel=True)
            self.source.close()
            self._queue.put(None)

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
        new = HotkeyListener(spec, mode, self._on_activate, self._on_deactivate, self.cancel)
        with self._hotkey_lock:
            old = self.hotkey
            if not self.paused:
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
        self._emit("NO_MODEL", "no model loaded: open Settings to download one")

    def swap_transcriber(self, model_dir: str, device: str):
        """Reload the pipeline in the background (used when model/device change)."""
        def work():
            self._loading = True
            self._emit("LOADING", f"loading {Path(model_dir).name} on {device} ...")
            # The genai Whisper ctor holds the GIL for the whole compile
            # (1.3s cached, minutes cold): one keypress during that stalls the
            # low-level hook past Windows' timeout and gets it silently
            # removed, killing the hotkey until restart. Unhook for the
            # duration - _loading already blocks activation anyway.
            with self._hotkey_lock:
                self.hotkey.stop()
            try:
                t = build_transcriber(self.cfg, device=device, model_dir=model_dir)
            except Exception as e:
                self.transcriber = None
                self._emit("ERROR", f"model load failed: {e}")
            else:
                self.active_model = Path(model_dir).name
                self.transcriber = t
                self.cfg.device = device
                self._emit("READY", self._ready_detail())
            finally:
                self._loading = False
                with self._hotkey_lock:
                    if not self.paused and not self._stop.is_set():
                        self.hotkey.start()

        threading.Thread(target=work, daemon=True).start()
