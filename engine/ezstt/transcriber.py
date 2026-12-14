"""Transcriber loading: Whisper (OpenVINO GenAI) or Parakeet-Unified (OpenVINO).

The device is passed explicitly ("NPU" by default); OpenVINO raises if the
model cannot be compiled for that device - there is no silent fallback.
CACHE_DIR caches the compiled NPU blob so later startups skip compilation.

`create_transcriber` dispatches on the model directory's contents (each
architecture has a distinctive encoder filename), so local dev exports work
without any manifest metadata. All transcribers share one interface:
ctor (model_dir, device, language, cache_dir), attrs .device/.load_seconds,
methods warmup(), transcribe(float32 mono 16 kHz) -> (text, seconds),
set_language(str).
"""

import json
import time
from pathlib import Path

import numpy as np

_WHISPER_SENTINEL = "openvino_encoder_model.xml"
_UNIFIED_SENTINEL = "nemotron_encoder.xml"  # FluidInference's unified/nemotron exports


def model_type(path) -> str | None:
    """"whisper" | "parakeet-unified" | None, sniffed from directory
    contents.

    A falsy path (the "no model selected" sentinel) is never a model dir; guard
    it explicitly so we don't route Path("") -> Path(".") into a cwd sniff."""
    if not path:
        return None
    p = Path(path)
    if (p / _WHISPER_SENTINEL).exists():
        return "whisper"
    if (p / _UNIFIED_SENTINEL).exists():
        return "parakeet-unified"
    return None


def is_model_dir(path) -> bool:
    """True if the directory holds a supported exported model."""
    return model_type(path) is not None


def create_transcriber(model_dir, device="NPU", language="en", cache_dir=None):
    from .models import verify_model
    verify_model(Path(model_dir))
    kind = model_type(model_dir)
    if kind == "parakeet-unified":
        # lazy import: keeps the Whisper startup path unchanged
        from ezstt.parakeet import SPECS, ParakeetTranscriber
        return ParakeetTranscriber(model_dir, device=device, language=language,
                                   cache_dir=cache_dir, spec=SPECS[kind])
    if kind == "whisper":
        return WhisperTranscriber(model_dir, device=device, language=language,
                                  cache_dir=cache_dir)
    raise FileNotFoundError(f"No supported OpenVINO model found at {model_dir}.")


def _is_multilingual(model_dir) -> bool:
    try:
        gen = json.loads(
            (Path(model_dir) / "generation_config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True  # no metadata: assume multilingual (historical behavior)
    return bool(gen.get("is_multilingual") or gen.get("lang_to_id"))


class WhisperTranscriber:
    def __init__(self, model_dir, device="NPU", language="en", cache_dir=None):
        # heavy DLL chain (~seconds): keep off the import path so the GUI can
        # appear before the OpenVINO runtime loads on the startup thread
        import openvino_genai

        model_dir = Path(model_dir)
        if not (model_dir / _WHISPER_SENTINEL).exists():
            raise FileNotFoundError(
                f"No supported OpenVINO model found at {model_dir}.\n"
                "Run .\\export_model.ps1 first (one-time download + conversion)."
            )
        properties = {}
        if cache_dir:
            Path(cache_dir).mkdir(parents=True, exist_ok=True)
            properties["CACHE_DIR"] = str(cache_dir)

        self.device = device
        t0 = time.perf_counter()
        self.pipe = openvino_genai.WhisperPipeline(str(model_dir), device, **properties)
        self.load_seconds = time.perf_counter() - t0

        config = self.pipe.get_generation_config()
        config.return_timestamps = False
        self._config = config
        self._multilingual = _is_multilingual(model_dir)
        self._pass_list = False  # some genai versions want list[float], not ndarray
        self.set_language(language)

    def set_language(self, language: str):
        # English-only exports (.en models) have no language tokens; setting
        # "<|en|>" makes generate() fail, so leave the config untouched for them.
        if not self._multilingual:
            self._config.language = None
            return
        if language and language != "auto":
            self._config.language = f"<|{language}|>"
            self._config.task = "transcribe"
        else:
            self._config.language = None

    def _generate(self, samples: np.ndarray):
        if not self._pass_list:
            try:
                return self.pipe.generate(samples, self._config)
            except TypeError:
                self._pass_list = True
        return self.pipe.generate(samples.tolist(), self._config)

    def warmup(self) -> float:
        """Run a short silent inference so the first real dictation is fast."""
        t0 = time.perf_counter()
        self._generate(np.zeros(16000, dtype=np.float32))
        return time.perf_counter() - t0

    def transcribe(self, samples) -> tuple[str, float]:
        """Returns (text, inference_seconds). samples: float32 mono @ 16 kHz."""
        samples = np.ascontiguousarray(samples, dtype=np.float32)
        t0 = time.perf_counter()
        result = self._generate(samples)
        elapsed = time.perf_counter() - t0
        texts = getattr(result, "texts", None)
        text = texts[0] if texts else str(result)
        return text.strip(), elapsed
