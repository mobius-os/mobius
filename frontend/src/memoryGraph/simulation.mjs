// Force-directed layout for the Memory graph. Pure (no DOM, no React) so it
// can run synchronously in tests, step-by-step inside the renderer's
// animation frame, and warm-start from cached positions.
//
// Forces, applied each tick in this order:
//   1. many-body repulsion: Barnes–Hut quadtree, O(n log n), so every node
//      sees every other node instead of a sampled subset;
//   2. links: spring toward a rest length, scaled by 1/min(degree) like d3 so
//      hubs do not dominate. Links inside a topic are short and firm; links
//      across topics are long and soft, which is what lets topics separate;
//   3. cluster cohesion: each note is drawn toward the live centroid of its
//      topic (its primary map of content), so members attract each other;
//   4. cluster separation: whole topics push apart when their discs overlap;
//   5. weak centering, then collision so circles never overlap.

const ALPHA_MIN = 0.002;
const ALPHA_DECAY = 1 - Math.pow(ALPHA_MIN, 1 / 260);
const VELOCITY_DECAY = 0.42;
const THETA2 = 0.81; // Barnes–Hut opening angle (0.9) squared
const UNFILED = '\u0000unfiled';

export const LAYOUT_PROFILES = {
  global: {
    charge: -46,
    hubCharge: 3.2,
    distanceMax: 520,
    intraDistance: 18,
    crossDistance: 120,
    hubDistance: 34,
    intraStrength: 1,
    crossStrength: 0.12,
    cohesion: 0.14,
    separationGap: 64,
    separation: 0.5,
    center: 0.012,
    collidePadding: 2.2,
  },
  local: {
    charge: -120,
    hubCharge: 1.6,
    distanceMax: 400,
    intraDistance: 46,
    crossDistance: 64,
    hubDistance: 52,
    intraStrength: 0.8,
    crossStrength: 0.5,
    cohesion: 0.015,
    separationGap: 0,
    separation: 0,
    center: 0.04,
    collidePadding: 6,
  },
};

export function clusterKeyOf(node) {
  if (!node) return UNFILED;
  if (node.type === 'moc') return String(node.id);
  if (Array.isArray(node.mocs) && node.mocs.length) return String(node.mocs[0]);
  return UNFILED;
}

export function hashString(value) {
  const text = String(value);
  let h = 2166136261;
  for (let i = 0; i < text.length; i += 1) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

// Stable identity of a graph's shape: node ids, their topics, and links. Two
// published revisions with the same signature lay out identically, so a
// cached layout can be reused without running the simulation at all.
export function graphSignature(nodes = [], links = []) {
  const parts = nodes
    .map((node) => `${node.id}|${clusterKeyOf(node)}`)
    .sort();
  const edges = links
    .map((link) => {
      const a = String(link.sourceId ?? link.source?.id ?? link.source);
      const b = String(link.targetId ?? link.target?.id ?? link.target);
      return a < b ? `${a}>${b}` : `${b}>${a}`;
    })
    .sort();
  const text = `${parts.join(',')}#${edges.join(',')}`;
  return `${nodes.length}.${links.length}.${hashString(text).toString(36)}.${hashString(`${text}~`).toString(36)}`;
}

/**
 * Create a simulation over `nodes` (mutated in place: x, y, vx, vy, fx, fy)
 * and `links` ({ sourceId, targetId, kind }).
 *
 * opts.mode       'global' | 'local'
 * opts.radius     (node) => radius in layout units
 * opts.cached     Map(id -> {x, y}) of previously settled positions
 */
export function createSimulation(nodes, links, opts = {}) {
  const mode = opts.mode === 'local' ? 'local' : 'global';
  const P = LAYOUT_PROFILES[mode];
  const n = nodes.length;
  const radiusOf = typeof opts.radius === 'function' ? opts.radius : () => 5;
  const radii = new Float64Array(n);
  const index = new Map();
  for (let i = 0; i < n; i += 1) {
    index.set(nodes[i].id, i);
    const r = Number(radiusOf(nodes[i]));
    radii[i] = Number.isFinite(r) ? r : 5;
  }

  // Clusters
  const clusterOf = new Int32Array(n);
  const clusterKeys = [];
  const clusterIndex = new Map();
  for (let i = 0; i < n; i += 1) {
    let key = clusterKeyOf(nodes[i]);
    // A topic whose map-of-content note is absent still groups its members.
    if (!clusterIndex.has(key)) {
      clusterIndex.set(key, clusterKeys.length);
      clusterKeys.push(key);
    }
    clusterOf[i] = clusterIndex.get(key);
  }
  const clusterCount = clusterKeys.length;
  const clusterSize = new Float64Array(clusterCount);
  for (let i = 0; i < n; i += 1) clusterSize[clusterOf[i]] += 1;

  // Links with d3-style degree normalisation.
  const degree = new Float64Array(n);
  const L = [];
  for (const link of links) {
    const s = index.get(link.sourceId);
    const t = index.get(link.targetId);
    if (s == null || t == null || s === t) continue;
    degree[s] += 1;
    degree[t] += 1;
    L.push({ s, t, kind: link.kind });
  }
  const linkS = new Int32Array(L.length);
  const linkT = new Int32Array(L.length);
  const linkDist = new Float64Array(L.length);
  const linkStrength = new Float64Array(L.length);
  const linkBias = new Float64Array(L.length);
  for (let k = 0; k < L.length; k += 1) {
    const { s, t, kind } = L[k];
    linkS[k] = s;
    linkT[k] = t;
    const same = clusterOf[s] === clusterOf[t];
    const toHub = nodes[s].type === 'moc' || nodes[t].type === 'moc';
    const base = 1 / Math.max(1, Math.min(degree[s], degree[t]));
    const rest = radii[s] + radii[t];
    if (same) {
      linkDist[k] = rest + (toHub || kind === 'moc' ? P.hubDistance : P.intraDistance);
      linkStrength[k] = base * P.intraStrength;
    } else {
      linkDist[k] = rest + P.crossDistance;
      linkStrength[k] = base * P.crossStrength;
    }
    linkBias[k] = degree[s] / (degree[s] + degree[t]);
  }

  // Seed positions: cached where available, otherwise each topic gets a
  // home on a sunflower spiral and its members spiral around that home, so the
  // very first frame already reads as separate groups rather than a hairball.
  const cached = opts.cached instanceof Map ? opts.cached : null;
  const seededHome = new Float64Array(clusterCount * 2);
  {
    const order = clusterKeys
      .map((key, c) => ({ c, size: clusterSize[c], key }))
      .sort((a, b) => b.size - a.size || (a.key < b.key ? -1 : 1));
    const spacing = mode === 'local' ? 0 : 26 * Math.sqrt(Math.max(1, n / Math.max(1, clusterCount)));
    order.forEach(({ c }, rank) => {
      const angle = rank * 2.399963229728653; // golden angle
      const dist = spacing * Math.sqrt(rank + (rank ? 0.6 : 0)) * 1.6;
      seededHome[c * 2] = Math.cos(angle) * dist;
      seededHome[c * 2 + 1] = Math.sin(angle) * dist;
    });
  }
  let missing = 0;
  {
    // Centroid of cached members per cluster, for placing new notes.
    const cachedSum = new Float64Array(clusterCount * 3);
    if (cached) {
      for (let i = 0; i < n; i += 1) {
        const p = cached.get(nodes[i].id);
        if (!p) continue;
        const c = clusterOf[i];
        cachedSum[c * 3] += p.x;
        cachedSum[c * 3 + 1] += p.y;
        cachedSum[c * 3 + 2] += 1;
      }
    }
    const placed = new Float64Array(clusterCount);
    for (let i = 0; i < n; i += 1) {
      const node = nodes[i];
      const c = clusterOf[i];
      const p = cached?.get(node.id);
      node.vx = 0;
      node.vy = 0;
      node.fx = null;
      node.fy = null;
      if (p && Number.isFinite(p.x) && Number.isFinite(p.y)) {
        node.x = p.x;
        node.y = p.y;
        continue;
      }
      missing += 1;
      const hasCached = cachedSum[c * 3 + 2] > 0;
      const hx = hasCached ? cachedSum[c * 3] / cachedSum[c * 3 + 2] : seededHome[c * 2];
      const hy = hasCached ? cachedSum[c * 3 + 1] / cachedSum[c * 3 + 2] : seededHome[c * 2 + 1];
      const k = placed[c]++;
      const jitter = (hashString(node.id) % 1000) / 1000;
      const angle = k * 2.399963229728653 + jitter;
      const dist = (mode === 'local' ? 16 : 9) * Math.sqrt(k + 0.5 + jitter);
      node.x = hx + Math.cos(angle) * dist;
      node.y = hy + Math.sin(angle) * dist;
    }
  }

  const sim = {
    nodes,
    mode,
    radii,
    clusterOf,
    clusterKeys,
    alpha: missing === 0 && n > 0 ? 0 : missing < n ? Math.min(1, 0.25 + 0.75 * (missing / Math.max(1, n))) : 1,
    alphaTarget: 0,
    ticks: 0,
    tick,
    run,
    reheat(value = 0.3) { sim.alpha = Math.max(sim.alpha, value); },
    get settled() { return sim.alpha < ALPHA_MIN && sim.alphaTarget === 0; },
    positions,
  };

  const cx = new Float64Array(clusterCount);
  const cy = new Float64Array(clusterCount);
  const cr = new Float64Array(clusterCount);
  const charge = new Float64Array(n);
  for (let i = 0; i < n; i += 1) {
    charge[i] = P.charge * (nodes[i].type === 'moc' ? P.hubCharge : 1) * (0.7 + radii[i] / 16);
  }

  function tick(count = 1) {
    for (let step = 0; step < count; step += 1) {
      if (sim.alpha < ALPHA_MIN && sim.alphaTarget === 0) return sim;
      sim.alpha += (sim.alphaTarget - sim.alpha) * ALPHA_DECAY;
      const alpha = sim.alpha;
      applyManyBody(alpha);
      applyLinks(alpha);
      applyClusters(alpha);
      for (let i = 0; i < n; i += 1) {
        const node = nodes[i];
        node.vx -= node.x * P.center * alpha;
        node.vy -= node.y * P.center * alpha;
      }
      for (let i = 0; i < n; i += 1) {
        const node = nodes[i];
        if (node.fx != null) { node.x = node.fx; node.vx = 0; } else {
          node.vx *= 1 - VELOCITY_DECAY;
          node.x += node.vx;
        }
        if (node.fy != null) { node.y = node.fy; node.vy = 0; } else {
          node.vy *= 1 - VELOCITY_DECAY;
          node.y += node.vy;
        }
      }
      applyCollide();
      sim.ticks += 1;
    }
    return sim;
  }

  function run(maxTicks = 400) {
    let i = 0;
    while (i < maxTicks && !sim.settled) { tick(1); i += 1; }
    return sim;
  }

  function positions() {
    const out = new Map();
    for (const node of nodes) out.set(node.id, { x: node.x, y: node.y });
    return out;
  }

  // ---- forces ---------------------------------------------------------

  function applyManyBody(alpha) {
    if (n < 2) return;
    const tree = buildQuadtree();
    const dmax2 = P.distanceMax * P.distanceMax;
    for (let i = 0; i < n; i += 1) {
      const node = nodes[i];
      const stack = [tree];
      while (stack.length) {
        const q = stack.pop();
        if (!q.count) continue;
        let dx = q.cx - node.x;
        let dy = q.cy - node.y;
        const w = q.size;
        let l = dx * dx + dy * dy;
        if (!q.leaf && (w * w) / THETA2 >= l) {
          for (const child of q.kids) if (child) stack.push(child);
          continue;
        }
        if (q.leaf) {
          // Exact pairs inside a leaf (usually one point).
          for (const j of q.points) {
            if (j === i) continue;
            let ex = nodes[j].x - node.x;
            let ey = nodes[j].y - node.y;
            let el = ex * ex + ey * ey;
            if (el >= dmax2) continue;
            if (el === 0) {
              const a = ((hashString(`${i}:${j}`) % 6283) / 1000);
              ex = Math.cos(a) * 1e-3; ey = Math.sin(a) * 1e-3; el = 1e-6;
            }
            if (el < 1) el = Math.sqrt(el);
            const f = charge[j] * alpha / el;
            node.vx += ex * f;
            node.vy += ey * f;
          }
          continue;
        }
        if (l >= dmax2) continue;
        if (l < 1) l = Math.sqrt(l);
        const f = q.charge * alpha / l;
        node.vx += dx * f;
        node.vy += dy * f;
      }
    }
  }

  function buildQuadtree() {
    let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity;
    for (const node of nodes) {
      if (node.x < x0) x0 = node.x;
      if (node.y < y0) y0 = node.y;
      if (node.x > x1) x1 = node.x;
      if (node.y > y1) y1 = node.y;
    }
    const size = Math.max(x1 - x0, y1 - y0, 1) + 1;
    const root = makeQuad(x0, y0, size);
    for (let i = 0; i < n; i += 1) insertQuad(root, i, 0);
    accumulate(root);
    return root;
  }

  function makeQuad(x, y, size) {
    return { x, y, size, leaf: true, points: [], kids: null, count: 0, charge: 0, cx: 0, cy: 0 };
  }

  function insertQuad(q, i, depth) {
    if (q.leaf) {
      if (q.points.length < 1 || depth > 24) { q.points.push(i); return; }
      q.leaf = false;
      q.kids = [null, null, null, null];
      const existing = q.points;
      q.points = null;
      for (const j of existing) insertQuad(q, j, depth);
    }
    const half = q.size / 2;
    const node = nodes[i];
    const right = node.x >= q.x + half ? 1 : 0;
    const bottom = node.y >= q.y + half ? 1 : 0;
    const slot = right + bottom * 2;
    if (!q.kids[slot]) q.kids[slot] = makeQuad(q.x + right * half, q.y + bottom * half, half);
    insertQuad(q.kids[slot], i, depth + 1);
  }

  function accumulate(q) {
    let total = 0; let sx = 0; let sy = 0; let count = 0;
    if (q.leaf) {
      for (const j of q.points) {
        const c = Math.abs(charge[j]);
        total += c; sx += nodes[j].x * c; sy += nodes[j].y * c; count += 1;
      }
    } else {
      for (const child of q.kids) {
        if (!child) continue;
        accumulate(child);
        const c = Math.abs(child.charge);
        total += c; sx += child.cx * c; sy += child.cy * c; count += child.count;
      }
    }
    q.count = count;
    q.charge = -total;
    q.cx = total ? sx / total : q.x + q.size / 2;
    q.cy = total ? sy / total : q.y + q.size / 2;
  }

  function applyLinks(alpha) {
    for (let k = 0; k < linkS.length; k += 1) {
      const s = nodes[linkS[k]];
      const t = nodes[linkT[k]];
      let dx = t.x + t.vx - s.x - s.vx;
      let dy = t.y + t.vy - s.y - s.vy;
      let l = Math.sqrt(dx * dx + dy * dy) || 1e-3;
      l = (l - linkDist[k]) / l * alpha * linkStrength[k];
      dx *= l; dy *= l;
      const b = linkBias[k];
      t.vx -= dx * b; t.vy -= dy * b;
      s.vx += dx * (1 - b); s.vy += dy * (1 - b);
    }
  }

  function applyClusters(alpha) {
    if (clusterCount < 1) return;
    cx.fill(0); cy.fill(0); cr.fill(0);
    for (let i = 0; i < n; i += 1) {
      cx[clusterOf[i]] += nodes[i].x;
      cy[clusterOf[i]] += nodes[i].y;
    }
    for (let c = 0; c < clusterCount; c += 1) {
      cx[c] /= clusterSize[c] || 1;
      cy[c] /= clusterSize[c] || 1;
    }
    if (P.cohesion > 0) {
      for (let i = 0; i < n; i += 1) {
        const c = clusterOf[i];
        if (clusterSize[c] < 2) continue;
        const node = nodes[i];
        node.vx += (cx[c] - node.x) * P.cohesion * alpha;
        node.vy += (cy[c] - node.y) * P.cohesion * alpha;
      }
    }
    if (P.separation <= 0 || clusterCount < 2) return;
    // Disc radius: area-based estimate, so it does not depend on stragglers.
    for (let i = 0; i < n; i += 1) {
      const r = radii[i] + P.collidePadding;
      cr[clusterOf[i]] += r * r * 2.2;
    }
    for (let c = 0; c < clusterCount; c += 1) cr[c] = Math.sqrt(cr[c]);
    const shift = new Float64Array(clusterCount * 2);
    for (let a = 0; a < clusterCount; a += 1) {
      for (let b = a + 1; b < clusterCount; b += 1) {
        let dx = cx[b] - cx[a];
        let dy = cy[b] - cy[a];
        let d = Math.sqrt(dx * dx + dy * dy);
        const want = cr[a] + cr[b] + P.separationGap;
        if (d >= want) continue;
        if (d < 1e-3) {
          const ang = (hashString(`${clusterKeys[a]}~${clusterKeys[b]}`) % 6283) / 1000;
          dx = Math.cos(ang); dy = Math.sin(ang); d = 1;
        }
        const push = (want - d) / d * P.separation * alpha;
        const wa = clusterSize[b] / (clusterSize[a] + clusterSize[b]);
        shift[a * 2] -= dx * push * wa;
        shift[a * 2 + 1] -= dy * push * wa;
        shift[b * 2] += dx * push * (1 - wa);
        shift[b * 2 + 1] += dy * push * (1 - wa);
      }
    }
    for (let i = 0; i < n; i += 1) {
      const c = clusterOf[i];
      nodes[i].vx += shift[c * 2] * 0.5;
      nodes[i].vy += shift[c * 2 + 1] * 0.5;
    }
  }

  function applyCollide() {
    let maxR = 1;
    for (let i = 0; i < n; i += 1) maxR = Math.max(maxR, radii[i]);
    const cell = (maxR + P.collidePadding) * 2;
    const grid = new Map();
    for (let i = 0; i < n; i += 1) {
      const node = nodes[i];
      const gx = Math.floor(node.x / cell);
      const gy = Math.floor(node.y / cell);
      for (let ox = -1; ox <= 1; ox += 1) {
        for (let oy = -1; oy <= 1; oy += 1) {
          const bucket = grid.get((gx + ox) * 73856093 ^ (gy + oy) * 19349663);
          if (!bucket) continue;
          for (const j of bucket) {
            const other = nodes[j];
            let dx = node.x - other.x;
            let dy = node.y - other.y;
            const min = radii[i] + radii[j] + P.collidePadding;
            let d2 = dx * dx + dy * dy;
            if (d2 >= min * min) continue;
            if (d2 < 1e-6) {
              const a = (hashString(`${node.id}#${other.id}`) % 6283) / 1000;
              dx = Math.cos(a) * 1e-2; dy = Math.sin(a) * 1e-2; d2 = 1e-4;
            }
            const d = Math.sqrt(d2);
            const push = (min - d) / d * 0.5 * 0.7;
            const ri = radii[j] * radii[j];
            const rj = radii[i] * radii[i];
            const wi = ri / (ri + rj);
            if (node.fx == null) { node.x += dx * push * wi; node.y += dy * push * wi; }
            if (other.fx == null) { other.x -= dx * push * (1 - wi); other.y -= dy * push * (1 - wi); }
          }
        }
      }
      const key = gx * 73856093 ^ gy * 19349663;
      const bucket = grid.get(key);
      if (bucket) bucket.push(i); else grid.set(key, [i]);
    }
  }

  return sim;
}
