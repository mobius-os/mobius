"""Readies the robot hand's parts, and thins the arm out for the small notification symbol."""

import math

import cv2
import numpy as np

import behind
import hands
from shapes import X, ellipse, path

BASE, FLAT = (hands.parts.copy(), list(hands.flat))
GAP = 26
BOLD = 24
PENCIL = hands.SOURCE == 13
# tiny step at the thumb plate's corner
q = np.zeros(BASE.shape, 'uint8')
cv2.fillPoly(
  q, [hands.to_parts(hands.from_canvas([(1466, 1190), (1488, 1157), (1505, 1160), (1490, 1200)]))], 1
)
BASE[(q > 0) & (BASE == 32)] = 0


def merge(k, ks, c=45):
  """Joins neighbouring parts into k, closing the lines between them."""
  L = hands.parts
  m = np.isin(L, ks)
  ys, xs = np.where(m)
  s = np.s_[ys.min() - c : ys.max() + c + 1, xs.min() - c : xs.max() + c + 1]
  m = m[s].astype('uint8')
  free = np.isin(L[s], [0, 42, *ks])
  g = cv2.morphologyEx(m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (c, c)))
  g = (g > 0) & free
  g |= m > 0
  e = np.zeros(L.shape, bool)
  e[s] = g & (m == 0)
  hands.flat.append(e)
  L[s] = np.where(g, k, L[s])


PALM = [
  X(1095, 1515),
  X(1330, 1400),
  X(1388, 1330),
  (1440, 1293),
  (1468, 1281),
  (1500, 1276),
  (1550, 1281),
  (1600, 1293),
  X(1690, 1340),
  X(1690, 1480),
  X(1560, 1580),
  X(1095, 1660),
]
FINGER = [
  X(1545, 1040),
  (1514, 1140),
  (1508, 1215),
  X(1512, 1290),
  X(1600, 1340),
  X(1690, 1400),
  X(1770, 1230),
  X(1770, 975),
  X(1650, 975),
]


def oval(cx, cy, a, b, rot):
  r = math.radians(rot)
  return [
    (
      cx + a * math.cos(t) * math.cos(r) - b * math.sin(t) * math.sin(r),
      cy + a * math.cos(t) * math.sin(r) + b * math.sin(t) * math.cos(r),
    )
    for t in np.linspace(0, 2 * math.pi, 60, endpoint=False)
  ]


JOINTS = {
  29: oval(1455, 1099, 60, 33, 50),
  57: oval(1310, 1284, 78, 48, 32),
  23: oval(1777, 1045, 48, 24, -14),
  51: oval(1808, 1232, 56, 36, 4),
  110: oval(1682, 1468, 76, 56, 35),
}
# ribbed joints of the full drawing
RIBS = (28, 29, 33, 34, 36, 54, 55, 57, 61, 66, 68, 49, 51, 52, 98, 109, 110, 111, 23)


def put(shapes, gap=26):
  """Writes clean shapes into the part map; nearer ones keep a black line around them."""
  for k, P in shapes:
    busy = np.isin(hands.parts, [q for q in ALL if q != k])
    m = np.zeros(hands.parts.shape, 'uint8')
    cv2.fillPoly(m, [hands.to_parts(hands.from_canvas(P))], 1)
    d = cv2.distanceTransform((~busy).astype('uint8'), cv2.DIST_L2, 5)
    g = (m > 0) & (d > gap)
    q, lab, st, _ = cv2.connectedComponentsWithStats(g.astype('uint8'))
    hands.parts[lab == 1 + int(st[1:, 4].argmax())] = k


def prep(thin, ROBOT):
  """Sets the parts map up for a drawing and returns the robot parts it still has."""
  global ALL, opening_rim
  ALL = list(ROBOT)
  hands.parts = BASE.copy()
  hands.flat[:] = FLAT
  R = dict(ROBOT)

  def drop(*q):
    for k in q:
      R.pop(k, 0)

  def join(k, ks, c=45):
    merge(k, ks, c)
    drop(*[q for q in ks if q != k])

  if thin:
    for k in (32, 60, 62, 19):
      merge(k, [k], 35)
    join(113, [113, 108], 61)
    join(65, [59, 65])
    join(27, [27, 30])
    join(60, [60, 62])
    join(134, [134, 119, 132])
    drop(112, 201, 124, 128)
    hands.parts[np.isin(hands.parts, RIBS)] = 0
    drop(*RIBS)
    put(JOINTS.items())
    R.update({k: 'flat' for k in JOINTS})
    hands.parts[np.isin(hands.parts, [k for k in ROBOT if k not in R])] = 0
  # see-through openings: whatever no visible part covers, with the same black edge all the way round
  cover = np.isin(hands.parts, list(R)) | PENCIL
  for S in (PALM, FINGER) if thin else behind.SOLID:
    m = np.zeros(hands.parts.shape, 'uint8')
    cv2.fillPoly(m, [hands.to_parts(hands.from_canvas([q[:2] for q in S]))], 1)
    cover |= m > 0
  hands.parts[hands.parts == 42] = 0
  d = (cv2.distanceTransform((~cover).astype('uint8'), cv2.DIST_L2, 5) > GAP).astype('uint8')
  q, lab, st, _ = cv2.connectedComponentsWithStats(d)
  sx, sy = hands.from_canvas([behind.SEED])[0]
  seed = lab[int(sy + hands.OFFSET[1]), int(sx + hands.OFFSET[0])]
  for i in range(1, q):
    x, y, w, h, a = st[i]
    if i == seed or (
      thin and x > 0 and (y > 0) and (x + w < d.shape[1]) and (y + h < d.shape[0]) and (a > 900)
    ):
      hands.parts[
        cv2.morphologyEx(
          (lab == i).astype('uint8'), cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (27, 27))
        )
        > 0
      ] = 42
  # that opening belongs to the outside of the shape, so it gets the bold outline (BOLD, in canvas units), not the thin inner line
  o = hands.parts == 42

  def dt(m):
    return cv2.distanceTransform((~m).astype('uint8'), cv2.DIST_L2, 5)

  inner = np.zeros(hands.parts.shape, 'uint8')
  for S in (PALM, FINGER) if thin else behind.SOLID:
    cv2.fillPoly(inner, [hands.to_parts(hands.from_canvas([q[:2] for q in S]))], 1)
  far = np.minimum(dt(np.isin(hands.parts, list(R))), dt((inner > 0) | PENCIL) + 13) > BOLD / 0.4972
  h = (
    cv2.morphologyEx(
      (o & far).astype('uint8'), cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
    )
    > 0
  )
  opening_rim = hands.rings(
    (cv2.dilate(o.astype('uint8'), np.ones((45, 45), 'uint8')) > 0) & ~h, (0, 0), hands.robot_to_canvas, sig=5
  )
  hands.parts[o] = 0
  hands.parts[h] = 42
  return R


def back(A):
  """What shows between thumb and index."""

  def B(S, t, **k):
    return A.part(S, t, **{'hi': 0, 'lo': 0, 'sil': False, **k})

  B(FINGER, 'd')
  B(behind.JOINT, 'v')
  # the palm runs into the wrist without a seam
  B(PALM, 'd', w=0)
  A.line(PALM[2:9])


def arm(A):
  """The forearm, thinned out."""
  P = A.part
  A.rnd = 12
  ink = A.c['ink']
  A.fill(
    [
      X(430, 1330),
      X(610, 1310),
      X(650, 1380),
      X(640, 1450),
      X(560, 1500),
      X(530, 1600),
      X(440, 1640),
      X(420, 1500),
    ],
    ink,
  )
  A.s.append(path([X(440, 1330), X(605, 1320), X(640, 1380), X(640, 1440), X(530, 1600), X(440, 1630)]))
  P(
    [X(462, 1372), X(622, 1346), (652, 1396), X(642, 1450), X(524, 1504)],
    'v',
    hi=0,
    lo=0,
    extra=[([X(500, 1425), X(660, 1398), X(660, 1470), X(520, 1520)], 'vS')],
  )
  P(
    [
      X(236, 1366),
      (249, 1402),
      (270, 1440),
      X(300, 1470),
      X(430, 1400),
      X(606, 1310),
      (580, 1222),
      (545, 1160),
      X(508, 1124),
      X(300, 1200),
    ],
    lo=0,
    hi=0,
    extra=[([X(400, 1100), X(424, 1200), (470, 1290), X(500, 1360), X(640, 1330), X(600, 1100)], 'mS')],
  )
  P([(505, 1500), (545, 1500), (538, 1572), (488, 1622), (430, 1622), (430, 1540)], 'k', hi=0, lo=0)
  P(ellipse(414, 1500, 92, 101), 'd', lo=0)
  P(ellipse(380, 1500, 90, 101), 'm', lo=16)
  P(ellipse(380, 1500, 54, 61), 'v', hi=0, lo=0, sil=False)
  fore = [
    X(690, 1424),
    (740, 1420),
    (860, 1442),
    X(956, 1466),
    (912, 1530),
    (890, 1610),
    (890, 1690),
    (910, 1772),
    X(966, 1850),
    (880, 1846),
    (780, 1826),
    (680, 1788),
    (590, 1748),
    (520, 1712),
    X(440, 1656),
    (512, 1640),
    (566, 1592),
    (592, 1522),
    (636, 1480),
  ]
  low = [X(560, 1740), (600, 1640), (720, 1668), (840, 1706), X(960, 1730), X(980, 1880), X(600, 1880)]
  P(fore, lo=0, hi=0, extra=[(low, 'mS')])
  P(ellipse(988, 1656, 102, 194), lo=0, hi=0)
  P(ellipse(1006, 1656, 92, 172), 'k', hi=0, lo=0, sil=False, extra=[(ellipse(1006, 1656, 120, 200), 'ink')])
  P(
    [
      (926, 1600),
      (940, 1546),
      (970, 1514),
      X(1010, 1504),
      X(1130, 1500),
      X(1180, 1752),
      (1126, 1782),
      (1070, 1802),
      (1010, 1796),
      (964, 1752),
      (934, 1690),
    ],
    'd',
    hi=0,
    lo=0,
    extra=[([X(900, 1700), (1000, 1730), X(1200, 1690), X(1200, 1850), X(900, 1850)], 'mD')],
  )
