"""Smooth shapes and the SVG they are collected in."""

import math

from shapely.geometry import Polygon


def X(x, y):
  """A point where the outline turns sharply; plain (x, y) points are passed smoothly."""
  return (x, y, 1)


def path(P, closed=True):
  """SVG path data for a smooth curve through the points."""
  n = len(P)
  o = 'M%.1f %.1f' % P[0][:2]

  def c(p):
    return len(p) > 2

  for i in range(n if closed else n - 1):
    g = (lambda k: P[k % n]) if closed else lambda k: P[min(max(k, 0), n - 1)]
    p0, p1, p2, p3 = (g(i - 1), g(i), g(i + 1), g(i + 2))
    d = math.dist(p1[:2], p2[:2])

    def tan(a, b):
      L = math.dist(a[:2], b[:2]) or 1
      return ((b[0] - a[0]) / L * d * 0.34, (b[1] - a[1]) / L * d * 0.34)

    t1 = (0, 0) if c(p1) else tan(p0, p2)
    t2 = (0, 0) if c(p2) else tan(p1, p3)
    o += 'C%.1f %.1f %.1f %.1f %.1f %.1f' % (
      p1[0] + t1[0],
      p1[1] + t1[1],
      p2[0] - t2[0],
      p2[1] - t2[1],
      p2[0],
      p2[1],
    )
  return o + ('Z' if closed else '')


def shift(P, dx, dy):
  return [(q[0] + dx, q[1] + dy) + tuple(q[2:]) for q in P]


def ellipse(cx, cy, rx, ry=None, rot=0, n=20):
  ry = ry or rx
  r = math.radians(rot)
  R = []
  for i in range(n):
    a = 2 * math.pi * i / n
    x, y = (rx * math.cos(a), ry * math.sin(a))
    R.append((cx + x * math.cos(r) - y * math.sin(r), cy + x * math.sin(r) + y * math.cos(r)))
  return R


BIG = 'M-500-500H2500V2500H-500Z'
# width of the inner lines
W = 13


def flat(P, n=10):
  """Sample the smooth path as a polygon."""
  m = len(P)
  o = []

  def c(p):
    return len(p) > 2

  for i in range(m):
    p0, p1, p2, p3 = (P[i - 1], P[i], P[(i + 1) % m], P[(i + 2) % m])
    d = math.dist(p1[:2], p2[:2])

    def tan(a, b):
      L = math.dist(a[:2], b[:2]) or 1
      return ((b[0] - a[0]) / L * d * 0.34, (b[1] - a[1]) / L * d * 0.34)

    t1 = (0, 0) if c(p1) else tan(p0, p2)
    t2 = (0, 0) if c(p2) else tan(p1, p3)
    q = [p1[:2], (p1[0] + t1[0], p1[1] + t1[1]), (p2[0] - t2[0], p2[1] - t2[1]), p2[:2]]
    for k in range(n):
      t = k / n
      b = ((1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t**3)
      o.append(tuple((sum((b[j] * q[j][a] for j in range(4))) for a in (0, 1))))
  return o


def soft(P, r):
  """Round every outward corner to radius r (less on slim parts)."""
  p = Polygon(flat(P)).buffer(0)
  while r > 1:
    q = p.buffer(-r, quad_segs=12).buffer(r, quad_segs=12)
    if q.geom_type == 'Polygon' and q.area > 0.972 * p.area:
      return [X(*k) for k in q.simplify(0.25).exterior.coords[:-1]]
    r *= 0.8
  return P


class Art:
  """Collects the drawing: b the body, d its clip paths, s the silhouettes behind it all."""

  rnd = 0

  def __init__(s, c):
    s.c = c
    s.b = []
    s.d = []
    s.s = []

  def clip(s, d):
    s.d.append('<clipPath id="k%d"><path d="%s"/></clipPath>' % (len(s.d), d))
    return 'k%d' % (len(s.d) - 1)

  def fill(s, P, col):
    s.b.append('<path d="%s" fill="%s"/>' % (P if isinstance(P, str) else path(P), col))

  def part(s, P, t='m', hi=9, lo=20, extra=(), w=W, sil=True):
    c = s.c
    base, L, S = {
      'm': (c['m'], c['mL'], c['mS']),
      'd': (c['mS'], c['m'], c['mD']),
      'k': (c['mD'], c['mS'], c['ink']),
      'v': (c['v'], c['vL'], c['vS']),
      's': (c['skin'], c['skinL'], c['skinS']),
      't': (c['skinS'], c['skin'], c['skinD']),
      'c': (c['cloth'], c['cloth'], c['clothS']),
    }[t]
    if s.rnd and t in 'mdkv':
      P = soft(P, s.rnd)
    d = path(P)
    k = s.clip(d)
    s.b.append('<path d="%s" fill="%s"/><g clip-path="url(#%s)">' % (d, base, k))
    for dx, col in ((-lo, S), (hi, L)):
      if dx:
        s.b.append(
          '<path fill-rule="evenodd" d="%s%s" fill="%s"/>' % (BIG, path(shift(P, dx * 0.75, dx)), col)
        )
    for e, col in extra:
      s.b.append('<path d="%s" fill="%s"/>' % (path(e), c[col]))
    s.b.append('</g>')
    if w:
      s.b.append('<path d="%s" fill="none" stroke="%s" stroke-width="%s"/>' % (d, c['ink'], w))
    if sil:
      s.s.append(d)

  def line(s, P, w=W, col='ink'):
    s.b.append('<path d="%s" fill="none" stroke="%s" stroke-width="%s"/>' % (path(P, False), s.c[col], w))

  def brush(s, P, w=W, col='ink', both=True):
    """Inked line that thins at its ends."""
    n = len(P)
    A = []
    B = []
    for i, p in enumerate(P):
      a, b = (P[max(i - 1, 0)], P[min(i + 1, n - 1)])
      L = math.dist(a[:2], b[:2]) or 1
      nx, ny = (-(b[1] - a[1]) / L, (b[0] - a[0]) / L)
      t = i / (n - 1)
      h = w / 2 * (math.sin(math.pi * t) ** 0.7 if both else (1 - t) ** 0.6)
      A.append((p[0] + nx * h, p[1] + ny * h))
      B.append((p[0] - nx * h, p[1] - ny * h))
    A[0] = X(*A[0])
    A[-1] = X(*A[-1])
    s.fill(A + B[::-1][1:-1] if both else A + B[::-1], s.c[col])

  def svg(s, out=11):
    c = s.c
    return (
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2000 2000"><defs>%s</defs><g stroke-linejoin="round" stroke-linecap="round"><g fill="%s" stroke="%s" stroke-width="%s">%s</g>%s</g></svg>'
      % (
        ''.join(s.d),
        c['ink'],
        c['ink'],
        out * 2 + W,
        ''.join(('<path d="%s"/>' % d for d in s.s)),
        ''.join(s.b),
      )
    )


def tool(T, B, H, cone):
  """Returns a mapper: distance along, offset across."""
  L = math.dist(T, B)
  u = ((B[0] - T[0]) / L, (B[1] - T[1]) / L)
  v = (-u[1], u[0])
  return (L, lambda a, b: X(T[0] + u[0] * a + v[0] * b * H, T[1] + u[1] * a + v[1] * b * H))
