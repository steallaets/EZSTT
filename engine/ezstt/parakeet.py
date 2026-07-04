"""Parakeet TDT transcriber on plain OpenVINO (no genai pipeline exists for it).

Model: FluidInference/parakeet-tdt-0.6b-v2-ov - four IRs plus a vocab json:

  parakeet_melspectogram  [1,S] f32 + sample count -> [1,128,T] log-mel,
                          hop 160 (10 ms per frame at 16 kHz); dynamic, CPU
  parakeet_encoder        FastConformer, static [1,128,1501] input (15.01 s
                          window), 8x subsampling -> [1,1024,188]; runs on the
                          configured device with CACHE_DIR blob caching
  parakeet_decoder        LSTM prediction net: token [1,1] + (h,c) [2,1,640]
                          -> [1,1,640]; tiny, latency-bound, CPU
  parakeet_joint          encoder frame + decoder out -> 1030 logits =
                          1025 token logits (1024 SP pieces + blank at 1024)
                          followed by 5 TDT duration logits (skips 0..4);
                          log-softmax applied in-graph; CPU

The repo's config.json is empty, so those constants are hardcoded here. The
vocab json carries junk rows at ids >= 1024 (the decoder embedding table is
1025x640, so real tokens are 0..1023); they can never be emitted.

Utterances longer than the 15 s encoder window are decoded in sequential
chunks with LSTM state and token history carried across. No chunk overlap:
push-to-talk utterances are short, and a boundary can at worst split a word.

Unlike Whisper, TDT does not hallucinate on silence - silent input simply
decodes to zero tokens, so the app-level VAD gates are a nicety, not a guard.
"""

import json
import time
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
WINDOW_FRAMES = 1501       # static encoder input length in mel frames
BLANK = 1024               # also the SOS convention for the prediction net
NUM_TOKENS = 1025          # 1024 SentencePiece tokens + blank
DURATIONS = (0, 1, 2, 3, 4)
MAX_SYMS_PER_FRAME = 10
_STATE_SHAPE = (2, 1, 640)


def greedy_tdt_decode(enc_frames, enc_len, decode_step, joint_step, state=None):
    """Greedy TDT decode over one encoder window (NeMo GreedyTDTInfer semantics).

    enc_frames: [T, hidden] float32; enc_len: valid frame count.
    decode_step(token, h, c) -> (dec_out, h, c)   prediction net, one step
    joint_step(enc_frame, dec_out) -> logits[NUM_TOKENS + len(DURATIONS)]
    state: (dec_out, h, c, tokens) carried across windows; None starts fresh
    (SOS convention: blank token + zero LSTM state primes the first dec_out).
    """
    if state is None:
        dec_out, h, c = decode_step(BLANK, None, None)
        tokens = []
    else:
        dec_out, h, c, tokens = state

    t = 0
    syms = 0  # symbols emitted on the current frame
    while t < enc_len:
        logits = joint_step(enc_frames[t], dec_out)
        k = int(np.argmax(logits[:NUM_TOKENS]))
        dur = DURATIONS[int(np.argmax(logits[NUM_TOKENS:]))]
        if k != BLANK:
            tokens.append(k)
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
    return dec_out, h, c, tokens


def detokenize(tokens, vocab) -> str:
    return "".join(vocab.get(t, "") for t in tokens).replace("▁", " ").strip()


def _data_and_length(compiled, results):
    """Split outputs into (>=3-D data, 1-D length) by rank - the mel and
    encoder exports leave some output tensors unnamed."""
    arrs = [np.asarray(results[p]) for p in compiled.outputs]
    data = next(a for a in arrs if a.ndim >= 3)
    length = next((a for a in arrs if a.ndim == 1), None)
    return data, length


class ParakeetTranscriber:
    def __init__(self, model_dir, device="NPU", language="en", cache_dir=None):
        # heavy DLL chain (~seconds): keep off the import path so the GUI can
        # appear before the OpenVINO runtime loads on the startup thread
        import openvino

        model_dir = Path(model_dir)
        core = openvino.Core()
        properties = {}
        if cache_dir:
            Path(cache_dir).mkdir(parents=True, exist_ok=True)
            properties["CACHE_DIR"] = str(cache_dir)

        self.device = device
        t0 = time.perf_counter()
        self._mel = core.compile_model(str(model_dir / "parakeet_melspectogram.xml"), "CPU")
        self._dec = core.compile_model(str(model_dir / "parakeet_decoder.xml"), "CPU")
        self._joint = core.compile_model(str(model_dir / "parakeet_joint.xml"), "CPU")
        self._enc = core.compile_model(str(model_dir / "parakeet_encoder.xml"),
                                       device, properties)
        self.load_seconds = time.perf_counter() - t0

        # output ports are static; resolve them once instead of per decode step
        self._dec_ports = {p.get_any_name(): p for p in self._dec.outputs}

        raw = json.loads((model_dir / "parakeet_vocab.json").read_text(encoding="utf-8"))
        self._vocab = {int(k): v for k, v in raw.items()}
        self.set_language(language)

    def set_language(self, language: str):
        if language and language not in ("en", "auto"):
            print(f"  (Parakeet is English-only; language={language!r} is ignored)")

    def _decode_step(self, token, h, c):
        if h is None:
            h = np.zeros(_STATE_SHAPE, dtype=np.float32)
            c = np.zeros(_STATE_SHAPE, dtype=np.float32)
        out = self._dec({"targets": np.array([[token]], dtype=np.int32),
                         "h_in": h, "c_in": c})
        # h_out/c_out are fed back as next-step inputs, so copy them off the
        # reused output buffer; dec_out is consumed before the next infer
        return (np.asarray(out[self._dec_ports["decoder_output"]]).reshape(-1),
                np.asarray(out[self._dec_ports["h_out"]]).copy(),
                np.asarray(out[self._dec_ports["c_out"]]).copy())

    def _joint_step(self, enc_frame, dec_out):
        out = self._joint({"encoder_outputs": enc_frame.reshape(1, 1, -1),
                           "decoder_outputs": dec_out.reshape(1, 1, -1)})
        return np.asarray(next(iter(out.values()))).reshape(-1)

    def warmup(self) -> float:
        """Run a short silent inference so the first real dictation is fast."""
        t0 = time.perf_counter()
        self.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))
        return time.perf_counter() - t0

    def transcribe(self, samples) -> tuple[str, float]:
        """Returns (text, inference_seconds). samples: float32 mono @ 16 kHz."""
        samples = np.ascontiguousarray(samples, dtype=np.float32)
        t0 = time.perf_counter()
        mel, mel_len_arr = _data_and_length(self._mel, self._mel({
            "input_signals": samples.reshape(1, -1),
            "input_length": np.array([len(samples)], dtype=np.int32)}))
        mel_len = int(mel_len_arr.reshape(-1)[0])

        state = None
        for start in range(0, max(mel_len, 1), WINDOW_FRAMES):
            chunk_len = min(WINDOW_FRAMES, mel_len - start)
            window = np.zeros((1, mel.shape[1], WINDOW_FRAMES), dtype=np.float32)
            if chunk_len > 0:
                window[0, :, :chunk_len] = mel[0, :, start:start + chunk_len]
            enc, enc_len_arr = _data_and_length(self._enc, self._enc({
                "melspectogram": window,
                "melspectogram_length": np.array([max(chunk_len, 1)], dtype=np.int32)}))
            # encoder emits [1, hidden, T'] (hidden-first, verified from the IR);
            # make [T', hidden] contiguous once so each frames[t] in the decode
            # loop is a contiguous view (else every joint infer copies it)
            frames = np.ascontiguousarray(enc[0].T)
            enc_len = int(enc_len_arr.reshape(-1)[0]) if enc_len_arr is not None \
                else frames.shape[0]
            state = greedy_tdt_decode(frames, enc_len, self._decode_step,
                                      self._joint_step, state)
        text = detokenize(state[3], self._vocab) if state else ""
        return text, time.perf_counter() - t0
