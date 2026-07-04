"""Unit test for the Parakeet greedy TDT decode loop (no hardware, no models).

Drives ezstt.parakeet.greedy_tdt_decode with scripted fake decoder/joint
closures covering: all-blank output, duration skips, multiple symbols on one
frame (duration 0), the blank+duration-0 forced advance, the per-frame symbol
cap, LSTM-state carry across 15 s windows, and SentencePiece detokenization.

    engine\\.venv\\Scripts\\python tests\\test_parakeet_decode.py
"""

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))

from ezstt.parakeet import (BLANK, DURATIONS, MAX_SYMS_PER_FRAME, NUM_TOKENS,
                            detokenize, greedy_tdt_decode)

checks = 0


def ok(label):
    global checks
    checks += 1
    print(f"  ok {checks:2d}  {label}")


def make_fakes(script):
    """script: {frame_t: [(token, dur), ...]} - what the fake joint returns for
    the i-th call on frame t (the last pair repeats if called again)."""
    calls = {"joint": 0, "per_frame": {}}

    def decode_step(token, h, c):
        # dec_out carries the token so state threading is observable
        return np.full(4, float(token), dtype=np.float32), token, token

    def joint_step(enc_frame, dec_out):
        calls["joint"] += 1
        t = int(enc_frame[0])
        i = calls["per_frame"].get(t, 0)
        calls["per_frame"][t] = i + 1
        seq = script.get(t, [(BLANK, 1)])
        token, dur = seq[min(i, len(seq) - 1)]
        logits = np.full(NUM_TOKENS + len(DURATIONS), -1e9, dtype=np.float32)
        logits[token] = 0.0
        logits[NUM_TOKENS + dur] = 0.0
        return logits

    return decode_step, joint_step, calls


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    frames = np.arange(20, dtype=np.float32).reshape(20, 1).repeat(4, 1)

    d, j, calls = make_fakes({})
    *_, tokens = greedy_tdt_decode(frames, 10, d, j)
    assert tokens == [] and calls["joint"] == 10, (tokens, calls)
    ok("all-blank: no tokens, every frame visited once")

    d, j, calls = make_fakes({0: [(5, 3)], 3: [(7, 2)]})
    *_, tokens = greedy_tdt_decode(frames, 6, d, j)
    assert tokens == [5, 7], tokens
    assert set(calls["per_frame"]) == {0, 3, 5}, calls["per_frame"]
    ok("duration skips jump straight to frame t+dur")

    d, j, calls = make_fakes({2: [(1, 0), (2, 0), (BLANK, 0)]})
    *_, tokens = greedy_tdt_decode(frames, 4, d, j)
    assert tokens == [1, 2] and calls["per_frame"][2] == 3, (tokens, calls)
    ok("duration 0 emits multiple symbols on one frame, blank moves on")

    d, j, calls = make_fakes({0: [(BLANK, 0)], 1: [(BLANK, 0)]})
    *_, tokens = greedy_tdt_decode(frames, 2, d, j)
    assert tokens == [] and calls["joint"] == 2, (tokens, calls)
    ok("blank + duration 0 forces frame advance (no spin)")

    d, j, calls = make_fakes({0: [(3, 0)] * 99})
    *_, tokens = greedy_tdt_decode(frames, 1, d, j)
    assert tokens == [3] * MAX_SYMS_PER_FRAME, len(tokens)
    ok("per-frame symbol cap bounds a runaway frame")

    d, j, _ = make_fakes({0: [(5, 1)]})
    state = greedy_tdt_decode(frames, 1, d, j)
    assert state[1] == 5, "decoder state should reflect the last token"
    d2, j2, _ = make_fakes({0: [(6, 1)]})
    *_, tokens = greedy_tdt_decode(frames, 1, d2, j2, state)
    assert tokens == [5, 6], tokens
    ok("token history and LSTM state carry across windows")

    vocab = {5: "▁Hello", 6: "▁world", 7: "!"}
    assert detokenize([5, 6, 7], vocab) == "Hello world!"
    assert detokenize([], vocab) == ""
    ok("SentencePiece detokenization")

    print(f"\nPASS: {checks} decode-loop checks green")


if __name__ == "__main__":
    main()
