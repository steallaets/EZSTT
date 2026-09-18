"""Parakeet transcriber on plain OpenVINO (no genai pipeline exists for it).

FluidInference's parakeet-unified-en-0.6b export is four IRs - a mel front
end (dynamic, CPU), a static-window FastConformer encoder (the configured
device, CACHE_DIR blob cached), an LSTM prediction net and an RNNT joint
(both tiny, CPU); its file and port names live in an _IoSpec. The encoder
takes a [1,128,769] mel window (7.68 s); the joint emits 1025 token logits
(1024 SentencePiece pieces + blank at 1024). Trained with chunked attention,
the model streams well at 0.56 s of lookahead (the offline
parakeet-tdt-0.6b-v2 it replaced needed 2.9 s).

The decode loop is the general greedy transducer: a TDT joint (token logits
followed by duration logits) decodes with frame skips, a plain RNNT joint
as duration 0.

Every transcription - push-to-talk included - is the chunked streaming pass
of ParakeetChunkStreamer: a window [left context | chunk | lookahead] slides
over the audio, only the chunk's encoder frames are decoded, and the decoder
state is carried across chunks, so committed text is append-only. Measured
against human transcripts (tools/stream_bench.py) this beats decoding blind
back-to-back windows, which is what the offline batch path used to do. A
clip shorter than the window is one encoder pass either way.

Neither model hallucinates on silence - silent input decodes to zero tokens.
"""

import json
import time
from contextlib import nullcontext
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
MEL_HOP = 160              # 10 ms per mel frame; mel frames = 1 + samples // MEL_HOP
FRAME_SAMPLES = 1280       # one encoder frame (8 mel frames, 80 ms)
BLANK = 1024               # also the SOS convention for the prediction net
NUM_TOKENS = 1025          # 1024 SentencePiece tokens + blank
DURATIONS = (0, 1, 2, 3, 4)
MAX_SYMS_PER_FRAME = 10
CATCHUP_MAX_FRAMES = 64    # one streaming pass may commit up to 5.1 s when behind
_STATE_SHAPE = (2, 1, 640)


def tdt_decode_span(enc_frames, t_start, t_end, decode_step, joint_step,
                    state=None, emitted=None):
    """Greedy transducer decode over encoder frames [t_start, t_end) (NeMo
    GreedyTDTInfer semantics), returning (state, t_final).

    enc_frames: [T, hidden] float32.
    decode_step(token, h, c) -> (dec_out, h, c)   prediction net, one step
    joint_step(enc_frame, dec_out) -> logits: NUM_TOKENS token logits, for a
        TDT joint followed by len(DURATIONS) duration logits; a plain RNNT
        joint returns the token logits alone and decodes as duration 0
        (stay on the frame after a token, move one frame after a blank).
    state: (dec_out, h, c, tokens) carried across windows/chunks; None starts
    fresh (SOS convention: blank token + zero LSTM state primes dec_out).
    emitted: optional list receiving (frame, token) per emission (timestamps).
    t_final is where the loop stopped: a duration skip can overshoot t_end by
    up to max(DURATIONS)-1 frames, and a chunked caller must resume there
    rather than at t_end (re-visiting a skipped frame re-emits its token).
    """
    if state is None:
        dec_out, h, c = decode_step(BLANK, None, None)
        tokens = []
    else:
        dec_out, h, c, tokens = state

    t = t_start
    syms = 0  # symbols emitted on the current frame
    while t < t_end:
        logits = joint_step(enc_frames[t], dec_out)
        k = int(np.argmax(logits[:NUM_TOKENS]))
        dur = DURATIONS[int(np.argmax(logits[NUM_TOKENS:]))] if len(logits) > NUM_TOKENS else 0
        if k != BLANK:
            tokens.append(k)
            if emitted is not None:
                emitted.append((t, k))
            dec_out, h, c = decode_step(k, h, c)
            syms += 1
        if dur == 0:
            # duration 0 keeps decoding the same frame (multiple symbols);
            # blank or the per-frame cap forces progress so we never spin
            if k == BLANK or syms >= MAX_SYMS_PER_FRAME:
                t += 1
                syms = 0
        else:
            t += dur
            syms = 0
    return (dec_out, h, c, tokens), t


def greedy_tdt_decode(enc_frames, enc_len, decode_step, joint_step, state=None):
    """Greedy decode over one whole encoder window; see tdt_decode_span."""
    return tdt_decode_span(enc_frames, 0, enc_len, decode_step, joint_step, state)[0]


def detokenize_raw(tokens, vocab) -> str:
    """Pieces joined verbatim: a leading "▁" becomes a leading space and
    nothing is stripped, so consecutive chunks of one stream concatenate
    back into the exact batch text (a word split across a chunk boundary
    continues with a piece that has no "▁")."""
    return "".join(vocab.get(t, "") for t in tokens).replace("▁", " ")


def detokenize(tokens, vocab) -> str:
    return detokenize_raw(tokens, vocab).strip()


def _data_and_length(compiled, results):
    """Split outputs into (>=3-D data, 1-D length) by rank rather than by
    name - an export can leave output tensors unnamed or aliased."""
    arrs = [np.asarray(results[p]) for p in compiled.outputs]
    data = next(a for a in arrs if a.ndim >= 3)
    length = next((a for a in arrs if a.ndim == 1), None)
    return data, length


# ---------------------------------------------------------------------------

class _IoSpec:
    """The export's file and port names plus its streaming geometry."""

    def __init__(self, name, files, mel_inputs, enc_inputs, dec_inputs, dec_out,
                 joint_inputs, joint_layout, chunk_frames, right_frames):
        self.name = name
        self.files = files                # (mel, encoder, decoder, joint, vocab)
        self.mel_inputs = mel_inputs      # (audio, length) input names
        self.enc_inputs = enc_inputs      # (mel, length)
        self.dec_inputs = dec_inputs      # (token, h, c) + optional length name
        self.dec_out = dec_out            # decoder output tensor name
        self.joint_inputs = joint_inputs  # (encoder frame, decoder out)
        self.joint_layout = joint_layout  # shape of one joint input vector
        # streaming geometry in 80 ms encoder frames: commit cadence and
        # lookahead (tools/stream_bench.py sets these; see the class doc)
        self.chunk_frames = chunk_frames
        self.right_frames = right_frames


# Unified is trained for limited context: 0.56 s / 0.56 s is NVIDIA's
# "1.12 s latency" row and measured equal or better than the export's own
# 1.04 s / 1.04 s on every recording (tools/stream_bench.py), at ~0.9 s
# behind speech.
SPECS = {
    "parakeet-unified": _IoSpec(
        "Parakeet-Unified",
        ("nemotron_preprocessor", "nemotron_encoder", "nemotron_decoder",
         "nemotron_joint", "nemotron_vocab.json"),
        ("audio", "audio_length"), ("mel", "mel_length"),
        ("token", "h_in", "c_in", "token_length"), "decoder_out",
        ("encoder", "decoder"), (1, -1, 1),
        chunk_frames=7, right_frames=7),
}


def _ports(compiled) -> dict:
    """name -> output port, indexed by EVERY name a port carries (an export
    can leave several aliases on one tensor, and get_any_name() picks one)."""
    return {name: port for port in compiled.outputs for name in port.get_names()}


class ParakeetTranscriber:
    """A SPECS model. Streaming-facing surface (ParakeetChunkStreamer):
    window_frames / chunk_frames / right_frames, encode_window, decode_step,
    joint_step, vocab."""

    def __init__(self, model_dir, device="NPU", language="en", cache_dir=None,
                 spec=SPECS["parakeet-unified"]):
        # heavy DLL chain (~seconds): keep off the import path so the GUI can
        # appear before the OpenVINO runtime loads on the startup thread
        import openvino

        model_dir = Path(model_dir)
        meta_path = model_dir / "metadata.json"
        if meta_path.exists() and "cache_channel_shape" in meta_path.read_text(encoding="utf-8"):
            raise ValueError("cache-aware streaming exports are not supported (yet)")
        self.spec = spec
        self.chunk_frames = spec.chunk_frames
        self.right_frames = spec.right_frames
        core = openvino.Core()
        properties = {}
        if cache_dir:
            Path(cache_dir).mkdir(parents=True, exist_ok=True)
            properties["CACHE_DIR"] = str(cache_dir)

        mel, enc, dec, joint, vocab = spec.files
        self.device = device
        t0 = time.perf_counter()
        self._mel = core.compile_model(str(model_dir / f"{mel}.xml"), "CPU")
        self._dec = core.compile_model(str(model_dir / f"{dec}.xml"), "CPU")
        self._joint = core.compile_model(str(model_dir / f"{joint}.xml"), "CPU")
        self._enc = core.compile_model(str(model_dir / f"{enc}.xml"), device, properties)
        self.load_seconds = time.perf_counter() - t0
        self._dec_ports = _ports(self._dec)  # static: resolve once, not per step

        # the static mel input fixes the streaming window: whole encoder
        # frames only (769 mel frames = 96 encoder frames of 8; windows must
        # shift by whole frames so the encoder's stride-2 convs line up and
        # `absolute_frame = window_start + local` holds)
        self._mel_frames = int(self._enc.inputs[0].get_partial_shape()[-1].get_length())
        self.window_frames = (self._mel_frames - 1) // 8

        raw = json.loads((model_dir / vocab).read_text(encoding="utf-8"))
        self.vocab = {int(k): v for k, v in raw.items()}
        self.set_language(language)

    def set_language(self, language: str):
        if language and language not in ("en", "auto"):
            print(f"  ({self.spec.name} is English-only; language={language!r} is ignored)")

    def decode_step(self, token, h, c):
        if h is None:
            h = np.zeros(_STATE_SHAPE, dtype=np.float32)
            c = np.zeros(_STATE_SHAPE, dtype=np.float32)
        tok, h_in, c_in, length = self.spec.dec_inputs
        feed = {tok: np.array([[token]], dtype=np.int32), h_in: h, c_in: c}
        if length:
            feed[length] = np.array([1], dtype=np.int32)
        out = self._dec(feed)
        # h_out/c_out are fed back as next-step inputs, so copy them off the
        # reused output buffer; dec_out is consumed before the next infer
        return (np.asarray(out[self._dec_ports[self.spec.dec_out]]).reshape(-1),
                np.asarray(out[self._dec_ports["h_out"]]).copy(),
                np.asarray(out[self._dec_ports["c_out"]]).copy())

    def joint_step(self, enc_frame, dec_out):
        enc_in, dec_in = self.spec.joint_inputs
        out = self._joint({enc_in: enc_frame.reshape(self.spec.joint_layout),
                           dec_in: dec_out.reshape(self.spec.joint_layout)})
        return np.asarray(next(iter(out.values()))).reshape(-1)

    def encode_window(self, samples) -> tuple[np.ndarray, int]:
        """Mel + one static encoder pass over <= window_frames*FRAME_SAMPLES
        samples -> ([T', hidden] frames, valid frame count). Frame t covers
        samples [t*FRAME_SAMPLES, (t+1)*FRAME_SAMPLES). Not locked - the
        caller serializes inference with the push-to-talk path."""
        samples = np.ascontiguousarray(samples, dtype=np.float32)
        if len(samples) > self.window_frames * FRAME_SAMPLES:
            raise ValueError("encode_window: audio longer than the model's window")
        audio_in, len_in = self.spec.mel_inputs
        mel, mel_len_arr = _data_and_length(self._mel, self._mel({
            audio_in: samples.reshape(1, -1),
            len_in: np.array([len(samples)], dtype=np.int32)}))
        mel_len = min(int(mel_len_arr.reshape(-1)[0]), self._mel_frames)
        window = np.zeros((1, mel.shape[1], self._mel_frames), dtype=np.float32)
        window[0, :, :mel_len] = mel[0, :, :mel_len]
        mel_in, mel_len_in = self.spec.enc_inputs
        enc, enc_len_arr = _data_and_length(self._enc, self._enc({
            mel_in: window, mel_len_in: np.array([max(mel_len, 1)], dtype=np.int32)}))
        # encoder emits [1, hidden, T'] (hidden-first); make [T', hidden]
        # contiguous once so each frames[t] in the decode loop is a contiguous
        # view (else every joint infer copies it)
        frames = np.ascontiguousarray(enc[0].T)
        enc_len = int(enc_len_arr.reshape(-1)[0]) if enc_len_arr is not None \
            else frames.shape[0]
        return frames, enc_len

    def warmup(self) -> float:
        """Run a short silent inference so the first real dictation is fast."""
        t0 = time.perf_counter()
        self.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))
        return time.perf_counter() - t0

    def transcribe(self, samples) -> tuple[str, float]:
        """Returns (text, inference_seconds). samples: float32 mono @ 16 kHz."""
        t0 = time.perf_counter()
        pieces = []
        s = ParakeetChunkStreamer(self, on_committed=lambda a, b, text: pieces.append(text))
        s.feed_all(np.ascontiguousarray(samples, dtype=np.float32))
        return "".join(pieces).strip(), time.perf_counter() - t0


# ---------------------------------------------------------------------------

class ParakeetChunkStreamer:
    """Buffered streaming over a ParakeetTranscriber: every `chunk_frames` of
    new audio, once `right_frames` more have arrived, one encoder pass over
    the window ending there decodes just the chunk's frames with the carried
    decoder state (committed text), then the lookahead frames with a
    throwaway copy of the state (tentative text, revised next pass). The
    window grows from the start of the session until it is full, then slides
    by whole frames; nothing is ever zero-padded on the left (the mel front
    end normalizes over the window, so digital silence would skew it).

    Session time: encoder frame f covers samples [f*1280, (f+1)*1280).
    """

    def __init__(self, transcriber, infer_lock=None, chunk_frames=None, right_frames=None,
                 on_committed=None, on_tentative=None):
        self._t = transcriber
        self._lock = infer_lock if infer_lock is not None else nullcontext()
        self.window_samples = int(transcriber.window_frames) * FRAME_SAMPLES
        self.chunk_frames = int(chunk_frames if chunk_frames is not None else transcriber.chunk_frames)
        self.right_frames = int(right_frames if right_frames is not None else transcriber.right_frames)
        self._on_committed = on_committed  # (t0, t1, text)
        self._on_tentative = on_tentative  # (audio_s, text); None skips the fork
        self._buf = np.zeros(0, dtype=np.float32)  # audio from self._base on
        self._base = 0      # absolute sample index of _buf[0]
        self._cursor = 0    # next absolute encoder frame to decode
        self._B = 0         # end frame of the last committed region
        self._state = None  # carried (dec_out, h, c, tokens)

    @property
    def audio_s(self) -> float:
        return (self._base + len(self._buf)) / SAMPLE_RATE

    def feed(self, block):
        self._buf = np.concatenate([self._buf, np.asarray(block, dtype=np.float32).reshape(-1)])
        while self._step():
            pass

    def feed_all(self, samples):
        """A whole clip: everything but the last window streams as usual, the
        rest is one flush pass - a clip shorter than the window is a single
        encoder pass with full context, exactly like an offline decode."""
        head = max(0, len(samples) - self.window_samples)
        if head:
            self.feed(samples[:head])
        self._buf = np.concatenate([self._buf, np.asarray(samples[head:], dtype=np.float32)])
        self.flush()

    def flush(self):
        """End of stream: decode the tail with no lookahead (a partial last
        chunk would otherwise be lost)."""
        total = self._base + len(self._buf)
        end_frame = -(-total // FRAME_SAMPLES) + 1
        pad = end_frame * FRAME_SAMPLES - total
        if pad > 0:
            self._buf = np.concatenate([self._buf, np.zeros(pad, dtype=np.float32)])
        if end_frame > self._cursor:
            self._step(force_end=end_frame)
        if self._on_tentative is not None:
            self._on_tentative(end_frame * FRAME_SAMPLES / SAMPLE_RATE, "")

    def _step(self, force_end=None) -> bool:
        avail = (self._base + len(self._buf)) // FRAME_SAMPLES
        if force_end is None:
            C, R = self.chunk_frames, self.right_frames
            B = self._B + C
            # catch-up: when far behind (slow device, a stall's backlog),
            # commit several chunks' worth per encoder pass instead of one
            while avail >= B + C + R and B - self._cursor < CATCHUP_MAX_FRAMES:
                B += C
            if avail < B + R:
                return False
        else:
            B, R = force_end, 0
        end = (B + R) * FRAME_SAMPLES
        start = max(0, end - self.window_samples)
        w0 = start // FRAME_SAMPLES  # exact: start is a whole number of frames
        audio = self._buf[start - self._base:end - self._base]
        t = self._t

        with self._lock:
            frames, enc_len = t.encode_window(audio)
            emitted = []
            (dec_out, h, c, tokens), t_final = tdt_decode_span(
                frames, self._cursor - w0, min(B - w0, enc_len),
                t.decode_step, t.joint_step, self._state, emitted)
            # dec_out views the decoder's shared output buffer, which the
            # tentative decode below would overwrite; snapshot it (h/c are
            # already private copies and decode_step never mutates inputs)
            dec_out = np.array(dec_out, copy=True)
            self._state = (dec_out, h, c, [])
            tentative = []
            tent_end = min(B + R - w0, enc_len)
            if self._on_tentative is not None and t_final < tent_end:
                (_, _, _, tentative), _ = tdt_decode_span(
                    frames, t_final, tent_end, t.decode_step, t.joint_step, (dec_out, h, c, []))
        self._cursor = w0 + t_final
        self._B = B
        self._buf = self._buf[start - self._base:]  # keep exactly one window
        self._base = start

        frame_s = FRAME_SAMPLES / SAMPLE_RATE
        if tokens and self._on_committed is not None:
            self._on_committed((w0 + emitted[0][0]) * frame_s, (w0 + emitted[-1][0] + 1) * frame_s,
                               detokenize_raw(tokens, t.vocab))
        if self._on_tentative is not None:
            self._on_tentative(B * frame_s, detokenize_raw(tentative, t.vocab))
        return True
