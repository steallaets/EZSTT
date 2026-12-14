"""Where EZSTT keeps its files.

One user-owned directory holds everything (config.json, models/, cache/,
logs/), resolved once at import time:
  installed (frozen exe):  %APPDATA%\\EZSTT - the NSIS installer owns
                           %LOCALAPPDATA%\\EZSTT, so user data must stay out
                           of it to survive uninstalls
  from source:             the repo root, exactly where the project has
                           always kept it (config.json, models/, .ov_cache/)

EZSTT_DIR overrides the location (used by tests to run against a scratch
directory; the Rust shell honors it for its engine.log too).
"""

import os
import sys
from pathlib import Path

IS_FROZEN = getattr(sys, "frozen", False)
# engine/ezstt/paths.py -> repo root (only meaningful when running from source)
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def app_dir() -> Path:
    env = os.environ.get("EZSTT_DIR")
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
    if not IS_FROZEN and "EZSTT_DIR" not in os.environ:
        return app_dir() / ".ov_cache"
    return app_dir() / "cache"


def transcripts_dir() -> Path:
    """Streaming-mode session transcripts (<id>.jsonl / .md / optional .wav)."""
    return app_dir() / "transcripts"
