"""Configuration loading/saving for EZSTT (config.json with sane defaults).

This module owns the whole config schema: defaults, validation rules, the
raw-vs-resolved split (`model` / `cache_dir` are stored raw and resolved on
assignment), and (de)serialization. The protocol server and the loader both
validate through `validate_value` so a hand-edited file and a set_config
patch obey the same rules.
"""

import json
import os
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from ezstt import paths, vault
from ezstt.transcriber import is_model_dir

DEFAULTS = {
    "hotkey": "right ctrl",          # e.g. "copilot", "right ctrl", "f9", "ctrl+alt+space"
    "mode": "hold",                  # "hold" (push-to-talk) or "toggle"
    "model": "parakeet-unified-en-0.6b",  # manifest id, or a path (relative to config dir)
    "device": "NPU",                 # "NPU" or "CPU" (GPU is not supported)
    "input_device": None,            # null = default mic; legacy index or exact WASAPI name
    "language": "en",                # ISO code like "en", or "auto"
    "ui_language": "auto",
    "injection_method": "paste",     # "paste" (clipboard + Ctrl+V) or "type" (keystrokes)
    "restore_clipboard": True,
    "paste_delay_ms": 250,
    "min_duration_s": 0.3,
    "max_duration_s": 0.0,           # recording watchdog; 0 = unlimited
    "silence_threshold": 0.0045,     # frame RMS below this counts as silence
    "min_speech_s": 0.2,             # recordings with less voiced audio are dropped
                                     # (never feed silence to Whisper - it hallucinates "Thank you.")
    "sample_rate": 16000,
    "mic_enabled": True,
    "keep_mic_open": False,           # keep the input stream open so no speech is clipped
    "overlay": True,                 # show the on-screen status pill
    "overlay_opacity": 0.6,          # 0.3 .. 1.0 (pill placement only; the island is solid)
    "overlay_placement": "bottom",   # "bottom" pill, or "island": a wing of a YASB
                                     # adaptive bar's center island (see README)
    "cache_dir": None,               # compiled-model cache; null = platform default
    # streaming mode (continuous transcription)
    "stream_save_audio": False,      # also keep the session audio as <id>.wav
    # forward the streaming session to a server (outbound HTTPS, bearer token)
    "offline_only": True,
    "forward_enabled": False,
    "forward_url": "",               # e.g. https://transcripts.example.com
    "forward_token": "",
    "forward_device": "",            # name shown on the server; empty = generic label
}

_LEGACY_ALIASES = {"model_dir": "model"}  # pre-1.0 config files

CHOICES = {
    "ui_language": ("auto", "en", "ru"),
    "mode": ("hold", "toggle"),
    "injection_method": ("paste", "type"),
    "device": ("NPU", "CPU"),
    "overlay_placement": ("bottom", "island"),
}
NUMERIC_LIMITS = {  # key -> (cast, min, max)
    "paste_delay_ms": (int, 0, 5000),
    "min_duration_s": (float, 0.0, 10.0),
    "max_duration_s": (float, 0.0, 600.0),  # 0 disables the watchdog
    "silence_threshold": (float, 0.0, 1.0),
    "min_speech_s": (float, 0.0, 10.0),
    "overlay_opacity": (float, 0.3, 1.0),
}
_BOOL_KEYS = ("mic_enabled", "restore_clipboard", "keep_mic_open", "overlay",
              "stream_save_audio", "forward_enabled", "offline_only")


def validate_value(key, value):
    """Normalize one config value or raise ValueError.

    Covers every mechanical rule; hotkey *syntax* is checked by the caller
    via hotkeys.parse_hotkey (importing it here would pull pynput into every
    config load)."""
    if key in NUMERIC_LIMITS:
        cast, lo, hi = NUMERIC_LIMITS[key]
        try:
            value = cast(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number")
        if not lo <= value <= hi:
            raise ValueError(f"{key} must be in [{lo}, {hi}]")
    elif key in CHOICES:
        if key == "device" and isinstance(value, str):
            value = value.strip().upper()
        if value not in CHOICES[key]:
            raise ValueError(f"{key} must be one of {CHOICES[key]}")
    elif key in _BOOL_KEYS:
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be a boolean")
    elif key == "sample_rate":
        if int(value) != 16000:
            raise ValueError("sample_rate must be 16000 (Whisper requirement)")
        value = 16000
    elif key == "input_device":
        if not (value is None or type(value) is int and value >= 0 or isinstance(value, str) and value.strip()):
            raise ValueError("input_device must be null, an index, or a name")
    elif key in ("hotkey", "language", "model"):
        value = str(value).strip()
        if not value and key != "model":  # model "" = nothing selected (unloaded)
            raise ValueError(f"{key} must not be empty")
        if key in ("hotkey", "language"):
            value = value.lower()
    elif key == "cache_dir":
        if not (value is None or isinstance(value, str)):
            raise ValueError("cache_dir must be null or a path")
    elif key == "forward_url":
        value = str(value or "").strip().rstrip("/")
        url = urlsplit(value)
        if value and (url.scheme != "https" or not url.hostname or url.username is not None
                      or url.query or url.fragment or "\\" in value or any(c.isspace() for c in value)):
            raise ValueError("Use an HTTPS server URL without credentials or query parameters")
    elif key in ("forward_token", "forward_device"):
        value = str(value or "").strip()
        if key == "forward_device" and len(value) > 64:
            raise ValueError("forward_device must be at most 64 characters")
    return value


def resolve_model(value: str, base_dir: Path) -> str:
    """A `model` value is a managed-model id ("whisper-base-int8") unless it
    is an absolute path, contains a path separator, or names an existing
    model directory relative to the config dir (the pre-1.0 convention)."""
    if not value:
        return ""  # nothing selected
    p = Path(value)
    if p.is_absolute():
        return str(p)
    local = base_dir / value
    if "/" in value or "\\" in value or is_model_dir(local):
        return str(local.resolve())
    return str((paths.models_dir() / value).resolve())


class Config:
    """Attribute access mirrors DEFAULTS. `model` and `cache_dir` take the
    raw config value on assignment and keep a resolved form up to date
    (`model_dir`; `cache_dir` itself reads back resolved, raw is kept in
    `raw_cache_dir`)."""

    def __init__(self, data: dict, path: Path):
        self.extra = {}
        self.path = Path(path).resolve()  # where saves go; may differ via --config
        self.base_dir = self.path.parent
        for key in DEFAULTS:
            setattr(self, key, data[key])

    @property
    def model(self) -> str:
        return self._model

    @model.setter
    def model(self, raw) -> None:
        self._model = str(raw)
        self.model_dir = resolve_model(self._model, self.base_dir)

    @property
    def cache_dir(self) -> str:
        return self._cache_dir

    @cache_dir.setter
    def cache_dir(self, raw) -> None:
        self.raw_cache_dir = raw
        self._cache_dir = (str((self.base_dir / raw).resolve()) if raw
                           else str(paths.default_cache_dir()))

    def __repr__(self):
        d = raw_dict(self)
        if d.get("forward_token"):
            d["forward_token"] = "***"
        return f"Config({d!r})"


def raw_dict(cfg: Config) -> dict:
    """The config in its on-disk form: raw values for every DEFAULTS key."""
    return {key: (cfg.raw_cache_dir if key == "cache_dir" else getattr(cfg, key))
            for key in DEFAULTS}


_write_lock = threading.RLock()


def _atomic(target, data):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            name.unlink(missing_ok=True)
            raise
    try:
        os.replace(name, target)
    finally:
        name.unlink(missing_ok=True)


def _encode(data):
    return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def _read(path):
    obj = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError("Invalid configuration")
    return obj


def load_config(path) -> Config:
    path = Path(path)
    user = {}
    if path.exists():
        try:
            user = _read(path)
        except (ValueError, UnicodeError):
            backup = path.with_suffix(".bak")
            # A damaged file can still contain credentials.
            import base64
            sealed = vault.seal(base64.b64encode(path.read_bytes()).decode())
            _atomic(path.with_suffix(".damaged.dpapi"), sealed.encode())
            if backup.exists():
                user = _read(backup)
            _atomic(path, _encode(user))
    legacy = user.get("forward_token")
    if legacy:
        if not isinstance(legacy, str):
            raise ValueError("Invalid legacy credential")
        user["token_dpapi"] = vault.seal(legacy)
        user.pop("forward_token")
        backup = path.with_suffix(".migration.bak")
        _atomic(backup, _encode(user))
        if vault.unseal(_read(backup)["token_dpapi"]) != legacy:
            raise OSError("Credential migration failed")
        _atomic(path, _encode(user))
    user = {_LEGACY_ALIASES.get(k, k): v for k, v in user.items()}
    data = dict(DEFAULTS)
    for key in user.keys() & DEFAULTS.keys():
        try:
            data[key] = validate_value(key, user[key])
        except (ValueError, TypeError, OverflowError):
            if key == "input_device":
                data[key] = "Unavailable"
            if key == "mic_enabled":
                data[key] = False
            print(f"[config] invalid {key}, using default")
    if user.get("token_dpapi"):
        data["forward_token"] = vault.unseal(user["token_dpapi"])
    if data["offline_only"] or not data["forward_url"]:
        data["forward_enabled"] = False
    cfg = Config(data, path)
    cfg.extra = {k: v for k, v in user.items() if k not in DEFAULTS and k != "token_dpapi"}
    return cfg


def save_config(cfg: Config, path=None) -> None:
    target = Path(path or cfg.path)
    with _write_lock:
        data = {**cfg.extra, **raw_dict(cfg)}
        token = data.pop("forward_token")
        if token:
            data["token_dpapi"] = vault.seal(token)
        encoded = _encode(data)
        if target.exists():
            previous = _read(target)
            if "forward_token" not in previous:
                _atomic(target.with_suffix(".bak"), _encode(previous))
        _atomic(target, encoded)
        if not target.with_suffix(".bak").exists():
            _atomic(target.with_suffix(".bak"), encoded)
