"""Microphone capture: 16 kHz mono float32, buffered only while active."""

import threading
import time
import wave

import numpy as np
import sounddevice as sd

_STALL_REOPEN_S = 1.0   # no callback for this long = the stream is dead
_REOPEN_RETRY_S = 5.0   # failed-reopen backoff (device unplugged, ...)
_WATCHDOG_TICK_S = 1.0


class MicSource:
    """Buffers mic audio between start() and stop().

    By default the input stream stays open the whole time: opening the device
    on each hotkey press costs 100-300 ms and clips the start of the utterance.
    While not capturing, incoming frames are discarded immediately - nothing is
    stored. Set keep_open=False to open the device only while the key is held.

    A watchdog thread owns stream liveness: WASAPI streams silently stop
    delivering callbacks on device sleep / Bluetooth profile switches, which
    would freeze the buffer mid-dictation (losing the tail) or leave the next
    capture empty. The watchdog reopens a stalled stream within ~1 s; stop()
    logs any shortfall it couldn't cover.
    """

    def __init__(self, sample_rate=16000, device=None, keep_open=True):
        self.sample_rate = sample_rate
        self.device = resolve_input_device(device)
        self.keep_open = keep_open
        self.level = 0.0  # smoothed raw RMS while capturing (for the level meters)
        self.monitor = False  # keep .level updating while idle (settings mic preview)
        self._capturing = False
        self._chunks = []
        self._lock = threading.Lock()
        self._stream = None
        self._last_frame = time.monotonic()  # last callback; liveness signal
        self._capture_t0 = time.monotonic()
        self._closed = threading.Event()
        if keep_open:
            self._stream = self._open_stream()
        threading.Thread(target=self._watchdog, daemon=True).start()

    @classmethod
    def from_config(cls, cfg) -> "MicSource":
        return cls(sample_rate=cfg.sample_rate, device=cfg.input_device,
                   keep_open=cfg.keep_mic_open)

    def _open_stream(self):
        stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="float32",
            device=self.device,
            callback=self._callback,
        )
        stream.start()
        self._last_frame = time.monotonic()  # fresh grace period for callbacks
        return stream

    def _callback(self, indata, frames, time_info, status):
        self._last_frame = time.monotonic()
        if self._capturing:
            with self._lock:
                if self._capturing:
                    self._chunks.append(indata[:, 0].copy())
        if self._capturing or self.monitor:
            rms = float(np.sqrt(np.mean(np.square(indata[:, 0]))))
            # raw RMS, fast attack / slow decay; display scaling is the UI's job
            self.level = max(rms, self.level * 0.7)
        else:
            self.level = 0.0

    def set_monitor(self, on: bool):
        """Level metering while not capturing; opens the stream if needed."""
        self.monitor = on
        if on and self._stream is None:
            self._stream = self._open_stream()
        elif not on and not self.keep_open and not self._capturing:
            self.close()

    def _watchdog(self):
        # sole caller of _ensure_alive: single writer for stream swaps, and
        # never the hook thread (a reopen costs 100-300 ms of device I/O)
        while not self._closed.wait(_WATCHDOG_TICK_S):
            try:
                self._ensure_alive()
            except Exception as e:
                print(f"[audio] watchdog: {e}")

    def _ensure_alive(self):
        """Reopen the stream if it stopped delivering callbacks (device sleep,
        Bluetooth profile switch, driver reset). Costs one property read when
        healthy."""
        stream = self._stream
        if stream is not None:
            if stream.active and time.monotonic() - self._last_frame < _STALL_REOPEN_S:
                return
            print(f"[audio] input stream stalled "
                  f"({time.monotonic() - self._last_frame:.1f}s without frames); reopening")
            try:
                stream.abort()
                stream.close()
            except Exception:
                pass
            self._stream = None
        elif not (self.keep_open or self._capturing or self.monitor):
            return  # closed on purpose (keep_open=False, idle)
        elif time.monotonic() - self._last_frame < _REOPEN_RETRY_S:
            return  # recent failed attempt; don't hammer a missing device
        try:
            self._stream = self._open_stream()  # stamps _last_frame
        except Exception as e:
            print(f"[audio] reopen failed: {e}")
            self._last_frame = time.monotonic()  # backoff until the next retry

    def start(self):
        if self._stream is None:
            self._stream = self._open_stream()
        with self._lock:
            self._chunks = []
            self._capturing = True
            self._capture_t0 = time.monotonic()

    def stop(self) -> np.ndarray:
        with self._lock:
            self._capturing = False
            chunks, self._chunks = self._chunks, []
            held = time.monotonic() - self._capture_t0
        if not self.keep_open and self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        samples = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
        delivered = len(samples) / self.sample_rate
        if held - delivered > 1.0:
            # capture-loss diagnostic: the stream stopped delivering
            # mid-recording for longer than the watchdog could hide
            print(f"[audio] captured {delivered:.1f}s over a {held:.1f}s hold - "
                  f"the input stream stalled mid-recording")
        return samples

    def close(self):
        self._closed.set()
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None


class WavSource:
    """Test stand-in for the mic: 'recording' yields the samples of a WAV file."""

    def __init__(self, path, sample_rate=16000):
        self.sample_rate = sample_rate
        self.level = 0.0
        self._samples = load_wav_mono(path, sample_rate)
        self._path = str(path)

    def start(self):
        pass

    def stop(self) -> np.ndarray:
        return self._samples

    def close(self):
        pass


def _wasapi_hostapi() -> int | None:
    for i, api in enumerate(sd.query_hostapis()):
        if "wasapi" in api["name"].lower():
            return i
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
    """None -> default; int -> index; str -> first input device whose name contains it."""
    if spec is None or isinstance(spec, int):
        return spec
    matches = [i for i, name in list_input_devices() if str(spec).lower() in name.lower()]
    if not matches:
        raise ValueError(
            f"No input device matching {spec!r}. Run 'python main.py --list-devices' to see options."
        )
    return matches[0]


def format_input_devices() -> str:
    default_in = default_input_index()
    lines = [f"  [{i}] {name}{' (default)' if i == default_in else ''}"
             for i, name in list_input_devices()]
    return "\n".join(lines) or "  (no input devices found)"


def voiced_seconds(samples: np.ndarray, sample_rate: int, rms_threshold: float) -> float:
    """Seconds of audio whose 32 ms frames exceed the RMS threshold.

    Used as a speech gate: Whisper reliably hallucinates phrases like
    "Thank you." when given silence, so silent recordings must never
    reach the model.
    """
    if len(samples) == 0:
        return 0.0
    samples = samples - float(samples.mean())  # remove mic DC offset
    frame = max(1, int(sample_rate * 0.032))
    usable = len(samples) - len(samples) % frame
    if usable == 0:
        return 0.0
    frames = samples[:usable].reshape(-1, frame)
    rms = np.sqrt(np.mean(np.square(frames), axis=1))
    return float(np.count_nonzero(rms > rms_threshold)) * frame / sample_rate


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
