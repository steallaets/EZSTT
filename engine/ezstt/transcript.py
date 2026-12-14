"""Streaming-session transcript files under paths.transcripts_dir().

One session = <id>.jsonl (written as it happens, so a crash loses nothing
already committed) + <id>.md rendered when the session ends (+ <id>.wav when
audio saving is on). The jsonl is line-typed:

    {"type": "session", "id": ..., "title": ..., "started_at": ..., ...}
    {"type": "segment", "seq": 1, "t0": 12.48, "t1": 13.36, "text": " the lazy dog"}
    ...
    {"type": "end", "ended_at": ..., "duration_s": ..., "words": ...}

Segment texts concatenate verbatim (a leading space marks a word start; a
chunk boundary inside a word yields a piece without one), so the transcript
text is simply "".join(seg["text"]).
"""

import json
import re
import secrets
import time
import wave
from pathlib import Path

import numpy as np

SESSION_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:-[a-f0-9]{8})?$")
PARAGRAPH_GAP_S = 1.5      # silence between segments that starts a new paragraph
PARAGRAPH_MAX_S = 120.0    # ... or a sentence end once a paragraph runs this long


def new_session_id(now=None) -> str:
    return time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(now)) + "-" + secrets.token_hex(4)


def is_session_id(value) -> bool:
    return isinstance(value, str) and bool(SESSION_ID_RE.match(value))


def clock(seconds: float) -> str:
    """m:ss / h:mm:ss transcript stamps."""
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def render_text(segments) -> str:
    return "".join(seg["text"] for seg in segments).strip()


def paragraphs(segments):
    """Group segments into paragraphs: a pause >= PARAGRAPH_GAP_S starts one,
    as does a sentence end once the current paragraph is long enough."""
    groups, current = [], []
    for seg in segments:
        if current:
            gap = seg["t0"] - current[-1]["t1"]
            long = seg["t0"] - current[0]["t0"] >= PARAGRAPH_MAX_S
            ends_sentence = current[-1]["text"].rstrip()[-1:] in ".?!"
            if gap >= PARAGRAPH_GAP_S or (long and ends_sentence):
                groups.append(current)
                current = []
        current.append(seg)
    if current:
        groups.append(current)
    return groups


def render_md(meta: dict, segments, end: dict | None = None) -> str:
    started = str(meta.get("started_at", ""))[:16].replace("T", " ")
    title = meta.get("title") or f"Streaming session {started}"
    facts = [f"Recorded {started or '?'}"]
    if end:
        facts.append(clock(end.get("duration_s", 0)))
        facts.append(f"{end.get('words', 0):,} words")
    else:
        facts.append("(session did not end cleanly)")
    if meta.get("model"):
        facts.append(f"{meta['model']} on {meta.get('device', '?')}")
    lines = [f"# {title}", "", " · ".join(facts), ""]
    for group in paragraphs(segments):
        text = render_text(group)
        if text:
            lines += [f"[{clock(group[0]['t0'])}] {text}", ""]
    return "\n".join(lines)


def _open_wav(path: Path, sample_rate: int):
    """16-bit PCM mono; wave patches the RIFF header on every write to a
    seekable file, so a crash mid-session still leaves a playable file."""
    w = wave.open(str(path), "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(sample_rate)
    return w


class SessionWriter:
    def __init__(self, root: Path, meta: dict, save_audio: bool):
        root.mkdir(parents=True, exist_ok=True)
        self.meta = meta
        self.jsonl_path = root / f"{meta['id']}.jsonl"
        self.md_path = root / f"{meta['id']}.md"
        self.wav_path = root / f"{meta['id']}.wav" if save_audio else None
        self._segments = []
        self._f = open(self.jsonl_path, "x", encoding="utf-8")
        self._line({"type": "session", **meta})
        self._wav = _open_wav(self.wav_path, meta.get("sample_rate", 16000)) if save_audio else None

    def _line(self, obj):
        self._f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self._f.flush()

    def write_segment(self, seg: dict):
        self._segments.append(seg)
        self._line({"type": "segment", **seg})

    def write_audio(self, block: np.ndarray):
        if self._wav is not None:
            self._wav.writeframes(np.clip(block * 32767.0, -32768, 32767).astype("<i2").tobytes())

    @property
    def files(self) -> dict:
        return {"jsonl": str(self.jsonl_path), "md": str(self.md_path),
                "wav": str(self.wav_path) if self.wav_path else None}

    def close(self, end: dict) -> dict:
        """Write the end line, render the markdown, close the audio."""
        try:
            self._line({"type": "end", **end})
        finally:
            self._f.close()
            if self._wav is not None:
                self._wav.close()
        self.md_path.write_text(render_md(self.meta, self._segments, end), encoding="utf-8")
        return self.files


def _read_lines(path: Path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue  # a torn last line from a crash


def load_session(root: Path, session_id: str) -> dict | None:
    if not is_session_id(session_id):
        return None
    path = root / f"{session_id}.jsonl"
    if not path.is_file():
        return None
    meta, end, segments = None, None, []
    for obj in _read_lines(path):
        kind = obj.pop("type", None)
        if kind == "session":
            meta = obj
        elif kind == "segment":
            segments.append(obj)
        elif kind == "end":
            end = obj
    if meta is None:
        return None
    wav = root / f"{session_id}.wav"
    return {
        "session": meta, "segments": segments, "end": end,
        "files": {"jsonl": str(path),
                  "md": str(root / f"{session_id}.md"),
                  "wav": str(wav) if wav.is_file() else None},
    }


def list_sessions(root: Path) -> list[dict]:
    """Newest first. Reads only the first and last line of each file."""
    out = []
    if not root.is_dir():
        return out
    for path in sorted(root.glob("*.jsonl"), reverse=True):
        if not is_session_id(path.stem):
            continue
        try:
            with open(path, "rb") as f:
                first = f.readline()
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 4096))
                tail = f.read().splitlines()
            meta = json.loads(first.decode("utf-8"))
            last = json.loads(tail[-1].decode("utf-8")) if tail else {}
        except (OSError, ValueError, IndexError):
            continue
        if meta.get("type") != "session":
            continue
        complete = last.get("type") == "end"
        out.append({
            "id": path.stem,
            "title": meta.get("title") or "",
            "started_at": meta.get("started_at"),
            "duration_s": last.get("duration_s") if complete else None,
            "words": last.get("words") if complete else None,
            "complete": complete,
        })
    return out
