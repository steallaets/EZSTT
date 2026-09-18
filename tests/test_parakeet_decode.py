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

from harness import ok, passed  # noqa: E402
from ezstt.parakeet import (BLANK, DURATIONS, MAX_SYMS_PER_FRAME, NUM_TOKENS,  # noqa: E402
                            detokenize, greedy_tdt_decode, tdt_decode_span)


def make_fakes(script, by_state=False, rnnt=False):
    """Scripted prediction net + joint. script: {frame_t: [(token, dur), ...]}.
    The joint reads the frame index out of enc_frame[0] and picks the i-th
    entry for frame t, where i is the call count on that frame - or, with
    by_state, the entry after the last-emitted token (dec_out carries it),
    which makes it a pure function of (frame, state) like the real joint, so
    re-decoding a frame with the same state (the tentative lookahead) gives
    the same answer. rnnt: return token logits only (duration is implied)."""
    calls = {"joint": 0, "per_frame": {}}

    def decode_step(token, h, c):
        # dec_out carries the token so state threading is observable
        return np.full(4, float(token), dtype=np.float32), token, token

    def joint_step(enc_frame, dec_out):
        calls["joint"] += 1
        t = int(round(float(enc_frame[0])))
        i = calls["per_frame"].get(t, 0)
        calls["per_frame"][t] = i + 1
        seq = script.get(t, [(BLANK, 1)])
        if by_state:
            last = int(dec_out[0])
            i = next((j + 1 for j, (tok, _) in enumerate(seq) if tok == last), 0)
        token, dur = seq[min(i, len(seq) - 1)]
        logits = np.full(NUM_TOKENS + (0 if rnnt else len(DURATIONS)), -1e9, dtype=np.float32)
        logits[token] = 0.0
        if not rnnt:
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

    # an RNNT joint (token logits only): stay on the frame after a token,
    # move one frame after a blank - the same loop, duration implied
    d, j, calls = make_fakes({0: [(5, 9), (6, 9), (BLANK, 9)], 2: [(7, 9), (BLANK, 9)]}, rnnt=True)
    (_, _, _, tokens), t_final = tdt_decode_span(frames, 0, 4, d, j)
    # frame 0: 5, 6, blank (3 calls); frames 1 and 3: blank; frame 2: 7, blank
    assert tokens == [5, 6, 7] and t_final == 4 and calls["joint"] == 7, (tokens, t_final, calls)
    ok("RNNT logits (no duration head) decode as duration 0")

    passed("decode-loop checks")


if __name__ == "__main__":
    main()
