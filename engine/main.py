"""Rechnik engine - push-to-talk dictation running Whisper on the Intel NPU.

Hold (or toggle) the hotkey, speak, release - the transcription is injected
at the cursor of whatever window has focus. Dictation is fully local.

Two modes: `--serve` speaks the JSON-lines protocol on stdio (how the Tauri
shell runs it); without it, a console status view for development.
"""

import argparse
import sys

from ezstt import paths


def _setup_stdio():
    # Tauri serializes JSON Lines as UTF-8 even on legacy Windows code pages.
    for pipe in (sys.stdin, sys.stdout, sys.stderr):
        if pipe is not None and hasattr(pipe, "reconfigure"):
            pipe.reconfigure(encoding="utf-8", errors="strict" if pipe is sys.stdin else "replace",
                             line_buffering=True)


def main():
    parser = argparse.ArgumentParser(description="Rechnik - push-to-talk dictation on the Intel NPU")
    parser.add_argument("--config", default=str(paths.config_path()))
    parser.add_argument("--serve", action="store_true",
                        help="JSON-lines protocol on stdio (GUI sidecar mode)")
    parser.add_argument("--device", help="override config device (NPU/CPU/GPU)")
    parser.add_argument("--model-dir", help="override config model_dir")
    parser.add_argument("--list-devices", action="store_true", help="list audio input devices and exit")
    parser.add_argument("--wav", metavar="FILE", help="test mode: use a WAV file as the microphone")
    parser.add_argument("--injection", choices=["paste", "type"], help="override config injection_method")
    parser.add_argument("--hotkey", help="override config hotkey (e.g. \"right ctrl\")")
    parser.add_argument("--transcribe", metavar="FILE", help="one-shot: transcribe a WAV file, print, exit")
    parser.add_argument("--bench", type=int, default=1, metavar="N", help="with --transcribe: repeat N times")
    args = parser.parse_args()

    from ezstt import network
    network.install()
    try:
        from openvino_telemetry.utils.sender import TelemetrySender
    except ImportError:
        pass
    else:
        TelemetrySender.send = lambda *args, **kwargs: None  # process-local only
    _setup_stdio()

    proto_out = None
    if args.serve:
        # stdout becomes the protocol channel; every legacy print() in the
        # codebase must land on stderr (logs) instead
        proto_out = sys.stdout
        sys.stdout = sys.stderr

    from ezstt import audio  # deliberately before ezstt.app: that pulls no OpenVINO

    if args.list_devices:
        print("Audio input devices:")
        print(audio.format_input_devices())
        return

    from ezstt.app import App, build_transcriber, console_printer, enable_ansi
    from ezstt.config import load_config

    enable_ansi()

    # normalize every CLI override into cfg so later paths (incl. Settings-
    # triggered model reloads) all read one source of truth
    cfg = load_config(args.config)
    if args.injection:
        cfg.injection_method = args.injection
    if args.hotkey:
        cfg.hotkey = args.hotkey
    if args.device:
        cfg.device = args.device
    if args.model_dir:
        cfg.model = args.model_dir

    if args.transcribe:
        transcriber = build_transcriber(cfg)
        samples = audio.load_wav_mono(args.transcribe, cfg.sample_rate)
        print(f"audio: {len(samples) / cfg.sample_rate:.1f}s from {args.transcribe}")
        times = []
        for i in range(max(args.bench, 1)):
            text, seconds = transcriber.transcribe(samples)
            times.append(seconds)
            print(f"[{i + 1}] {seconds:.2f}s: {text}")
        if len(times) > 1:
            print(f"mean {sum(times) / len(times):.2f}s  min {min(times):.2f}s over {len(times)} runs")
        return

    if args.wav:
        make_source = lambda: audio.WavSource(args.wav, cfg.sample_rate)
        mic_desc = f"wav file: {args.wav}"
    else:
        make_source = lambda: audio.MicSource.from_config(cfg)
        mic_desc = cfg.input_device or "system default"

    print("Rechnik - local dictation on the Intel NPU")
    print(f"  mic:       {mic_desc}")
    print(f"  hotkey:    {cfg.hotkey} ({cfg.mode} mode)")
    print(f"  language:  {cfg.language}   injection: {cfg.injection_method}")

    if args.serve:
        from ezstt.server import serve
        serve(cfg, make_source, proto_out)
    else:  # dev console mode; the Tauri shell always runs --serve
        app = App(cfg, make_source(), build_transcriber(cfg))
        app.subscribe(console_printer)
        app.run_console()


if __name__ == "__main__":
    main()
