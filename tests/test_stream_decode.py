"""Streaming-mode streamer checks: decode-span contract, window/cursor math
with fakes, then the test phrase through the real unified model (NPU;
EZSTT_TEST_DEVICE=CPU without one).

    engine\\.venv\\Scripts\\python tests\\test_stream_decode.py
"""

import os
import sys
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))

from harness import DEVICE, TEST_WAV, UNIFIED_MODEL, fail, ok, passed  # noqa: E402
from test_parakeet_decode import make_fakes  # noqa: E402
from ezstt.parakeet import (BLANK, FRAME_SAMPLES, MEL_HOP, NUM_TOKENS,  # noqa: E402
                            ParakeetChunkStreamer, tdt_decode_span)

PHRASE = "The quick brown fox jumps over the lazy dog."
WIN_FRAMES = 187  # the fakes' window, in encoder frames (longer than the model's 96)
WIN_SAMPLES = WIN_FRAMES * FRAME_SAMPLES


# -- fakes ---------------------------------------------------------------------

class FakeParakeet:
    """encode_window that labels each encoder frame with its ABSOLUTE index,
    recovered from the audio (samples carry their absolute sample index)."""

    window_frames, chunk_frames, right_frames = WIN_FRAMES, 12, 12

    def __init__(self, script):
        self.decode_step, self.joint_step, self.calls = make_fakes(script, by_state=True)
        self.vocab = {k: f"▁{k}" for k in range(NUM_TOKENS)}
        self.windows = []  # (start_sample, end_sample) per encoder pass

    def encode_window(self, audio):
        n = len(audio)
        assert n <= WIN_SAMPLES, n
        start = int(round(float(audio[0]))) if n else 0
        self.windows.append((start, start + n))
        mel = 1 + n // MEL_HOP
        enc_len = -(-mel // 8)
        w0 = start // FRAME_SAMPLES
        frames = np.zeros((enc_len, 4), dtype=np.float32)
        frames[:, 0] = np.arange(w0, w0 + enc_len)
        return frames, enc_len


def labelled_audio(n_samples):
    return np.arange(n_samples, dtype=np.float32)


# -- 1. decode span contract ---------------------------------------------------

def test_span():
    frames = np.zeros((40, 4), dtype=np.float32)
    frames[:, 0] = np.arange(40)

    d, j, calls = make_fakes({3: [(7, 1)], 9: [(8, 4)]}, by_state=True)  # skip 9 -> 13 crosses t_end=10
    emitted = []
    state, t_final = tdt_decode_span(frames, 2, 10, d, j, None, emitted)
    assert state[3] == [7, 8] and emitted == [(3, 7), (9, 8)], (state[3], emitted)
    assert t_final == 13, t_final
    assert min(calls["per_frame"]) == 2, "t_start honoured"
    ok("span: t_start/t_end, emitted (frame, token), overshoot returned")

    d2, j2, calls2 = make_fakes({11: [(9, 1)], 15: [(5, 1)]}, by_state=True)
    state2, t2 = tdt_decode_span(frames, t_final, 20, d2, j2, state, None)
    assert state2[3] == [7, 8, 5], state2[3]
    assert 11 not in calls2["per_frame"], "skipped frame must not be revisited"
    assert t2 == 20
    ok("span: resuming at the overshoot skips the frames a duration covered")


# -- 2. window math with fakes -------------------------------------------------

def test_windows():
    C, R = 12, 12  # a short lookahead keeps the fake sequence compact
    # tokens at absolute frames incl. one whose duration skips over a chunk
    # boundary (B = 24: token at 23 with dur 3 -> cursor 26) and two in one frame
    script = {5: [(101, 1)], 23: [(102, 3)], 40: [(103, 0), (104, 0), (BLANK, 1)],
              200: [(105, 1)], 250: [(106, 2)]}
    fake = FakeParakeet(script)
    committed, tentatives = [], []
    s = ParakeetChunkStreamer(fake, threading.Lock(), C, R,
                              lambda t0, t1, text: committed.append((t0, t1, text)),
                              lambda a, text: tentatives.append((a, text)))
    total = 260 * FRAME_SAMPLES
    audio = labelled_audio(total)
    for i in range(0, total, 1280):  # 80 ms blocks like the mic tap
        s.feed(audio[i:i + 1280])
    s.flush()  # frame 250 sits past the last full chunk (B=240, needs 264)
    # first pass: growing window from 0, ends at (C+R) frames
    assert fake.windows[0] == (0, (C + R) * FRAME_SAMPLES), fake.windows[0]
    ok("growing window: first pass covers [0, (C+R) frames), no left padding")
    sliding = [w for w in fake.windows if w[1] - w[0] == WIN_SAMPLES]
    assert sliding and all(w[0] % FRAME_SAMPLES == 0 for w in sliding)
    assert all(w[1] % FRAME_SAMPLES == 0 for w in fake.windows)
    ok(f"sliding window: {len(sliding)} passes of exactly {WIN_FRAMES} frames, frame-aligned")
    tokens = [text for _, _, text in committed]
    joined = "".join(tokens)
    assert joined == " 101 102 103 104 105 106", joined
    ok("committed text == scripted tokens, none duplicated across chunk edges")
    t0s = [t0 for t0, _, _ in committed]
    assert np.allclose(t0s, [f * 0.08 for f in (5, 23, 40, 200, 250)]), t0s
    ok("timestamps are absolute (w0 + local frame) * 80 ms")
    # every frame < last committed B decoded exactly once for the commit;
    # lookahead frames get re-decoded by the tentative fork
    # (a multi-symbol frame costs one joint call per symbol per visit)
    revisits = {t: n for t, n in fake.calls["per_frame"].items()
                if n > 2 * len(script.get(t, [0]))}
    assert not revisits, revisits
    ok("no frame visited more than twice (commit + one tentative look)")
    # flush: audio not ending on a frame boundary still gets decoded
    fake2 = FakeParakeet({7: [(111, 1)], 30: [(112, 1)]})
    got = []
    s2 = ParakeetChunkStreamer(fake2, on_committed=lambda t0, t1, text: got.append(text))
    s2.feed(labelled_audio(31 * FRAME_SAMPLES + 700))  # 31.5 frames: B=12 committed only
    assert "".join(got) == " 111", got
    s2.flush()
    assert "".join(got) == " 111 112", got
    assert fake2.windows[-1][1] % FRAME_SAMPLES == 0
    ok("flush decodes the tail past the last chunk with no lookahead")
    # catch-up: a burst far ahead is absorbed in bounded passes
    fake3 = FakeParakeet({})
    s3 = ParakeetChunkStreamer(fake3, chunk_frames=6, right_frames=R)
    s3.feed(labelled_audio(400 * FRAME_SAMPLES))
    assert len(fake3.windows) <= 400 // 6, len(fake3.windows)
    assert len(fake3.windows) < 400 // 6 * 0.5, "catch-up should batch chunks"
    ok(f"catch-up: 400 frames of backlog took {len(fake3.windows)} passes, not {400 // 6}")
    # feed_all: a clip under the window is a single pass (push-to-talk)
    fake4 = FakeParakeet({3: [(121, 1)], 20: [(122, 1)]})
    got = []
    ParakeetChunkStreamer(fake4, on_committed=lambda a, b, text: got.append(text)).feed_all(
        labelled_audio(30 * FRAME_SAMPLES))
    assert "".join(got) == " 121 122" and len(fake4.windows) == 1, (got, fake4.windows)
    ok("feed_all: a clip shorter than the window is one encoder pass")


# -- 3. real models ------------------------------------------------------------

def test_model(model_dir):
    """The test phrase, alone and 3x (past the window, so several passes),
    through the model's real transcribe() path."""
    from ezstt import paths
    from ezstt.audio import load_wav_mono
    from ezstt.transcriber import create_transcriber
    t0 = time.perf_counter()
    tr = create_transcriber(model_dir, device=DEVICE, cache_dir=str(paths.default_cache_dir()))
    name = tr.spec.name
    print(f"  {name} loaded on {DEVICE} in {time.perf_counter() - t0:.1f}s "
          f"(window {tr.window_frames}, chunk {tr.chunk_frames}, lookahead {tr.right_frames})")
    phrase = load_wav_mono(TEST_WAV, 16000)
    text, secs = tr.transcribe(phrase)
    if text.rstrip(".") != PHRASE.rstrip("."):
        fail(f"{name} transcribe: {text!r}")
    ok(f"{name}: test phrase in {secs:.2f}s on {DEVICE}")
    audio = np.concatenate([phrase, np.zeros(8000, np.float32)] * 3)
    text, secs = tr.transcribe(audio)
    words = text.lower().replace(".", "").split()
    if words.count("fox") != 3 or words.count("dog") != 3:
        fail(f"{name} 3x phrase: {text!r}")
    ok(f"{name}: 3x phrase ({len(audio) / 16000:.1f}s) in {secs:.2f}s")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    test_span()
    test_windows()
    if os.environ.get("EZSTT_SKIP_MODEL"):
        print("  (skipping the real-model checks)")
    else:
        if UNIFIED_MODEL.is_dir():
            test_model(UNIFIED_MODEL)
        else:
            print("  (no models/parakeet-unified-en-0.6b: unified check skipped)")
    passed("stream checks")


if __name__ == "__main__":
    main()
