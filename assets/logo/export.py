"""Writes the app's logo images from logo.svg. See README.md."""

import io
from pathlib import Path

import cairosvg
from PIL import Image

HERE = Path(__file__).parent
PUBLIC = HERE.parents[1] / 'frontend/public'


def fitted(logo, size, length):
  """The logo centred on a transparent square, its longer side `length` pixels."""
  scale = length / max(logo.size)
  small = logo.resize((round(logo.width * scale), round(logo.height * scale)), Image.LANCZOS)
  square = Image.new('RGBA', (size, size))
  square.paste(small, ((size - small.width) // 2, (size - small.height) // 2))
  return square


def main():
  png = cairosvg.svg2png(url=str(HERE / 'logo.svg'), output_width=2000)
  logo = Image.open(io.BytesIO(png)).convert('RGBA')
  logo = logo.crop(logo.getbbox())

  header = fitted(logo, 288, 284).quantize(256, method=Image.Quantize.FASTOCTREE, dither=0)
  header.save(PUBLIC / 'moebius.png', optimize=True)

  # Installed-app icons keep a margin: launchers crop them to a circle or a rounded square.
  mark = fitted(logo, 512, 382)
  mark.save(PUBLIC / 'icons/mark-512.png', optimize=True)
  for path, size in (('icons/icon-192.png', 192), ('icons/icon-512.png', 512), ('apple-touch-icon.png', 180)):
    icon = Image.new('RGBA', (size, size), 'black')
    icon.alpha_composite(mark.resize((size, size), Image.LANCZOS))
    icon.save(PUBLIC / path, optimize=True)


if __name__ == '__main__':
  main()
