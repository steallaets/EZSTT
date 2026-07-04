"""Parakeet TDT 0.6b v2 (OpenVINO IR) proof-of-concept (run inside engine\\.venv).

Go/no-go gate before integrating Parakeet into the engine: loads the four IRs
from FluidInference/parakeet-tdt-0.6b-v2-ov, prints every input/output port
(shapes were only inferred from the XMLs so far), asserts the vocab/logit
layout, then runs mel (CPU) -> encoder (NPU) -> greedy TDT decode (CPU) and
prints the transcript with per-stage timings and the process-CPU-vs-wall ratio
during encoder inference (same NPU proof as verify_npu.py).

    engine\\.venv\\Scripts\\python tools\\parakeet_poc.py [--device NPU] [--n 6]

Constants are hardcoded because the repo's config.json is empty: 16 kHz mono
float32 in, 128 mel bins at hop 160 (10 ms), encoder pre-shaped to a static
[1, 128, 1501] window (15.0 s), FastConformer 8x subsampling, 1024
SentencePiece tokens + blank at id 1024, TDT duration head over (0,1,2,3,4).
"""

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "engine"))

# the decode core is the code that actually ships; import it so the PoC (the
# go/no-go gate) can never drift from the engine's greedy_tdt_decode/detokenize
from ezstt.audio import load_wav_mono  # noqa: E402
from ezstt.parakeet import (  # noqa: E402
    BLANK, DURATIONS, NUM_TOKENS, SAMPLE_RATE, WINDOW_FRAMES,
    _data_and_length as data_and_length, detokenize, greedy_tdt_decode,
)


def load_vocab(path):
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if all(k.lstrip("-").isdigit() for k in raw):
        vocab = {int(k): v for k, v in raw.items()}
    else:  # token -> id
        vocab = {int(v): k for k, v in raw.items()}
    return vocab


def describe(name, model):
    def pname(p):
        try:
            return p.get_any_name()
        except RuntimeError:
            return "<unnamed>"

    def fmt(ports):
        return ", ".join(f"{pname(p)}:{p.get_partial_shape()}:{p.get_element_type().get_type_name()}"
                         for p in ports)
    print(f"  {name}: in[{fmt(model.inputs)}] out[{fmt(model.outputs)}]")


def outputs_by_name(compiled, results):
    return {port.get_any_name(): results[port] for port in compiled.outputs}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", default=str(REPO / "models" / "parakeet-tdt-0.6b-v2"))
    parser.add_argument("--wav", default=str(REPO / "tests" / "test_phrase.wav"))
    parser.add_argument("--device", default="NPU", help="encoder device (mel/decoder/joint stay on CPU)")
    parser.add_argument("--cache-dir", default=str(REPO / ".ov_cache"))
    parser.add_argument("--n", type=int, default=6, help="encoder+decode benchmark repetitions")
    args = parser.parse_args()
    model_dir = Path(args.model_dir)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    import openvino
    core = openvino.Core()
    print("OpenVINO devices:", core.available_devices)

    # -- load + introspect all four IRs ---------------------------------------
    t0 = time.perf_counter()
    models = {name: core.read_model(model_dir / f"parakeet_{name}.xml")
              for name in ("melspectogram", "encoder", "decoder", "joint")}
    print(f"read 4 IRs in {time.perf_counter() - t0:.1f}s")
    for name, m in models.items():
        describe(name, m)

    joint_logits = models["joint"].outputs[0].get_partial_shape()[-1].get_length()
    assert joint_logits == NUM_TOKENS + len(DURATIONS), \
        f"joint emits {joint_logits} logits, expected {NUM_TOKENS}+{len(DURATIONS)}"

    vocab = load_vocab(model_dir / "parakeet_vocab.json")
    print(f"vocab: {len(vocab)} entries, min id {min(vocab)}, max id {max(vocab)}; "
          f"sample: {[vocab.get(i) for i in (0, 1, 2, 100)]}")
    # decoder embed table is 1025x640 -> real tokens are 0..1023, blank/SOS 1024;
    # FluidInference's vocab.json has junk rows at ids >= 1024 which never get
    # emitted (blank is stripped, durations aren't tokens) so they are ignored
    assert all(i in vocab for i in range(NUM_TOKENS - 1)), "vocab missing ids in 0..1023"

    # -- compile: small models on CPU, encoder on the target device -----------
    compiled = {}
    for name in ("melspectogram", "decoder", "joint"):
        t0 = time.perf_counter()
        compiled[name] = core.compile_model(models[name], "CPU")
        print(f"compile {name} (CPU): {time.perf_counter() - t0:.2f}s")
    enc_props = {}
    if args.cache_dir:
        Path(args.cache_dir).mkdir(parents=True, exist_ok=True)
        enc_props["CACHE_DIR"] = args.cache_dir
    t0 = time.perf_counter()
    compiled["encoder"] = core.compile_model(models["encoder"], args.device, enc_props)
    print(f"compile encoder ({args.device}): {time.perf_counter() - t0:.1f}s "
          f"(cached blob makes later loads fast)")

    dec_in = {p.get_any_name() for p in compiled["decoder"].inputs}
    state_shape = [2, 1, 640]

    def decode_step(token, h, c):
        if h is None:
            h = np.zeros(state_shape, dtype=np.float32)
            c = np.zeros(state_shape, dtype=np.float32)
        feed = {"targets": np.array([[token]], dtype=np.int32),
                "h_in": h, "c_in": c}
        for name in dec_in - set(feed):
            feed[name] = np.array([1], dtype=np.int32)  # e.g. target_length
        out = outputs_by_name(compiled["decoder"], compiled["decoder"](feed))
        return (np.asarray(out["decoder_output"]).reshape(-1).copy(),
                np.asarray(out["h_out"]).copy(), np.asarray(out["c_out"]).copy())

    def joint_step(enc_frame, dec_out):
        out = compiled["joint"]({
            "encoder_outputs": enc_frame.reshape(1, 1, -1),
            "decoder_outputs": dec_out.reshape(1, 1, -1)})
        return np.asarray(next(iter(out.values()))).reshape(-1)

    # -- mel frontend (dynamic, CPU) -------------------------------------------
    samples = load_wav_mono(args.wav, SAMPLE_RATE)
    print(f"\naudio: {len(samples) / SAMPLE_RATE:.1f}s from {args.wav}")
    t0 = time.perf_counter()
    mel, mel_len_arr = data_and_length(compiled["melspectogram"], compiled["melspectogram"]({
        "input_signals": samples.reshape(1, -1).astype(np.float32),
        "input_length": np.array([len(samples)], dtype=np.int32)}))
    mel_len = int(mel_len_arr.reshape(-1)[0])
    mel_s = time.perf_counter() - t0
    print(f"mel: {mel.shape} valid {mel_len} frames in {mel_s * 1000:.0f}ms")

    # -- encoder + decode, chunked over static 15s windows ---------------------
    def transcribe():
        state = None
        enc_s = dec_s = 0.0
        for start in range(0, mel_len, WINDOW_FRAMES):
            chunk_len = min(WINDOW_FRAMES, mel_len - start)
            window = np.zeros((1, mel.shape[1], WINDOW_FRAMES), dtype=np.float32)
            window[0, :, :chunk_len] = mel[0, :, start:start + chunk_len]
            t0 = time.perf_counter()
            enc, enc_len_arr = data_and_length(compiled["encoder"], compiled["encoder"]({
                "melspectogram": window,
                "melspectogram_length": np.array([chunk_len], dtype=np.int32)}))
            enc_s += time.perf_counter() - t0
            # encoder emits [1, 1024, T'] (hidden-first, verified from the IR)
            frames = enc[0].T if enc.shape[1] == 1024 else enc[0]
            enc_len = int(enc_len_arr.reshape(-1)[0]) if enc_len_arr is not None \
                else frames.shape[0]
            t0 = time.perf_counter()
            state = greedy_tdt_decode(frames, enc_len, decode_step, joint_step, state)
            dec_s += time.perf_counter() - t0
        return detokenize(state[3], vocab), enc_s, dec_s

    text, enc_s, dec_s = transcribe()
    print(f"first run: encoder {enc_s * 1000:.0f}ms, decode {dec_s * 1000:.0f}ms")
    print(f"transcript: {text!r}")

    # -- NPU proof + steady-state timing ---------------------------------------
    cpu0, wall0 = time.process_time(), time.perf_counter()
    for _ in range(args.n):
        text, enc_s, dec_s = transcribe()
    wall = time.perf_counter() - wall0
    cpu = time.process_time() - cpu0
    print(f"\n{args.n} runs: wall {wall:.2f}s ({wall / args.n * 1000:.0f}ms per run), "
          f"process-CPU {cpu:.2f}s -> ratio {cpu / wall:.2f}x wall")
    print("(decode loop runs on CPU, so expect a nonzero ratio; the encoder "
          "dominates FLOPs - compare against --device CPU)")
    print(f"transcript (stable): {text!r}")


if __name__ == "__main__":
    main()
