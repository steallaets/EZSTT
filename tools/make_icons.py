"""Draw the Rechnik sound bars. Run with Pillow from the repository root."""
from pathlib import Path
from PIL import Image, ImageDraw

icons = Path("src-tauri/icons")
colors = dict(ready="#34d399", listening="#f87171", transcribing="#22d3ee",
              loading="#fbbf24", error="#ef4444", paused="#9aa0a6")
bars = (5, 12, 19, 10, 6)


def mark(color):
    image = Image.new("RGBA", (768, 768))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, 767, 767), 185, "#10141b")
    for i, height in enumerate(bars):
        x = 128 + i * 128
        draw.rounded_rectangle((x-42, 384-height*16, x+42, 384+height*16), 42, color)
    return image


if __name__ == "__main__":
    image = mark("#22d3ee")
    for path in icons.glob("*.png"):
        with Image.open(path) as src:
            size = src.size
        image.resize(size, Image.Resampling.LANCZOS).save(path)
    image.save(icons / "icon.ico", sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])
    for state, color in colors.items():
        mark(color).resize((64, 64), Image.Resampling.LANCZOS).save(icons / "tray" / (state + ".png"))
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="24" height="24" rx="6" fill="#10141b"/><path d="M4 10v4m4-7v10m4-13v16m4-12v8m4-6v4" stroke="#22d3ee" stroke-width="2.6" stroke-linecap="round"/></svg>'
    for path in [icons / "app-icon.svg", Path("ui/assets/app-icon.svg")]:
        path.write_text(svg + "\n", encoding="utf-8")
