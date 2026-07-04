"""Render EZSTT's app icon and the state-colored tray dots (no PIL needed).

Everything is drawn from signed-distance fields with numpy and written as PNG
by hand, so the only dependency is the engine venv. Outputs:

  ui/assets/icon.png            1024x1024 master (feed to `npx tauri icon`)
  src-tauri/icons/tray/*.png    32x32 state dots embedded by tray.rs

    engine\\.venv\\Scripts\\python tools\\make_icons.py
"""

import struct
import sys
import zlib
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent

# palette shared with ui/src/shared/theme.css and the old tkinter overlay
TRAY_STATES = {
    "ready": (0x34, 0xD3, 0x99),
    "listening": (0xF8, 0x71, 0x71),
    "transcribing": (0x60, 0xA5, 0xFA),
    "loading": (0xFB, 0xBF, 0x24),
    "error": (0xEF, 0x44, 0x44),
}


def write_png(path: Path, rgba: np.ndarray) -> None:
    h, w, _ = rgba.shape
    raw = b"".join(b"\x00" + rgba[y].tobytes() for y in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b""))


def grid(size: int, ss: int = 4):
    """Pixel-center coordinate grids at ss x supersampling."""
    n = size * ss
    c = (np.arange(n) + 0.5) / ss  # coordinates in output-pixel units
    return np.meshgrid(c, c)


def downsample(a: np.ndarray, ss: int) -> np.ndarray:
    h, w = a.shape
    return a.reshape(h // ss, ss, w // ss, ss).mean(axis=(1, 3))


def sdf_rounded_rect(x, y, cx, cy, hw, hh, r):
    dx = np.abs(x - cx) - (hw - r)
    dy = np.abs(y - cy) - (hh - r)
    return np.hypot(np.maximum(dx, 0), np.maximum(dy, 0)) - r


def coverage(sdf, ss: int) -> np.ndarray:
    return downsample((sdf < 0).astype(np.float32), ss)


def compose(base: np.ndarray, alpha: np.ndarray, rgb) -> None:
    """Paint rgb onto base (H,W,4 float 0..1) with per-pixel alpha."""
    a = alpha[..., None]
    color = np.array([c / 255.0 for c in rgb], dtype=np.float32)
    base[..., :3] = base[..., :3] * (1 - a) + color * a
    base[..., 3:] = np.maximum(base[..., 3:], a)


def app_icon(size: int = 1024) -> np.ndarray:
    ss = 4
    x, y = grid(size, ss)
    img = np.zeros((size, size, 4), dtype=np.float32)
    s = size / 1024.0  # everything below is designed in 1024-space

    # dark rounded square with a subtle vertical sheen
    plate = coverage(sdf_rounded_rect(x, y, 512 * s, 512 * s,
                                      448 * s, 448 * s, 232 * s), ss)
    compose(img, plate, (0x14, 0x14, 0x1C))
    ys = (np.arange(size) + 0.5) / size
    sheen = np.clip(0.5 - ys, 0, 1)[:, None] * 0.10  # brighter toward the top
    img[..., :3] = np.clip(img[..., :3] + (plate * sheen)[..., None], 0, 1)

    # five waveform capsules, teal -> blue across the row
    heights = [0.32, 0.58, 0.86, 0.58, 0.32]
    teal = np.array([0x34, 0xD3, 0x99], dtype=np.float32)
    blue = np.array([0x60, 0xA5, 0xFA], dtype=np.float32)
    n = len(heights)
    span = 560 * s                      # total width of the bar row
    bar_w = 76 * s
    step = (span - bar_w) / (n - 1)
    x0 = 512 * s - span / 2 + bar_w / 2
    inner_h = 560 * s                   # tallest bar height
    for i, hfrac in enumerate(heights):
        cx = x0 + i * step
        hh = inner_h * hfrac / 2
        cap = coverage(sdf_rounded_rect(x, y, cx, 512 * s, bar_w / 2, hh, bar_w / 2), ss)
        t = i / (n - 1)
        rgb = tuple((teal * (1 - t) + blue * t).tolist())
        compose(img, cap, rgb)

    return (img * 255 + 0.5).astype(np.uint8)


def tray_dot(rgb, size: int = 32) -> np.ndarray:
    ss = 8
    x, y = grid(size, ss)
    img = np.zeros((size, size, 4), dtype=np.float32)
    c = size / 2.0
    r_outer = size * 0.42
    # dark outline ring keeps the dot readable on light taskbars
    ring = coverage(np.hypot(x - c, y - c) - r_outer, ss)
    compose(img, ring, (0x1A, 0x1A, 0x22))
    dot = coverage(np.hypot(x - c, y - c) - (r_outer - size * 0.075), ss)
    compose(img, dot, rgb)
    return (img * 255 + 0.5).astype(np.uint8)


def main():
    out_master = REPO / "ui" / "assets" / "icon.png"
    write_png(out_master, app_icon())
    print(f"wrote {out_master}")

    for name, rgb in TRAY_STATES.items():
        out = REPO / "src-tauri" / "icons" / "tray" / f"{name}.png"
        write_png(out, tray_dot(rgb))
        print(f"wrote {out}")

    print("\nnow run:  npx tauri icon ui/assets/icon.png")


if __name__ == "__main__":
    sys.exit(main())
