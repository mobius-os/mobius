"""Both hands as flat vector shapes, traced from reference.png.

regions.png numbers every part of the picture at SCALE times its size. The steps below clean that
map up by hand (coordinates are map pixels, relative to OFFSET); the functions after them turn parts into
SVG paths and take each part's two or three flat tones from the picture.
"""

import math
from pathlib import Path

import cv2
import numpy as np
from scipy import ndimage as nd

import behind

HERE = Path(__file__).parent
SCALE = 3
picture = cv2.resize(
  cv2.imread(str(HERE / 'reference.png'), 0), None, fx=SCALE, fy=SCALE, interpolation=cv2.INTER_CUBIC
)
SOURCE = cv2.imread(str(HERE / 'regions.png'), 0).astype(np.int32)
parts = SOURCE.copy()
# robot crop offset used for hand-read coordinates
OFFSET = (1780, 1300)


def to_parts(P):
  """Hand-read coordinates to positions in the parts map."""
  return np.array([(x + OFFSET[0], y + OFFSET[1]) for x, y in P], np.int32)


def spline(P, n=14):
  P = [np.array(p, float) for p in P]
  o = []
  for i in range(len(P) - 1):
    a, b, c, d = (P[max(i - 1, 0)], P[i], P[i + 1], P[min(i + 2, len(P) - 1)])
    for t in np.linspace(0, 1, n, endpoint=i == len(P) - 2):
      o.append(
        0.5 * (2 * b + (c - a) * t + (2 * a - 5 * b + 4 * c - d) * t * t + (3 * b - a - 3 * c + d) * t**3)
      )
  return o


def ink(P, w=18):
  """Draws a black line into the parts map."""
  cv2.polylines(parts, [to_parts(spline(P))], False, 0, w, cv2.LINE_8)


# areas whose shading must be flat because the picture had a circle there
flat = []


def disc(cx, cy, r, k):
  """Makes a circle part of k."""
  m = np.zeros(parts.shape, 'uint8')
  cv2.circle(m, (cx + OFFSET[0], cy + OFFSET[1]), r, 1, -1)
  parts[m > 0] = k
  flat.append(m > 0)


# where plates are continued under the pencil
under = np.zeros(parts.shape, bool)
flat.append(under)


def solid(k, *also):
  """Joins the parts into k and closes its holes."""
  m = nd.binary_fill_holes(np.isin(parts, [k, *also]))
  flat.append(m & (parts != k))
  parts[m] = k


def patch(P, k):
  """Makes a polygon part of k."""
  m = np.zeros(parts.shape, 'uint8')
  cv2.fillPoly(m, [to_parts(P)], 1)
  flat.append(m > 0)
  parts[m > 0] = k


# no circles on the robot: rivets go, hinge discs become plain ribbed joints under overlapping plates
for k in (60, 62, 134):
  keep = parts == k
  m = nd.binary_fill_holes(keep)
  h, n = nd.label(m & ~keep)
  for i in range(1, n + 1):
    q = h == i
    ys, xs = np.where(q)
    if len(ys) > 150 and 0.6 < np.ptp(xs) / max(np.ptp(ys), 1) < 1.6:
      parts[q] = k
      flat.append(q)
# wrist plate hinge -> plates simply meet
disc(398, 1690, 80, 134)
top = np.zeros(parts.shape, 'uint8')
cv2.fillPoly(
  top, [to_parts([(290, 1590), (490, 1590), (490, 1606), (452, 1622), (375, 1650), (300, 1697)])], 1
)
parts[(top > 0) & (parts == 134)] = 0
patch(
  [(322, 1690), (375, 1650), (452, 1622), (482, 1632), (482, 1750), (450, 1740), (385, 1722), (325, 1728)],
  119,
)
ink([(292, 1700), (375, 1648), (455, 1616)], 22)
ink([(300, 1742), (330, 1727), (385, 1721), (456, 1741)], 13)
ink([(318, 1690), (330, 1727)], 12)
# finger base
solid(98, 104)
patch([(1172, 1255), (1150, 1330), (1138, 1385), (1165, 1412), (1200, 1418), (1226, 1424), (1240, 1340)], 59)
patch([(1230, 1340), (1206, 1418), (1250, 1434), (1260, 1360)], 65)
ink([(1170, 1240), (1150, 1325), (1136, 1385), (1165, 1414), (1205, 1420), (1260, 1438)], 19)
# middle joint
solid(51, 56)
patch([(1392, 925), (1476, 925), (1479, 986), (1425, 974), (1398, 952)], 30)
patch([(1477, 925), (1548, 955), (1530, 973), (1479, 986)], 27)
ink([(1392, 938), (1425, 976), (1480, 990), (1545, 966)], 18)
ink([(1473, 920), (1479, 988)], 12)
patch([(1384, 1020), (1404, 1034), (1452, 1044), (1430, 1090), (1390, 1070)], 59)
patch([(1452, 1044), (1500, 1060), (1524, 1090), (1428, 1092)], 65)
ink([(1376, 1012), (1404, 1032), (1452, 1043), (1500, 1060), (1528, 1086)], 18)
# fingertip joint
solid(24, 26)
patch([(1372, 585), (1386, 606), (1440, 618), (1506, 600), (1506, 560)], 17)
patch([(1384, 684), (1440, 678), (1460, 674), (1464, 715), (1386, 715)], 30)
patch([(1461, 674), (1512, 658), (1520, 700), (1464, 715)], 27)
ink([(1376, 600), (1440, 620), (1512, 600)], 18)
ink([(1380, 684), (1440, 678), (1515, 656)], 18)
patch([(1436, 688), (1459, 684), (1462, 750), (1440, 750)], 30)
patch([(1460, 684), (1486, 676), (1488, 750), (1463, 750)], 27)
ink([(1459, 676), (1463, 752)], 12)
# plain finger plate without the slot
parts[parts == 74] = 65
patch([(1255, 1290), (1385, 1125), (1430, 1190), (1335, 1318)], 65)
patch([(1440, 1072), (1212, 1402), (1180, 1380), (1405, 1062)], 59)
patch([(1440, 1072), (1212, 1402), (1275, 1425), (1500, 1105)], 65)
ink([(1440, 1062), (1330, 1206), (1208, 1408)], 13)


def hull(k, *also):
  """Joins the parts into k, filled out to their convex hull where nothing else is."""
  m = np.isin(parts, [k, *also]).astype('uint8')
  p = cv2.convexHull(cv2.findNonZero(m))
  h = np.zeros_like(m)
  cv2.fillPoly(h, [p], 1)
  h = (h > 0) & np.isin(parts, [0, k, *also])
  flat.append(h)
  parts[h] = k


# thumb joints end in a last rib
hull(36, 39)
patch([(884, 722), (888, 746), (900, 772), (922, 790), (950, 796), (965, 750)], 19)
patch([(795, 800), (835, 818), (868, 838), (886, 866), (870, 890), (800, 860)], 32)
ink([(882, 735), (894, 766), (921, 790), (956, 799)], 17)
ink([(818, 808), (845, 820), (870, 838), (884, 862)], 17)
ink([(896, 860), (866, 896)], 12)
hull(68, 70)
hull(41, 45)
# wrist: the inner ring becomes its own part
ink([(128, 1540), (84, 1575), (70, 1620), (84, 1700), (112, 1778)], 13)
lab, n = nd.label(parts == 112)
a, b = [lab[y + OFFSET[1], x + OFFSET[0]] for x, y in ((52, 1620), (130, 1630))]
assert a and b and (a != b)
parts[lab == b] = 201
# inside of the hand: one palm from thumb to index, one finger behind the pencil
# fmt: off
old = [67, 89, 73, 77, 101, 115, 116, 118, 120, 121, 97, 20, 22, 31, 40, 41, 45, 46, 48, 50, 72, 76, 79, 38, 47, 42]
# fmt: on
parts[np.isin(parts, old)] = 0
# plates run on under the pencil
pen = SOURCE == 13
S0 = parts.copy()
for y in np.where(pen.any(1))[0]:
  xs = np.where(pen[y])[0]
  a, b = (xs[0] - 34, xs[-1] + 34)
  v = y - OFFSET[1]
  sl = next(
    (
      q
      for t, q in (
        (330, 0.95),
        (640, 0),
        (1000, 0),
        (1200, -0.15),
        (1345, 0.5),
        (1680, -0.36),
        (1870, 0.12),
        (9999, -0.36),
      )
      if v < t
    )
  )
  sr = -0.4 if v > 1500 else 0
  if S0[y, a - 4] not in (19, 17, 13, 16):
    for x in range(a - 3, xs[0] + 20):
      parts[y, x] = S0[int(round(y - sl * (x - a + 4))), a - 4]
  if S0[y, b + 4] not in (19, 17, 13):
    for x in range(xs[-1] - 20, b + 3):
      parts[y, x] = S0[int(round(y - sr * (x - b - 4))), b + 4]
  for c in (slice(a - 3, xs[0] + 20), slice(xs[-1] - 20, b + 3)):
    under[y, c] = True
# the top back finger runs on behind the pencil
m = np.zeros(parts.shape, 'uint8')
cv2.fillPoly(m, [to_parts([(1120, 300), (1182, 318), (1330, 451), (1250, 470), (1160, 410)])], 1)
parts[(m > 0) & np.isin(parts, [0, 13])] = 16
flat.append((m > 0) & (parts == 16))


def from_canvas(P):
  """Canvas coordinates on the robot hand to hand-read ones; the inverse of robot_to_canvas."""
  a, b, A, B = [complex(*v) for v in ((857, 1000), (998, 650), (1455.5, 1584), (1649, 1056))]
  k = (B - A) / (b - a)
  o = []
  for x, y in P:
    w = (complex(x, y) - A) / k + a
    o.append((w.real * 3 - OFFSET[0], w.imag * 3 - OFFSET[1]))
  return o


# small clean-ups, read straight off the finished drawing (canvas coordinates)
# stray tick in the index plate
patch(from_canvas([(1738, 1140), (1764, 1140), (1772, 1206), (1762, 1207), (1742, 1190)]), 30)
# one clean seam
ink(from_canvas([(1772, 1254), (1735, 1313), (1700, 1370), (1664, 1434)]), 15)
# last joint is one band
hull(23, 24, 25)
ink(from_canvas([(1791, 1030), (1796, 1050)]), 12)
ink(from_canvas([(1212, 1609), (1252, 1600), (1292, 1608), (1340, 1621), (1398, 1631)]), 15)
ink(from_canvas([(1766, 1066), (1800, 1054), (1832, 1040)]), 24)
ink(from_canvas([(1120, 1662), (1165, 1637), (1214, 1609), (1236, 1602)]), 17)
b = [int(v) for v in from_canvas([(1664, 1557)])[0]]
b = parts[b[1] + OFFSET[1], b[0] + OFFSET[0]]
assert b
m = np.zeros(parts.shape, 'uint8')
cv2.fillPoly(m, [to_parts(from_canvas([(1652, 1536), (1690, 1536), (1690, 1585), (1652, 1585)]))], 1)
parts[(m > 0) & (parts == b)] = 0
q = [int(v) for v in from_canvas([(1636, 1553)])[0]]
patch(
  from_canvas([(1630, 1549), (1662, 1541), (1677, 1560), (1666, 1567), (1650, 1556), (1636, 1561)]),
  parts[q[1] + OFFSET[1], q[0] + OFFSET[0]],
)
# skin runs right up to the pen, so its left line is as thin as the right one
D = math.dist((239, 1366), (690, 143))
ux, uy = (451 / D, -1223 / D)


def from_hand(x, y):
  """Canvas coordinates on the human hand to the parts map; the inverse of hand_to_canvas."""
  return ((x + 62) / 1.73 * 3, (y + 25) / 1.66 * 3)


S1 = parts.copy()
for yy in range(int(from_hand(0, 330)[1]), int(from_hand(0, 1050)[1])):
  y = yy / 3 * 1.66 - 25

  def ex(o):
    """x where the offset from the pen's axis is o"""
    return int(from_hand(239 + (o - (y - 1366) * ux) / -uy, 0)[0])

  a, b = (ex(-54), ex(-42))
  k = S1[yy, a]
  if k in (4, 6, 11, 14, 15, 37):
    w = S1[yy, a:b]
    parts[yy, a:b] = np.where(w == 0, k, w)


def hand_points(P):
  return np.array([from_hand(*p) for p in P], np.int32)


# the line between the two back fingers runs smoothly into the pen
yy, xx = np.mgrid[: parts.shape[0], : parts.shape[1]]
off = (xx / 3 * 1.73 - 62 - 239) * -uy + (yy / 3 * 1.66 - 25 - 1366) * ux
for k, Q in (
  (15, [(330, 850), (351, 850), (349, 880), (349, 915), (352, 945), (330, 960)]),
  (15, [(289, 1030), (335, 1030), (312, 1060), (299, 1084), (295, 1062)]),
  (14, [(357, 850), (388, 850), (374, 880), (357, 926), (355, 885)]),
):
  m = np.zeros(parts.shape, 'uint8')
  cv2.fillPoly(m, [hand_points(Q)], 1)
  parts[(m > 0) & (off < -42) & np.isin(parts, [0, 14, 15])] = k
cv2.polylines(
  parts,
  [
    np.array(
      [from_hand(*p) for p in spline([(355.5, 846), (353.8, 868), (353, 890), (353.2, 910), (355, 936)])],
      np.int32,
    )
  ],
  False,
  0,
  18,
)
# the see-through opening: what no part of the hand covers
cover = (parts > 0) | pen
for S in behind.SOLID:
  m = np.zeros(parts.shape, 'uint8')
  cv2.fillPoly(m, [to_parts(from_canvas(S))], 1)
  cover |= m > 0
free = cv2.distanceTransform((~cover).astype('uint8'), cv2.DIST_L2, 5) > 20
lab, n = nd.label(free)
sx, sy = from_canvas([behind.SEED])[0]
s = lab[int(sy + OFFSET[1]), int(sx + OFFSET[0])]
assert s
parts[lab == s] = 42


def tones(k, kind):
  """Part k's mask, which of its few flat tones each pixel gets, and where the mask starts."""
  m = parts == k
  ys, xs = np.where(m)
  y0, y1, x0, x1 = (ys.min() - 4, ys.max() + 5, xs.min() - 4, xs.max() + 5)
  m = m[y0:y1, x0:x1]
  b = picture[y0:y1, x0:x1]
  d = cv2.distanceTransform(m.astype('uint8'), cv2.DIST_L2, 5)
  core = d > min(6, d.max() * 0.5)
  ed = np.zeros_like(m)
  for e in flat:
    ed |= cv2.dilate(e[y0:y1, x0:x1].astype('uint8'), np.ones((13, 13), 'uint8')) > 0
  if (core & ~ed).any():
    core &= ~ed
  g = cv2.GaussianBlur(b, (0, 0), 2).astype(float)
  I = nd.distance_transform_edt(~core, return_distances=False, return_indices=True)
  g = g[I[0], I[1]]
  g = cv2.GaussianBlur(g, (0, 0), 9 if kind == 'skin' else 5)
  T = (164, 192) if kind == 'skin' else (138, 186, 228)
  # simplified joints: one soft edge, nothing else
  if kind == 'flat':
    u = np.zeros_like(m)
    u[16:, 24:] = m[:-16, :-24]
    return (m, np.where(u, 1, 0), (x0, y0))
  if kind in 'dvw':
    q = float(np.median(g[m]))
    T = (q - 28, q + 28)
  return (m, np.digitize(g, T), (x0, y0))


def rings(m, off, tf, sig=3.2, eps=0.22, amin=60):
  """A mask's smoothed outlines as SVG path data, mapped onto the canvas by tf."""
  m = np.pad(m.astype('uint8'), 3)
  C, _ = cv2.findContours(m, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
  o = ''
  for c in C:
    if cv2.contourArea(c) < amin:
      continue
    p = c[:, 0].astype(float)
    p = nd.gaussian_filter1d(p, min(sig, len(p) / 12), axis=0, mode='wrap')
    q = tf((p[:, 0] - 3 + off[0] + 0.5) / SCALE, (p[:, 1] - 3 + off[1] + 0.5) / SCALE)
    q = np.stack(q, 1).astype('f4')
    q = cv2.approxPolyDP(q[:, None], eps, True)[:, 0]
    o += 'M' + 'L'.join(('%.1f %.1f' % tuple(v) for v in q)) + 'Z'
  return o


def outline(ks, r, tf, fill=False, hole=None, grow=0):
  """The black shape behind a group: regions grown by the outline width."""
  m = np.isin(parts, ks).astype('uint8')
  d = cv2.distanceTransform(1 - m, cv2.DIST_L2, 5) < r * SCALE
  if fill:
    d = nd.binary_fill_holes(d)
  if hole:
    d = d & ~(
      (
        cv2.dilate(
          (parts == hole).astype('uint8'), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (grow, grow))
        )
        if grow
        else parts == hole
      )
      > 0
    )
  return rings(d, (0, 0), tf, sig=5)


def sim(a, b, A, B):
  """Similarity transform a->A, b->B."""
  a, b, A, B = [complex(*v) for v in (a, b, A, B)]
  k = (B - A) / (b - a)
  return lambda x, y: (lambda w: (w.real, w.imag))(A + k * (x + 1j * y - a))


robot_to_canvas = sim((857, 1000), (998, 650), (1455.5, 1584), (1649, 1056))


def hand_to_canvas(x, y):
  return (1.73 * x - 62, 1.66 * y - 25)


TONES = {
  'skin': ['skinS', 'skin', 'skinL'],
  'm': ['mD', 'mS', 'm', 'mL'],
  'd': ['mD', 'mS', 'm'],
  'v': ['vS', 'v', 'vL'],
  'w': ['v', 'v', 'v'],
  'flat': ['vS', 'v'],
}


def region(A, k, kind, tf):
  """Draws one part in its flat tones."""
  # hull() and solid() merge some parts into a neighbour
  if not (parts == k).any():
    return
  m, t, off = tones(k, kind)
  p = TONES[kind]
  c = np.bincount(t[m], minlength=len(p))
  base = int(c.argmax())
  out = '<path fill-rule="evenodd" d="%s" fill="%s"/>'
  d = rings(m, off, tf)
  A.b.append(out % (d, A.c[p[base]]))
  A.d.append('<clipPath id="r%d"><path clip-rule="evenodd" d="%s"/></clipPath>' % (k, d))
  g = ''
  for i in range(len(p)):
    if i == base or p[i] == p[base]:
      continue
    w = t >= i if i > base else t <= i
    w = cv2.morphologyEx(
      w.astype('uint8'), cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (17, 17))
    )
    w = cv2.copyMakeBorder(w.astype('uint8'), 9, 9, 9, 9, cv2.BORDER_REPLICATE)
    e = rings(w, (off[0] - 9, off[1] - 9), tf, sig=7, amin=900)
    if e:
      g += out % (e, A.c[p[i]])
  if g:
    A.b.append('<g clip-path="url(#r%d)">%s</g>' % (k, g))


def group(A, ks, tf, r, sil=True, fill=False, hole=None, grow=25):
  """Draws parts over their black shape. `grow` keeps the heavy outer outline out of an opening."""
  d = outline(list(ks), r, tf, fill, hole)
  A.b.append('<path d="%s" fill="%s"/>' % (d, A.c['ink']))
  if sil:
    A.s.append(outline(list(ks), r, tf, fill, hole, grow))
  for k, kind in ks.items():
    region(A, k, kind, tf)


def stylus_fill(P):
  """The pen's own colours, kept inside its outline and off the fingers."""
  m = cv2.distanceTransform(1 - np.isin(parts, [5, 3, 53]).astype('uint8'), cv2.DIST_L2, 5) < 4
  m[60 * SCALE : 205 * SCALE, 330 * SCALE : 480 * SCALE] = 1
  m[757 * SCALE : 900 * SCALE, 120 * SCALE : 285 * SCALE] = 1
  q = np.zeros(parts.shape, 'uint8')
  cv2.fillPoly(q, [np.array([((x + 62) / 1.73 * SCALE, (y + 25) / 1.66 * SCALE) for x, y in P], np.int32)], 1)
  return rings(m & (cv2.distanceTransform(q, cv2.DIST_L2, 5) > 11.5), (0, 0), hand_to_canvas)


def stylus_clip():
  """Where the stylus shows: its own strip, plus free ends."""
  m = cv2.distanceTransform(1 - np.isin(parts, [5, 3, 53]).astype('uint8'), cv2.DIST_L2, 5) < 4
  m[60 * SCALE : 192 * SCALE, 330 * SCALE : 480 * SCALE] = 1
  m[757 * SCALE : 900 * SCALE, 120 * SCALE : 285 * SCALE] = 1
  return rings(m, (0, 0), hand_to_canvas)
