"""Microphone capture: 16 kHz mono float32, buffered only while active."""

import sys
import queue
from concurrent.futures import Future
import threading
import time
import wave
from functools import wraps

import numpy as np
import sounddevice as sd

_STALL_REOPEN_S = 1.0   # no callback for this long = the stream is dead
_REOPEN_RETRY_S = 5.0   # failed-reopen backoff (device unplugged, ...)
_REOPEN_LOG_EVERY_S = 600.0  # identical reopen failures: one recap line per 10 min
_WATCHDOG_TICK_S = 1.0


def serialized(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        if threading.current_thread() is self._owner:
            return fn(self, *args, **kwargs)
        with self._io:
            if self._closed.is_set():
                return fn(self, *args, **kwargs)
            result = Future()
            self._requests.put((result, fn, args, kwargs))
            try:
                return result.result()
            finally:
                if self._closed.is_set():
                    self._owner.join()
    return call


class MicSource:
    """Buffers mic audio between start() and stop().

    Idle streams close unless keep_open is explicitly enabled. The lifecycle
    lock is separate from the callback lock so stop can drain callbacks.

    Taps (add_tap/remove_tap) receive every block regardless of capturing -
    the continuous feed behind streaming session. A tap runs on the PortAudio
    thread and must only hand the block off (queue.put_nowait); taps keep
    the stream open like keep_open does.

    A watchdog thread owns stream liveness: WASAPI streams silently stop
    delivering callbacks on device sleep / Bluetooth profile switches, which
    would freeze the buffer mid-dictation (losing the tail) or leave the next
    capture empty. The watchdog reopens a stalled stream within ~1 s; stop()
    logs any shortfall it couldn't cover.
    """

    def __init__(self, sample_rate=16000, device=None, keep_open=False):
        self._io = threading.RLock()
        self.error = None
        self.sample_rate = sample_rate
        self.spec = device
        self.device = None
        self.name = None
        self.rms = 0.0
        try:
            self._resolve()
        except Exception as exc:
            self.error = str(exc)
        self.keep_open = keep_open
        self.level = 0.0  # smoothed raw RMS while capturing (for the level meters)
        self.monitor = False  # keep .level updating while idle (settings mic preview)
        self._capturing = False
        self._chunks = []
        self._taps = ()  # copy-on-write tuple: the callback iterates it lock-free
        self._lock = threading.Lock()
        self._stream = None
        self._last_frame = time.monotonic()  # last callback; liveness signal
        self._capture_t0 = time.monotonic()
        self._closed = threading.Event()
        self._reopen_failures = 0  # consecutive failed reopens (log dedupe)
        self._reopen_err = None
        self._reopen_logged_at = 0.0
        self._requests = queue.SimpleQueue()
        self._owner = threading.Thread(target=self._audio_loop, name="mic-io", daemon=True)
        self._owner.start()
        if keep_open:
            try:
                self._stream = self._open_stream()
            except Exception as e:
                # not fatal: the watchdog keeps retrying (device busy, ...)
                self.error = str(e)
                print(f"[audio] open failed: {e}; retrying in the background")
                self._last_frame = time.monotonic()  # arm the retry backoff

    @classmethod
    def from_config(cls, cfg) -> "MicSource":
        return cls(sample_rate=cfg.sample_rate, device=cfg.input_device,
                   keep_open=cfg.keep_mic_open)

    def _resolve(self):
        self.device = resolve_input_device(self.spec)
        self.name = sd.query_devices(self.device)["name"]
        if isinstance(self.spec, str) and self.name != self.spec:
            self.spec = self.name

    @property
    def active(self):
        try:
            return self._stream is not None and self._stream.active
        except Exception:
            return False

    @serialized
    def _open_stream(self):
        if self._closed.is_set():
            raise RuntimeError("Microphone closed")
        if self._com_error:
            raise RuntimeError(self._com_error)
        try:
            self._resolve()
        except Exception as exc:
            self.error = str(exc)
            self.name = None
            raise
        # Retry a transient host failure once, on exactly the same endpoint.
        for attempt in range(2):
            try:
                stream = sd.InputStream(
                    samplerate=self.sample_rate, channels=1, dtype="float32",
                    device=self.device, callback=self._callback,
                    extra_settings=_wasapi_extra(self.device),
                )
                try:
                    stream.start()
                except Exception:
                    stream.close()
                    raise
                break
            except Exception as exc:
                if attempt or exc.args[1:2] != (-9999,):
                    raise
                time.sleep(0.1)
        self.error = None
        self._last_frame = time.monotonic()  # fresh grace period for callbacks
        return stream

    def _callback(self, indata, frames, time_info, status):
        self._last_frame = time.monotonic()
        taps = self._taps
        if self._capturing or taps:
            block = indata[:, 0].copy()
            if self._capturing:
                with self._lock:
                    if self._capturing:
                        self._chunks.append(block)
            for tap in taps:
                tap(block)
        if self.monitor:
            self.rms = float(np.std(indata[:, 0]))
        if self._capturing or self.monitor or taps:
            self.level = smooth_level(self.level, indata[:, 0])
        else:
            self.level = 0.0

    def _wanted(self) -> bool:
        """Whether something needs the stream open right now."""
        return bool(self.keep_open or self._capturing or self.monitor or self._taps)

    @serialized
    def set_monitor(self, on: bool):
        """Level metering while not capturing; opens the stream if needed."""
        if on and self._stream is None:
            self._stream = self._open_stream()
        self.monitor = on
        if not on and not self._wanted():
            self._close_stream()

    @serialized
    def add_tap(self, fn):
        """Feed every block (float32 mono, callback-sized) to fn from now on."""
        if self._stream is None:
            self._stream = self._open_stream()
        self._taps = (*self._taps, fn)

    @serialized
    def remove_tap(self, fn):
        self._taps = tuple(t for t in self._taps if t != fn)
        if not self._wanted():
            self._close_stream()

    def _close_stream(self):
        if self._stream is not None:
            stream, self._stream = self._stream, None
            try:
                stream.stop()
            finally:
                stream.close()

    def _audio_loop(self):
        # Preview, hotkeys and recovery must share one COM-initialized thread.
        com = None
        self._com_error = None
        if sys.platform == "win32":
            try:
                import ctypes
                ole = ctypes.OleDLL("ole32")
                ole.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
                com = ole
            except OSError as exc:
                self._com_error = str(exc)
        try:
            while not self._closed.is_set():
                try:
                    result, fn, args, kwargs = self._requests.get(timeout=_WATCHDOG_TICK_S)
                except queue.Empty:
                    try:
                        self._ensure_alive()
                    except Exception as exc:
                        print(f"[audio] watchdog: {exc}")
                    continue
                try:
                    result.set_result(fn(self, *args, **kwargs))
                except BaseException as exc:
                    result.set_exception(exc)
                finally:
                    # Avoid retaining the last recording while the queue is idle.
                    del result, fn, args, kwargs
        finally:
            if com:
                com.CoUninitialize.restype = None
                com.CoUninitialize()

    @serialized
    def _ensure_alive(self):
        """Reopen the stream if it stopped delivering callbacks (device sleep,
        Bluetooth profile switch, driver reset). Costs one property read when
        healthy."""
        if self._closed.is_set() or not self._wanted():
            return
        stream = self._stream
        if stream is not None:
            if self.active and time.monotonic() - self._last_frame < _STALL_REOPEN_S:
                return
            print(f"[audio] input stream stalled "
                  f"({time.monotonic() - self._last_frame:.1f}s without frames); reopening")
            self._stream = None
            try:
                stream.abort()
            finally:
                stream.close()
        elif not self._wanted():
            return  # closed on purpose (keep_open=False, idle)
        elif time.monotonic() - self._last_frame < _REOPEN_RETRY_S:
            return  # recent failed attempt; don't hammer a missing device
        try:
            self._stream = self._open_stream()  # stamps _last_frame
        except Exception as e:
            self.error = str(e)
            self._log_reopen_failure(str(e))
            self._last_frame = time.monotonic()  # backoff until the next retry
            return
        if self._reopen_failures:
            print(f"[audio] input stream reopened after "
                  f"{self._reopen_failures} failed attempts")
            self._reopen_failures = 0
            self._reopen_err = None

    def _log_reopen_failure(self, err: str):
        # one line per distinct error, then a recap every 10 min: a device
        # that never opens is retried every 5 s and once wrote 500k identical
        # lines (83 MB of engine.log)
        self._reopen_failures += 1
        now = time.monotonic()
        if err == self._reopen_err and now - self._reopen_logged_at < _REOPEN_LOG_EVERY_S:
            return
        recap = f" (attempt {self._reopen_failures})" if err == self._reopen_err else ""
        print(f"[audio] reopen failed: {err}{recap}")
        self._reopen_err = err
        self._reopen_logged_at = now

    @serialized
    def start(self):
        if self._stream is None:
            try:
                self._stream = self._open_stream()
            except Exception as exc:
                self.error = str(exc)
                raise
        with self._lock:
            self._chunks = []
            self._capturing = True
            self._capture_t0 = time.monotonic()

    @serialized
    def stop(self) -> np.ndarray:
        with self._lock:
            self._capturing = False
            chunks, self._chunks = self._chunks, []
            held = time.monotonic() - self._capture_t0
        if not self._wanted():
            self._close_stream()
        samples = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
        delivered = len(samples) / self.sample_rate
        if held - delivered > 1.0:
            # capture-loss diagnostic: the stream stopped delivering
            # mid-recording for longer than the watchdog could hide
            print(f"[audio] captured {delivered:.1f}s over a {held:.1f}s hold - "
                  f"the input stream stalled mid-recording")
        return samples

    @serialized
    def close(self):
        self._closed.set()
        self._taps = ()
        self.monitor = False
        with self._lock:
            self._capturing = False
            self._chunks.clear()
        self._close_stream()


class WavSource:
    """Test stand-in for the mic: 'recording' yields the samples of a WAV file.

    Taps get the file replayed on a loop in 80 ms blocks at real time with
    0.5 s of silence between repeats - a streaming-session stand-in for the
    protocol tests."""

    _BLOCK = 1280

    def __init__(self, path, sample_rate=16000):
        self.sample_rate = sample_rate
        self.level = 0.0
        self._samples = load_wav_mono(path, sample_rate)
        self._path = str(path)
        self._taps = ()
        self._replay = None  # (thread, stop event) while any tap is attached

    def start(self):
        pass

    def stop(self) -> np.ndarray:
        return self._samples

    def close(self):
        self._taps = ()
        self._stop_replay()

    def add_tap(self, fn):
        self._taps = (*self._taps, fn)
        if self._replay is None:
            stop = threading.Event()
            thread = threading.Thread(target=self._replay_loop, args=(stop,), daemon=True)
            self._replay = (thread, stop)
            thread.start()

    def remove_tap(self, fn):
        self._taps = tuple(t for t in self._taps if t != fn)
        if not self._taps:
            self._stop_replay()

    def _stop_replay(self):
        if self._replay is not None:
            self._replay[1].set()
            self._replay = None

    def _replay_loop(self, stop):
        gap = np.zeros(int(self.sample_rate * 0.5), dtype=np.float32)
        loop = np.concatenate([self._samples, gap])
        period = self._BLOCK / self.sample_rate
        pos, t_next = 0, time.monotonic()
        while not stop.is_set():
            block = loop[pos:pos + self._BLOCK]
            pos = (pos + self._BLOCK) % len(loop)
            if len(block) < self._BLOCK:  # wrap: pad the last partial block
                block = np.concatenate([block, np.zeros(self._BLOCK - len(block), np.float32)])
            self.level = smooth_level(self.level, block)
            for tap in self._taps:
                tap(block)
            t_next += period
            delay = t_next - time.monotonic()
            if delay > 0:
                stop.wait(delay)


def _wasapi_hostapi() -> int | None:
    for i, api in enumerate(sd.query_hostapis()):
        if "wasapi" in api["name"].lower():
            return i
    return None


def _wasapi_extra(device):
    """Extra stream settings when `device` is a WASAPI endpoint, else None.

    WASAPI shared-mode streams reject rates the endpoint doesn't run at
    natively (a 48 kHz-only mic won't open at 16 kHz, PaErrorCode -9997);
    auto_convert asks the WASAPI engine to resample. Named device selection
    always resolves to WASAPI entries (list_input_devices), so without this
    any 48 kHz-native mic picked by name fails to open."""
    try:
        index = device if device is not None else sd.default.device[0]
        if sd.query_devices(index)["hostapi"] == _wasapi_hostapi():
            return sd.WasapiSettings(auto_convert=True)
    except Exception:
        pass
    return None


def list_input_devices() -> list[tuple[int, str]]:
    """Capture-capable devices as (index, name) - the one place that defines
    what counts as an input device.

    Windows exposes every mic once per host API (MME truncates names to 31
    chars, DirectSound adds "Primary Sound Capture Driver", WDM-KS adds bare
    pin names like "Input 1"), so keep only the WASAPI entries when that host
    API has any; fall back to everything otherwise."""
    inputs = [(i, d) for i, d in enumerate(sd.query_devices())
              if d["max_input_channels"] > 0]
    wasapi = _wasapi_hostapi()
    preferred = [(i, d) for i, d in inputs if d["hostapi"] == wasapi]
    return [(i, d["name"]) for i, d in (preferred or inputs)]


def default_input_index() -> int | None:
    """Global index of the default capture device, taken from the same host
    API that list_input_devices() reports (PortAudio's global default lives
    on MME, which the WASAPI filter above excludes)."""
    wasapi = _wasapi_hostapi()
    if wasapi is not None:
        idx = sd.query_hostapis(wasapi)["default_input_device"]
        if isinstance(idx, int) and idx >= 0:
            return idx
    idx = sd.default.device[0]
    return idx if isinstance(idx, int) and idx >= 0 else None


def resolve_input_device(spec):
    if spec is None:
        index = default_input_index()
        if index is not None:
            return index
    else:
        devices = list_input_devices()
        if type(spec) is int and spec in dict(devices):
            return spec
        if isinstance(spec, str):
            exact = [i for i, name in devices if name.casefold() == spec.casefold()]
            if len(exact) == 1:
                return exact[0]
            if not exact:
                try:
                    repaired = spec.encode("cp1251").decode("utf-8")
                except UnicodeError:
                    repaired = None
                matches = [i for i, name in devices if name == repaired]
                if len(matches) == 1:
                    return matches[0]
    raise ValueError("Microphone unavailable or ambiguous. Select the system default or another input.")


def recommend_threshold(noise, speech):
    if len(noise) < 10 or len(speech) < 10:
        raise ValueError("Not enough audio samples")
    floor = float(np.percentile(noise, 90))
    voice = float(np.percentile(speech, 80))
    if not 0 <= floor < voice / 1.5 or voice < 0.0001:
        raise ValueError("Speech too quiet. Repeat calibration.")
    return round(max(0.00001, min(1, floor + (voice - floor) * 0.2)), 5)


def format_input_devices() -> str:
    default_in = default_input_index()
    lines = [f"  [{i}] {name}{' (default)' if i == default_in else ''}"
             for i, name in list_input_devices()]
    return "\n".join(lines) or "  (no input devices found)"


def smooth_level(level: float, block: np.ndarray) -> float:
    """The level meters' raw RMS with fast attack / slow decay; display
    scaling is the UI's job."""
    return max(float(np.sqrt(np.mean(np.square(block)))), level * 0.7)


RMS_FRAME_S = 0.032  # the speech gate's frame


def frame_rms(samples: np.ndarray, sample_rate: int) -> np.ndarray:
    """Per-frame RMS over RMS_FRAME_S frames, mic DC offset removed (a
    trailing partial frame is dropped)."""
    frame = max(1, int(sample_rate * RMS_FRAME_S))
    usable = len(samples) - len(samples) % frame
    if usable == 0:
        return np.zeros(0, dtype=np.float32)
    frames = (samples[:usable] - float(samples.mean())).reshape(-1, frame)
    return np.sqrt(np.mean(np.square(frames), axis=1))


def voiced_seconds(samples: np.ndarray, sample_rate: int, rms_threshold: float) -> float:
    """Seconds of audio whose 32 ms frames exceed the RMS threshold.

    Used as a speech gate: Whisper reliably hallucinates phrases like
    "Thank you." when given silence, so silent recordings must never
    reach the model.
    """
    rms = frame_rms(samples, sample_rate)
    return float(np.count_nonzero(rms > rms_threshold)) * RMS_FRAME_S


def load_wav_mono(path, target_rate) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        width = w.getsampwidth()
        channels = w.getnchannels()
        raw = w.readframes(w.getnframes())

    if width == 2:
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif width == 4:
        samples = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif width == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {width} bytes")

    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)

    if rate != target_rate:
        # linear interpolation resample - fine for speech
        target_len = int(round(len(samples) * target_rate / rate))
        samples = np.interp(
            np.linspace(0.0, len(samples) - 1, target_len),
            np.arange(len(samples)),
            samples,
        ).astype(np.float32)

    return np.ascontiguousarray(samples, dtype=np.float32)
