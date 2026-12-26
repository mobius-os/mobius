"""Bends the back of the human hand gently onto the ring; everything further in stays where it was traced."""

import numpy as np
from scipy.interpolate import PchipInterpolator
from scipy.ndimage import gaussian_filter1d

import hands

# how far the hand moves onto the ring: 0 = as traced, 1 = all the way
BEND = 0.4
C0 = 1000.0
W = 330
PEN = np.array([451, -1223]) / np.hypot(451, 1223)
# black line outside the skin
RIMW = 24
AIM = [
  (174, None),
  (182, None),
  (192, 892),
  (204, 890),
  (214, 890),
  (224, 881),
  (234, 868),
  (244, 857),
  (254, 850),
  (264, 846),
  (272, 845),
  (280, None),
  (290, None),
]


def _edge():
  m = np.isin(hands.parts, [11, 14, 15, 6, 37, 4])
  ys, xs = np.where(m)
  x, y = hands.hand_to_canvas((xs + 0.5) / hands.SCALE, (ys + 0.5) / hands.SCALE)
  x = x - C0
  y = y - C0
  a = np.degrees(np.arctan2(y, x)) % 360
  r = np.hypot(x, y)
  b = (a * 2).astype(int)
  e = np.zeros(720)
  np.maximum.at(e, b, r)
  t = np.arange(720) / 2 + 0.25
  off = (e * np.cos(np.radians(t)) + C0 - 239) * -PEN[1] + (e * np.sin(np.radians(t)) + C0 - 1366) * PEN[0]
  ok = (e > 0) & ~((np.abs(off) < 75) & (t > 225) & (t < 260))
  return (t, np.interp(t, t[ok], e[ok]))


t, E = _edge()
E = gaussian_filter1d(E, 1.5)


def at(q):
  return float(np.interp(q, t, E))


D = np.interp(t, [q for q, _ in AIM], [0] * len(AIM))
aim = PchipInterpolator([q for q, _ in AIM], [at(q) if v is None else v - RIMW for q, v in AIM])
k = (t >= 182) & (t <= 280)
D[k] = aim(t[k]) - E[k]
D = gaussian_filter1d(D, 3) * BEND


def hand_to_canvas(x, y):
  x, y = hands.hand_to_canvas(np.asarray(x, float), np.asarray(y, float))
  dx, dy = (x - C0, y - C0)
  r = np.hypot(dx, dy) + 1e-06
  a = np.degrees(np.arctan2(dy, dx)) % 360
  s = np.clip((r - (np.interp(a, t, E) - W)) / W, 0, 1)
  s = s * s * (3 - 2 * s)
  d = np.interp(a, t, D) * s
  ux, uy = (dx / r, dy / r)
  # beside the pen, slide along it
  off = np.abs((x - 239) * -PEN[1] + (y - 1366) * PEN[0])
  near = np.clip((230 - off) / 150, 0, 1) * np.clip((900 - y) / 350, 0, 1)
  near = near * near * (3 - 2 * near)
  vx, vy = (ux * (1 - near) + PEN[0] * near, uy * (1 - near) + PEN[1] * near)
  n = np.maximum(vx * ux + vy * uy, 0.5)
  return (x + vx / n * d, y + vy / n * d)
