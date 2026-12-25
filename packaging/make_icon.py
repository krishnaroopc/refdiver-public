r"""Build the refdiver icons from ``logos/refdiver.svg`` (run by hand; outputs are committed).

Usage: ``.venv\Scripts\python.exe packaging\make_icon.py [--icns-only]``
(``--icns-only`` writes just the macOS icon and leaves the other files alone.)

Needs ImageMagick (``magick``) on PATH to rasterise the SVG once; Pillow does the rest.
The SVG is an A4 page with the "R" in the middle, so the page is trimmed to the glyph
and centred on a transparent square with a small margin.

Outputs (all transparent PNG unless noted):
  packaging/refdiver.ico          multi-size .ico: exe, desktop and Start-menu shortcuts
  packaging/refdiver.icns         macOS app icon (16 to 1024 px), used by the .app bundle
  packaging/icons/refdiver-N.png  N = 16 24 32 48 64 128 256 512
  refdiver/static/icon.png        64 px, the tray icon (loaded by refdiver/desktop.py)
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SVG = ROOT / "logos" / "refdiver.svg"
ICO = ROOT / "packaging" / "refdiver.ico"
ICNS = ROOT / "packaging" / "refdiver.icns"
PNG_DIR = ROOT / "packaging" / "icons"
TRAY_PNG = ROOT / "refdiver" / "static" / "icon.png"

ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
PNG_SIZES = (16, 24, 32, 48, 64, 128, 256, 512)
MASTER = 1024
MARGIN = 0.06  # fraction of the canvas left empty on each side


def rasterise() -> Image.Image:
    """The SVG as a trimmed RGBA image."""
    magick = shutil.which("magick")
    if magick is None:
        raise SystemExit("ImageMagick (magick) is needed on PATH to rasterise the SVG")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "full.png"
        subprocess.run(
            [magick, "-background", "none", "-density", "300", str(SVG), str(out)], check=True
        )
        image = Image.open(out).convert("RGBA")
    box = image.getchannel("A").getbbox()
    if box is None:
        raise SystemExit("the SVG rendered fully transparent")
    return image.crop(box)


def square_master(glyph: Image.Image) -> Image.Image:
    inner = round(MASTER * (1 - 2 * MARGIN))
    scale = inner / max(glyph.size)
    glyph = glyph.resize(
        (max(1, round(glyph.width * scale)), max(1, round(glyph.height * scale))),
        Image.Resampling.LANCZOS,
    )
    canvas = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    canvas.paste(glyph, ((MASTER - glyph.width) // 2, (MASTER - glyph.height) // 2), glyph)
    return canvas


def write_icns(master: Image.Image) -> None:
    # Pillow's ICNS writer makes every size from 16 to 1024 px out of the 1024 px master.
    master.save(ICNS, format="ICNS")
    print(f"wrote {ICNS} ({ICNS.stat().st_size} bytes)")


def main() -> None:
    master = square_master(rasterise())
    write_icns(master)
    if "--icns-only" in sys.argv[1:]:
        return
    PNG_DIR.mkdir(parents=True, exist_ok=True)
    for size in PNG_SIZES:
        master.resize((size, size), Image.Resampling.LANCZOS).save(PNG_DIR / f"refdiver-{size}.png")
    # Pillow's ICO writer scales the source down itself; give it the 256 px render so the
    # small frames come from the same Lanczos path as the PNGs.
    master.resize((256, 256), Image.Resampling.LANCZOS).save(
        ICO, format="ICO", sizes=[(s, s) for s in ICO_SIZES]
    )
    TRAY_PNG.parent.mkdir(parents=True, exist_ok=True)
    master.resize((64, 64), Image.Resampling.LANCZOS).save(TRAY_PNG)
    print(f"wrote {ICO} ({ICO.stat().st_size} bytes, sizes {ICO_SIZES})")
    print(f"wrote {len(PNG_SIZES)} PNGs to {PNG_DIR} and {TRAY_PNG}")


if __name__ == "__main__":
    main()
