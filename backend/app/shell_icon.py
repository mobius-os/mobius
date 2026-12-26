"""Möbius's own installed-app icons, painted onto the current theme background.

The shell's PWA icons used to be flat PNGs with a baked ground colour, so the
installed app's launcher icon and splash showed whatever ground the file was
drawn on (a dark slate for a long time) instead of the page's `--bg`. The
artwork now ships once as a transparent mark (`icons/mark-512.png`) and these
three icon paths are composited onto the effective theme background when they
are requested. The manifest adds the background to the icon URLs so an
installed app sees a new icon when the theme changes.

When the mark is missing (an older baked build) or the background is not a
colour Pillow understands, callers fall back to the static PNG files.
"""

from __future__ import annotations

import io
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageColor

# The logo as SVG and the scripts that draw it and export every image are kept in
# pull request #3006, not here:
# https://github.com/mobius-os/mobius/tree/8fbc4e5089dec0108a652b4f66f0a0dc87e6953c/assets/logo
MARK_PATH = "icons/mark-512.png"

# Served path -> square pixel size. The mark keeps its maskable safe-zone
# padding, so every size is a plain resize of the whole canvas.
THEMED_ICON_SIZES = {
  "icons/icon-192.png": 192,
  "icons/icon-512.png": 512,
  "apple-touch-icon.png": 180,
}


def themed_icon_png(mark: Path | None, path: str, bg: str) -> bytes | None:
  """PNG bytes of `path` composited onto `bg`, or None to serve the file."""
  size = THEMED_ICON_SIZES.get(path)
  if size is None or mark is None:
    return None
  try:
    stamp = mark.stat().st_mtime_ns
    rgb = ImageColor.getrgb(bg.strip())[:3]
    return _render(str(mark), stamp, rgb, size)
  except (OSError, ValueError, AttributeError):
    return None


@lru_cache(maxsize=16)
def _render(mark_path: str, _stamp: int, rgb: tuple[int, int, int], size: int) -> bytes:
  with Image.open(mark_path) as src:
    mark = src.convert("RGBA")
  if mark.size != (size, size):
    mark = mark.resize((size, size), Image.LANCZOS)
  ground = Image.new("RGBA", mark.size, (*rgb, 255))
  ground.alpha_composite(mark)
  out = io.BytesIO()
  ground.convert("RGB").save(out, format="PNG", optimize=True)
  return out.getvalue()


def icon_version(bg: str) -> str:
  """A URL-safe token for the background, used to version icon URLs."""
  return "".join(ch for ch in bg.strip().lower() if ch.isalnum()) or "default"
