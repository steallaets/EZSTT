"""Isolated Rechnik profile. Tests may override its location via RECHNIK_DIR."""

import os
import sys
from pathlib import Path

IS_FROZEN = getattr(sys, "frozen", False)
# engine/ezstt/paths.py -> repo root (only meaningful when running from source)
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def app_dir() -> Path:
    env = os.environ.get("RECHNIK_DIR")
    if env:
        return Path(env)
    if IS_FROZEN:
        return Path(os.environ["APPDATA"]) / "Rechnik"
    return _REPO_ROOT / ".rechnik"


def config_path() -> Path:
    return app_dir() / "config.json"


def models_dir() -> Path:
    return app_dir() / "models"


def default_cache_dir() -> Path:
    # the source layout predates this module; keep its .ov_cache name so the
    # existing multi-GB compiled-blob cache is reused as-is
    if not IS_FROZEN and "RECHNIK_DIR" not in os.environ:
        return app_dir() / ".ov_cache"
    return app_dir() / "cache"


def transcripts_dir() -> Path:
    """Streaming-mode session transcripts (<id>.jsonl / .md / optional .wav)."""
    return app_dir() / "transcripts"
