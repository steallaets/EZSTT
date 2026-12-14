"""Streaming mode: continuous transcription of the microphone.

The mic callback hands blocks to a bounded queue (the tap); one worker per
session drains it, feeds the model's streamer (inference under
App.infer_lock, shared with push-to-talk), writes the transcript files and
publishes to the Hub (protocol events + the forwarder's waiter).

Two streamers: Parakeet models stream natively through their chunked pass
(ezstt.parakeet.ParakeetChunkStreamer: committed text every chunk plus a
tentative tail, ~0.9 s behind speech with Parakeet-Unified); Whisper models
have no carried decoder state, so SegmentStreamer below cuts the audio into
utterances at pauses and transcribes each one whole (no tentative text).
"""

import queue
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

import numpy as np

from ezstt import paths, transcript
from ezstt.audio import RMS_FRAME_S, frame_rms
from ezstt.parakeet import ParakeetChunkStreamer

SAMPLE_RATE = 16000
QUEUE_BLOCKS = 2000                    # mic blocks queued before drops (a WASAPI
                                       # callback is 10-80 ms: 20 s to 2.7 min)
GAP_FILL_S = 1.0                       # delivered audio lagging wall time by this
                                       # much (stream stall) is patched with zeros

# Whisper fallback endpointing
_SEG_END_SILENCE_S = 0.7
_SEG_MAX_S = 25.0
_SEG_MAX_LEAD_SILENCE_S = 10.0


class StreamError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class SegmentStreamer:
    """Whisper fallback: cut the stream into utterances at pauses (or at a
    length cap) and transcribe each one whole. No tentative text. The gate
    is the dictation gate (audio.frame_rms / cfg.silence_threshold)."""

    def __init__(self, transcriber, infer_lock, silence_threshold, min_speech_s,
                 on_committed, on_tentative):
        self._t = transcriber
        self._lock = infer_lock
        self._threshold = float(silence_threshold)
        self._min_speech_s = float(min_speech_s)
        self._on_committed = on_committed
        self._on_tentative = on_tentative
        self._seg = np.zeros(0, dtype=np.float32)  # the utterance being collected
        self._seg_start = 0                        # its absolute sample index

    @property
    def audio_s(self) -> float:
        return (self._seg_start + len(self._seg)) / SAMPLE_RATE

    def feed(self, block):
        self._seg = np.concatenate([self._seg, np.asarray(block, dtype=np.float32).reshape(-1)])
        rms = frame_rms(self._seg, SAMPLE_RATE)  # <= 25 s: a fraction of a ms
        voiced = np.flatnonzero(rms > self._threshold)
        n = len(rms)
        if not len(voiced):
            if n * RMS_FRAME_S > _SEG_MAX_LEAD_SILENCE_S:
                self._advance(n)  # nothing said for a while: don't hoard silence
            return
        trailing_silence = (n - 1 - voiced[-1]) * RMS_FRAME_S
        if trailing_silence >= _SEG_END_SILENCE_S and len(voiced) * RMS_FRAME_S >= self._min_speech_s:
            self._cut(n)
        elif n * RMS_FRAME_S >= _SEG_MAX_S:
            tail = int(5.0 / RMS_FRAME_S)
            self._cut(max(n - tail + int(np.argmin(rms[-tail:])), 1))

    def flush(self):
        self._cut(len(self._seg) // int(SAMPLE_RATE * RMS_FRAME_S))
        self._on_tentative(self.audio_s, "")

    def _advance(self, frames) -> np.ndarray:
        """Drop the first `frames` RMS frames from the segment; returns them."""
        cut = frames * int(SAMPLE_RATE * RMS_FRAME_S)
        head, self._seg = self._seg[:cut], self._seg[cut:]
        self._seg_start += cut
        return head

    def _cut(self, frames):
        """Transcribe the segment's first `frames` RMS frames; keep the rest."""
        if frames <= 0:
            return
        seg_start = self._seg_start
        segment = self._advance(frames)
        voiced = np.flatnonzero(frame_rms(segment, SAMPLE_RATE) > self._threshold)
        if len(voiced) * RMS_FRAME_S < self._min_speech_s:
            return  # silence must never reach Whisper (it hallucinates)
        with self._lock:
            text, _ = self._t.transcribe(segment)
        text = text.strip()
        if text:
            frame = int(SAMPLE_RATE * RMS_FRAME_S)
            self._on_committed((seg_start + voiced[0] * frame) / SAMPLE_RATE,
                               (seg_start + (voiced[-1] + 1) * frame) / SAMPLE_RATE, " " + text)


class Hub:
    """Session state shared with the protocol server and the forwarder. Every
    change wakes the waiters; `gen` changes on session start/stop so a
    waiter returns on those too."""

    def __init__(self):
        self.cond = threading.Condition()
        self.live = False
        self.gen = 0
        self.session = None
        self.committed = []   # seq is dense 1..n: committed[i]["seq"] == i + 1
        self.seq = 0
        self.tentative = ""
        self.audio_s = 0.0
        self.last_session_id = None
        self.closed = False

    def start(self, session):
        with self.cond:
            self.live = True
            self.session = session
            self.committed = []
            self.seq = 0
            self.tentative = ""
            self.audio_s = 0.0
            self.gen += 1
            self.cond.notify_all()

    def commit(self, seg):
        with self.cond:
            self.committed.append(seg)
            self.seq = seg["seq"]
            self.audio_s = seg["audio_s"]
            self.cond.notify_all()

    def set_tentative(self, audio_s, text) -> bool:
        """False when nothing changed (silence): no waiter needs waking."""
        with self.cond:
            self.audio_s = max(self.audio_s, audio_s)
            if text == self.tentative:
                return False
            self.tentative = text
            self.cond.notify_all()
            return True

    def stop(self, session):
        with self.cond:
            self.live = False
            self.session = session
            self.tentative = ""
            if session:
                self.last_session_id = session.get("id")
            self.gen += 1
            self.cond.notify_all()

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def wake(self):
        """Wake every waiter without changing anything (forwarder shutdown)."""
        with self.cond:
            self.cond.notify_all()

    def text(self) -> str:
        with self.cond:
            return transcript.render_text(self.committed)

    def snapshot(self, since=None) -> dict:
        """The public session view; `since` adds the segments after that seq."""
        with self.cond:
            snap = {
                "live": self.live,
                "session": self.session,
                "seq": self.seq,
                "tentative": self.tentative,
                "audio_s": self.audio_s,
                "last_session_id": self.last_session_id,
            }
            if since is not None:
                snap["committed"] = self.committed[since:]
            return snap

    def wait_for(self, predicate, timeout) -> bool:
        with self.cond:
            return self.cond.wait_for(predicate, timeout=timeout)


class _Session:
    """One recording's worker-side state (built under the controller lock,
    then owned by the worker thread)."""

    def __init__(self, meta, streamer, writer, transcriber, source):
        self.meta = meta
        self.streamer = streamer
        self.writer = writer
        self.transcriber = transcriber  # the model the session started on
        self.source = source
        self.queue = queue.Queue(maxsize=QUEUE_BLOCKS)
        self.t0 = time.monotonic()
        self.stopping = threading.Event()
        self.received = 0   # samples handed to the tap
        self.filled = 0     # zeros inserted for stalls
        self.dropped = 0


class StreamController:
    def __init__(self, send, get_app, cfg):
        self._send = send        # protocol event sink
        self._get_app = get_app  # -> App | None
        self.cfg = cfg
        self.hub = Hub()
        self._lock = threading.Lock()
        self._worker = None
        self._s: _Session | None = None

    # -- public ---------------------------------------------------------------

    @property
    def live(self) -> bool:
        return self._worker is not None

    def status(self, with_text=True) -> dict:
        snap = self.hub.snapshot()
        s = self._s
        snap["text"] = self.hub.text() if with_text and snap["live"] else ""
        snap["elapsed_s"] = round(time.monotonic() - s.t0, 1) if s else None
        return snap

    def start(self, title=None) -> dict:
        with self._lock:
            if self._worker is not None:
                raise StreamError("already_recording", "already recording")
            app = self._get_app()
            if app is None or app.is_loading:
                raise StreamError("loading", "the model is still loading")
            transcriber = app.transcriber
            if transcriber is None:
                raise StreamError("no_model", "no model loaded")
            source = app.source
            if not hasattr(source, "add_tap"):
                raise StreamError("mic_error", "microphone unavailable")
            meta = {
                "id": transcript.new_session_id(),
                "title": (str(title).strip() if title else "")[:120],
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "model": Path(self.cfg.model_dir).name if self.cfg.model_dir else "",
                "device": getattr(transcriber, "device", self.cfg.device),
                "sample_rate": SAMPLE_RATE,
            }
            streamer = self._make_streamer(transcriber, app.infer_lock)
            try:
                writer = transcript.SessionWriter(
                    paths.transcripts_dir(), meta, self.cfg.stream_save_audio)
            except OSError as e:
                raise StreamError("io_error", f"could not create the transcript: {e}")
            s = _Session(meta, streamer,
                         writer, transcriber, source)
            s.tap = lambda block: self._tap(s, block)
            try:
                source.add_tap(s.tap)
            except Exception as exc:
                writer.close({"ended_at": meta["started_at"], "duration_s": 0, "words": 0})
                raise StreamError("mic_error", str(exc)) from exc
            self._s = s
            self.hub.start(meta)
            self._worker = threading.Thread(target=self._run, args=(s, app),
                                            name="stream-worker", daemon=True)
            self._send({"event": "stream", "kind": "started", "session": meta})
            self._worker.start()
        return meta

    def stop(self) -> dict | None:
        with self._lock:
            worker, s = self._worker, self._s
            if worker is None:
                return None
            if not s.stopping.is_set():
                s.stopping.set()
                with self.hub.cond:
                    self.hub.live = False
                    self.hub.cond.notify_all()
                s.source.remove_tap(s.tap)
        worker.join(timeout=30)
        if worker.is_alive():
            raise StreamError("timeout", "Recording is still finalizing")
        return self.hub.snapshot().get("session")

    # -- internals --------------------------------------------------------------

    def _make_streamer(self, transcriber, infer_lock):
        if hasattr(transcriber, "encode_window"):  # a Parakeet: chunked streaming
            return ParakeetChunkStreamer(transcriber, infer_lock,
                                         on_committed=self._commit, on_tentative=self._tentative)
        return SegmentStreamer(transcriber, infer_lock, self.cfg.silence_threshold,
                               self.cfg.min_speech_s, self._commit, self._tentative)

    def _tap(self, s, block):
        if s.stopping.is_set():
            return
        try:
            s.queue.put_nowait(block)
            s.received += len(block)
        except queue.Full:
            s.dropped += 1

    def _commit(self, t0, t1, text):
        s = self._s
        seg = {"seq": self.hub.seq + 1, "t0": round(t0, 2), "t1": round(t1, 2),
               "audio_s": round(s.streamer.audio_s, 2), "text": text}
        s.writer.write_segment(seg)
        self.hub.commit(seg)
        self._send({"event": "stream", "kind": "committed", **seg})

    def _tentative(self, audio_s, text):
        # silence produces the same empty tail pass after pass: not an event
        if self.hub.set_tentative(audio_s, text):
            self._send({"event": "stream", "kind": "tentative",
                        "audio_s": round(audio_s, 2), "text": text})

    def _run(self, s: _Session, app):
        error = None
        try:
            while True:
                try:
                    blocks = [s.queue.get(timeout=0.1)]
                except queue.Empty:
                    if s.stopping.is_set():
                        break
                    continue
                while True:  # drain a burst into one pass
                    try:
                        blocks.append(s.queue.get_nowait())
                    except queue.Empty:
                        break
                stop = any(b is None for b in blocks)  # (`in` would compare arrays)
                for block in blocks:
                    if block is None:
                        break
                    s.writer.write_audio(block)
                    s.streamer.feed(block)
                if stop:
                    break
                if app.transcriber is not s.transcriber:
                    error = "model changed - recording stopped"
                    break
                self._fill_gap(s)
            s.streamer.flush()
        except Exception as e:
            traceback.print_exc()
            error = f"recording failed: {e}"
        finally:
            try:
                self._finish(s, error)
            finally:
                with self._lock:
                    self._s = self._worker = None

    @staticmethod
    def _fill_gap(s: _Session):
        """A stalled input stream (device sleep, reopen) delivers nothing for
        a while; patch the hole with silence so timestamps stay on the clock."""
        expected = int((time.monotonic() - s.t0) * SAMPLE_RATE)
        lag = expected - (s.received + s.filled)
        if lag > GAP_FILL_S * SAMPLE_RATE:
            zeros = np.zeros(lag - SAMPLE_RATE // 4, dtype=np.float32)
            s.filled += len(zeros)
            print(f"[stream] input gap of {len(zeros) / SAMPLE_RATE:.1f}s filled with silence")
            s.writer.write_audio(zeros)
            s.streamer.feed(zeros)

    def _finish(self, s: _Session, error):
        with self._lock:
            if not s.stopping.is_set():
                s.stopping.set()
                try:
                    s.source.remove_tap(s.tap)
                except Exception as exc:
                    error = str(exc)
        end = {"ended_at": datetime.now().isoformat(timespec="seconds"),
               "duration_s": round(time.monotonic() - s.t0, 1),
               "words": len(self.hub.text().split())}
        if error:
            end["error"] = error
        try:
            files = s.writer.close(end)
        except OSError as e:
            print(f"[stream] could not finalize the transcript: {e}")
            files = s.writer.files
        if s.dropped:
            print(f"[stream] {s.dropped} audio blocks dropped (worker fell behind)")
        session = {**s.meta, **end, "files": files}
        self.hub.stop(session)
        kind = "error" if error else "stopped"
        self._send({"event": "stream", "kind": kind, "session": session,
                    **({"message": error} if error else {})})
