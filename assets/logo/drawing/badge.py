"""The notification symbol: the logo's coloured parts in one white, with its lines cut out."""

import io

import cairosvg
import cv2
import numpy as np
from PIL import Image

SIZE = 96
FINGERTIP_JOINT = [(1745, 1054), (1786, 1055), (1838, 1036)]


def disc(size):
  return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))


def silhouette(svg):
  """The drawing's coloured parts as one mask, with its black lines cut out."""
  image = Image.open(io.BytesIO(cairosvg.svg2png(svg.encode(), output_width=2000)))
  rgba = np.array(image.convert('RGBA'))
  mask = ((rgba[..., 3] > 128) & (rgba[..., :3].max(2) > 70)).astype('uint8')
  mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, disc(10))  # wrinkles, grain and other hairlines go
  mask = cv2.erode(mask, disc(5))  # the lines that stay get a little wider
  mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, disc(13))

  # The fingertip joint is thinner than those lines, so it gets a band of its own.
  line = np.array(FINGERTIP_JOINT, np.int32)
  cv2.polylines(mask, [line], False, 0, 54)
  band = np.zeros_like(mask)
  cv2.polylines(band, [line], False, 1, 20)
  band[:, : line[0][0] + 2] = 0
  band[:, line[-1][0] - 1 :] = 0

  count, parts, stats, _ = cv2.connectedComponentsWithStats(mask)
  for i in range(1, count):
    if stats[i, cv2.CC_STAT_AREA] < 2200:
      mask[parts == i] = 0
  return cv2.GaussianBlur((mask | band) * 255, (0, 0), 3) > 127


def write(svg, folder):
  mask = silhouette(svg)
  ys, xs = np.where(mask)
  scale = 80 / max(np.ptp(xs), np.ptp(ys))
  dx = SIZE / 2 - scale * (xs.min() + xs.max()) / 2
  dy = SIZE / 2 - scale * (ys.min() + ys.max()) / 2
  contours, _ = cv2.findContours(mask.astype('uint8'), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
  d = ''
  for contour in contours:
    if cv2.contourArea(contour) < 250:
      continue
    points = cv2.approxPolyDP(contour, 1.6, True)[:, 0]
    d += 'M' + 'L'.join('%.2f %.2f' % (x * scale + dx, y * scale + dy) for x, y in points) + 'Z'
  badge = (
    '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
    '<svg xmlns="http://www.w3.org/2000/svg" version="1.2" baseProfile="tiny" '
    'viewBox="0.00 0.00 96.00 96.00" width="24.000px" height="24.000px">\n'
    f'<path fill="#fefefe" fill-rule="evenodd" d="{d}"/>\n</svg>\n'
  )
  (folder / 'notification-badge.svg').write_text(badge)
  cairosvg.svg2png(
    badge.encode(), write_to=str(folder / 'notification-badge.png'), output_width=SIZE, output_height=SIZE
  )
