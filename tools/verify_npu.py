"""Verify Whisper inference actually executes on the NPU (run inside .venv).

Benchmarks the same audio on NPU and on CPU and compares wall time with this
process's own CPU time. If the NPU does the work, process CPU time stays near
zero during inference; if the CPU does it, CPU time exceeds wall time because
inference is multi-threaded. Watch Task Manager > Performance > NPU too.

    python verify_npu.py [--wav test_phrase.wav] [--n 6] [--devices NPU CPU]
"""

import argparse
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "engine"))

import openvino

from ezstt.audio import load_wav_mono
from ezstt.config import load_config
from ezstt.transcriber import create_transcriber, model_type


def bench(device, samples, model_dir, language, cache_dir, n):
    print(f"\n--- {device} ---")
    t = create_transcriber(model_dir, device=device, language=language, cache_dir=cache_dir)
    print(f"load/compile: {t.load_seconds:.1f}s, warmup: {t.warmup():.2f}s")
    cpu0, wall0 = time.process_time(), time.perf_counter()
    text = ""
    for _ in range(n):
        text, _ = t.transcribe(samples)
    wall = time.perf_counter() - wall0
    cpu = time.process_time() - cpu0
    print(f"{n} runs: wall {wall:.2f}s ({wall / n:.2f}s per run), "
          f"process-CPU {cpu:.2f}s -> ratio {cpu / wall:.2f}x wall")
    print(f"text: {text}")
    return wall / n, cpu / wall


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--wav", default=str(REPO / "tests" / "test_phrase.wav"))
    parser.add_argument("--n", type=int, default=6)
    parser.add_argument("--devices", nargs="+", default=["NPU", "CPU"])
    parser.add_argument("--model-dir", default=None, help="override config model_dir")
    args = parser.parse_args()

    core = openvino.Core()
    print("OpenVINO devices:", core.available_devices)
    if "NPU" in core.available_devices:
        print("NPU:", core.get_property("NPU", "FULL_DEVICE_NAME"))

    cfg = load_config(REPO / "config.json")
    model_dir = args.model_dir or cfg.model_dir
    samples = load_wav_mono(args.wav, 16000)
    print(f"audio: {len(samples) / 16000:.1f}s from {args.wav}, model: {model_dir}")

    results = {}
    for device in args.devices:
        results[device] = bench(device, samples, model_dir, cfg.language, cfg.cache_dir, args.n)

    if "NPU" in results and "CPU" in results:
        npu_time, npu_ratio = results["NPU"]
        cpu_time, cpu_ratio = results["CPU"]
        print(f"\nverdict: NPU run used {npu_ratio:.2f}x CPU-per-wall vs {cpu_ratio:.2f}x for the CPU run")
        if model_type(model_dir) == "parakeet-unified":
            print("note: Parakeet's decode loop legitimately runs on the CPU; "
                  "compare the two ratios rather than expecting near-zero on NPU.")
        if npu_ratio < 0.5 and cpu_ratio > 0.9:
            print("=> inference load is NOT on the CPU when device=NPU: the NPU is doing the work.")
        else:
            print("=> inconclusive - inspect Task Manager NPU/CPU graphs during a longer run.")


if __name__ == "__main__":
    main()
