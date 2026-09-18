"""Streaming-mode accuracy on real long-form speech: WER of the model's
shipped chunk/lookahead configuration (and any alternative C/R you pass)
against a human transcript.

The shipped chunk/lookahead was tuned with this. On clean test phrases any
lookahead >= 1 s reproduces the batch text, but continuous speech is what
separates configurations: the offline Parakeet TDT v2 this replaced skipped
whole sentences below 2.9 s of lookahead (2026-09-17: 0.96 s -> 19-39 % WER
on a 21 min TED talk; 2.9 s -> 3.1 %), while Parakeet-Unified, trained for
chunked attention, matches that at 0.56 s / 0.56 s (3.14 / 5.02 / 28.9 % on
the three recordings). Re-run this after touching the transcriber's
chunk_frames/right_frames, the decode loop, or an export.

    engine\\.venv\\Scripts\\python tools\\stream_bench.py                 # 2 talks, NPU
    engine\\.venv\\Scripts\\python tools\\stream_bench.py --rows 0 --configs C=7/R=7,C=13/R=13
    engine\\.venv\\Scripts\\python tools\\stream_bench.py --wav my.wav --ref my.txt

Talks come from the public distil-whisper/tedlium-long-form test split via
the Hugging Face datasets-server (no auth; ~45 MB per talk, cached under
the dev data dir in tools/.bench/). Reference transcripts are lowercase
without punctuation and with numbers spelled out; both sides are normalized
the same way before scoring (case, punctuation, digits -> words).
"""

import argparse
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))

from ezstt import paths  # noqa: E402
from ezstt.audio import load_wav_mono  # noqa: E402
from ezstt.config import load_config  # noqa: E402
from ezstt.parakeet import ParakeetChunkStreamer  # noqa: E402
from ezstt.transcriber import create_transcriber  # noqa: E402

CACHE = Path(__file__).resolve().parent / ".bench"
ROWS_URL = ("https://datasets-server.huggingface.co/rows?dataset=distil-whisper%2Ftedlium-long-form"
            "&config=default&split=test&offset={offset}&length=1")

_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def _num_words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    if n < 1000:
        return _ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + _num_words(n % 100))
    if 1100 <= n <= 1999 or 2010 <= n <= 2099:  # years: "nineteen ninety"
        return _num_words(n // 100) + " " + ("hundred" if n % 100 == 0 else _num_words(n % 100))
    if n < 1_000_000:
        return _num_words(n // 1000) + " thousand" + ("" if n % 1000 == 0 else " " + _num_words(n % 1000))
    return str(n)


def normalize(text: str) -> list[str]:
    t = text.lower().replace("<unk>", " ")
    t = re.sub(r"(\d+)%", r"\1 percent", t)
    t = re.sub(r"\$(\d[\d,]*)", r"\1 dollars", t).replace(",", "")
    t = re.sub(r"\d+", lambda m: _num_words(int(m.group(0))), t)
    t = re.sub(r"[^a-z' ]+", " ", t)
    for a, b in (("okay", "ok"), ("gonna", "going to"), ("wanna", "want to"), ("cannot", "can not")):
        t = t.replace(a, b)
    return t.split()


def wer(ref: list[str], hyp: list[str]) -> float:
    d = list(range(len(hyp) + 1))
    for i in range(1, len(ref) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(hyp) + 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (ref[i - 1] != hyp[j - 1]))
            prev = cur
    return d[len(hyp)] / max(1, len(ref))


def fetch_talk(row: int) -> tuple[Path, Path]:
    CACHE.mkdir(exist_ok=True)
    meta = CACHE / f"row{row}.json"
    if not meta.exists():
        with urllib.request.urlopen(ROWS_URL.format(offset=row), timeout=60) as r:
            meta.write_bytes(r.read())
    d = json.loads(meta.read_text(encoding="utf-8"))["rows"][0]["row"]
    name = d["speaker_id"]
    wav, ref = CACHE / f"{name}.wav", CACHE / f"{name}.txt"
    if not wav.exists():
        print(f"  downloading {name} ...", flush=True)
        urllib.request.urlretrieve(d["audio"][0]["src"], wav)
        ref.write_text(d["text"].strip(), encoding="utf-8")
    return wav, ref


def run_stream(tr, audio, chunk_frames, right_frames):
    """-> (text, encoder passes, seconds), fed in 80 ms blocks like the mic."""
    committed, passes = [], [0]

    def tentative(audio_s, text):
        passes[0] += 1  # one per pass (the flush adds a final one)

    s = ParakeetChunkStreamer(tr, chunk_frames=chunk_frames, right_frames=right_frames,
                              on_committed=lambda t0, t1, t: committed.append(t),
                              on_tentative=tentative)
    t0 = time.perf_counter()
    for i in range(0, len(audio), 1280):
        s.feed(audio[i:i + 1280])
    s.flush()
    return "".join(committed).strip(), max(passes[0] - 1, 1), time.perf_counter() - t0


def prefix_wer(ref, hyp, slack=80):
    """WER of hyp against the best-matching prefix of ref (a --minutes run
    covers only the start of the talk): one DP pass reads off every prefix."""
    if len(ref) <= len(hyp) + slack:
        return wer(ref, hyp)
    d = list(range(len(hyp) + 1))
    best = float("inf")
    for i in range(1, len(ref) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(hyp) + 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (ref[i - 1] != hyp[j - 1]))
            prev = cur
        if len(hyp) - slack <= i <= len(hyp) + slack:
            best = min(best, d[len(hyp)] / i)
    return best


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", default="NPU")
    ap.add_argument("--model", help="model dir (default: the config's model)")
    ap.add_argument("--rows", default="0,1", help="TED-LIUM long-form test rows to fetch (comma list)")
    ap.add_argument("--wav", help="use this file instead (with --ref)")
    ap.add_argument("--ref", help="reference transcript for --wav")
    ap.add_argument("--configs", default="shipped",
                    help="comma list: 'shipped' (the model's own chunk/lookahead) and/or "
                         "'C=<chunk>/R=<lookahead>' in 80 ms frames")
    ap.add_argument("--minutes", type=float, default=0, help="only the first N minutes of each talk")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    talks = ([(Path(a.wav), Path(a.ref))] if a.wav
             else [fetch_talk(int(r)) for r in a.rows.split(",") if r.strip()])
    cfg = load_config(paths.config_path())
    model_dir = a.model or cfg.model_dir
    tr = create_transcriber(model_dir, device=a.device, cache_dir=cfg.cache_dir)
    print(f"{Path(model_dir).name} on {a.device} (window {tr.window_frames} frames, "
          f"chunk {tr.chunk_frames}, lookahead {tr.right_frames})\n")
    configs = []
    for p in a.configs.split(","):
        p = p.strip()
        if p == "shipped":
            configs.append((p, tr.chunk_frames, tr.right_frames))
        elif p:
            kv = dict(part.split("=") for part in p.split("/"))
            configs.append((p, int(kv["C"]), int(kv["R"])))

    for wav, ref_path in talks:
        audio = load_wav_mono(wav, 16000)
        if a.minutes:
            audio = audio[:int(a.minutes * 60 * 16000)]
        dur = len(audio) / 16000
        ref = normalize(ref_path.read_text(encoding="utf-8"))
        print(f"{wav.stem}: {dur / 60:.1f} min, {len(ref)} reference words")
        for label, C, R in configs:
            text, passes, secs = run_stream(tr, audio, C, R)
            hyp = normalize(text)
            w = prefix_wer(ref, hyp) if a.minutes else wer(ref, hyp)
            print(f"  {label:20s} (C={C}, R={R})  WER {w * 100:5.2f}%  ({len(hyp)} words, "
                  f"{secs / passes * 1000:.0f} ms/pass, {secs / dur * 100:.0f}% duty)")
        print()


if __name__ == "__main__":
    main()
