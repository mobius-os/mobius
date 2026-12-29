export const MIN_ZOOM = 0.22;
export const MAX_ZOOM = 4.6;

export function scaleRendererTransformAt(transform, point, nextScale) {
  const scale = Math.max(0.001, Number(transform?.k) || 1);
  const graphX = (point.x - (Number(transform?.x) || 0)) / scale;
  const graphY = (point.y - (Number(transform?.y) || 0)) / scale;
  return {
    x: point.x - graphX * nextScale,
    y: point.y - graphY * nextScale,
    k: nextScale,
  };
}

export function pinchRendererTransform(startTransform, startCenter, currentCenter, spread) {
  const numericSpread = Number(spread);
  const safeSpread = Number.isFinite(numericSpread)
    ? Math.max(0.001, numericSpread)
    : 1;
  const nextScale = clamp(
    (Number(startTransform?.k) || 1) * safeSpread,
    MIN_ZOOM,
    MAX_ZOOM,
  );
  const anchored = scaleRendererTransformAt(startTransform, startCenter, nextScale);
  return {
    x: anchored.x + currentCenter.x - startCenter.x,
    y: anchored.y + currentCenter.y - startCenter.y,
    k: anchored.k,
  };
}

export function midpoint(first, second) {
  return {
    x: (first.x + second.x) / 2,
    y: (first.y + second.y) / 2,
  };
}

export function pointDistance(first, second) {
  return Math.hypot(second.x - first.x, second.y - first.y);
}

function clamp(value, min, max) {
  return Math.max(min, Math.min(max, value));
}

// How far apart to space topic centres, not the notes within each topic.
// Leave space for the gesture hint and topic picker on tall screens.
export function overviewProjection(nodes, width, height, padding) {
  if (nodes.length < 8 || width <= 0 || height <= 0) return { x: 1, y: 1 };
  let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
  for (const { x, y } of nodes) {
    left = Math.min(left, x);
    right = Math.max(right, x);
    top = Math.min(top, y);
    bottom = Math.max(bottom, y);
  }
  if (right <= left || bottom <= top) return { x: 1, y: 1 };
  const fitX = Math.max(1, width - padding * 2) / (right - left);
  const fitY = Math.max(1, height - Math.max(height > 460 ? 112 : 40, padding * 2)) / (bottom - top);
  const scale = Math.max(MIN_ZOOM, Math.min(fitX, fitY));
  return { x: Math.min(2.5, fitX / scale), y: Math.min(2.5, fitY / scale) };
}

// Translate whole groups. Within a group both axes share one scale, even
// on a very short pane where we have to shrink below the camera zoom floor.
export function topicTransforms(sim, width, height, padding) {
  const { x, y } = overviewProjection(sim.nodes, width, height, padding);
  const k = Math.min(1, x, y);
  const groups = sim.clusterKeys.map(() => ({ x: 0, y: 0, count: 0, k }));
  for (let i = 0; i < sim.nodes.length; i++) {
    const group = groups[sim.clusterOf[i]];
    group.x += sim.nodes[i].x;
    group.y += sim.nodes[i].y;
    group.count++;
  }
  for (const group of groups) {
    group.x *= (x - k) / group.count;
    group.y *= (y - k) / group.count;
  }
  return groups;
}

export function projectNodes({ sim, graph, transforms }) {
  for (let i = 0; i < sim.nodes.length; i++) {
    const { x, y, k } = transforms[sim.clusterOf[i]];
    graph.nodes[i].x = sim.nodes[i].x * k + x;
    graph.nodes[i].y = sim.nodes[i].y * k + y;
  }
}

// Keep a few prominent notes from each topic, even small topics. Reveal
// the others in size order relative to the fitted view, not device pixels.
export function noteDetailLevels(sim, neighbors) {
  const groups = sim.clusterKeys.map(() => []);
  const levels = new Map();
  sim.nodes.forEach((node, i) => {
    if (node.type !== 'moc') groups[sim.clusterOf[i]].push(i);
  });
  const degree = i => neighbors.get(sim.nodes[i].id)?.size || 0;
  for (const members of groups) {
    members.sort((a, b) => sim.radii[b] - sim.radii[a] || degree(b) - degree(a));
    const keep = Math.ceil(1.5 * Math.sqrt(members.length));
    for (let rank = keep; rank < members.length; rank++) {
      const fraction = (rank - keep) / (members.length - keep);
      levels.set(sim.nodes[members[rank]].id, 1.08 + 1.25 * fraction);
    }
  }
  return levels;
}

// A short fade tied to zoom (no animation clock). Five steps let the
// renderer keep batching the circles and their incident lines.
export function detailOpacity(level, zoom, focused = false) {
  if (level == null) return 1;
  // Topic framing zooms less on large screens. Reveal its members sooner,
  // but let them recede normally when returning to the overview.
  const scale = focused ? 1 + (zoom - 1) * 4 : zoom;
  return clamp(Math.round((scale - level) * 25) / 5, 0, 1);
}

// A few real connections per topic keep the overview readable. Rank them by
// the graph alone, never by positions that are still settling: prefer pairs
// visible from the start, then links between well-connected notes.
export function overviewBridges(links, topicOf, levels = new Map(), degreeOf = () => 0) {
  const edges = links.filter(link => !link.sameCluster).map(link => ({
    level: Math.max(levels.get(link.s.id) || 0, levels.get(link.t.id) || 0),
    link, weight: degreeOf(link.s.id) + degreeOf(link.t.id),
  })).sort((a, b) => a.level - b.level || b.weight - a.weight);
  const counts = new Map();
  const pairs = new Map();
  const bridges = new Set();
  for (const { link } of edges) {
    const { s, t } = link;
    const a = topicOf(s), b = topicOf(t);
    const pair = JSON.stringify([a, b].sort());
    if (pairs.get(pair) >= 2 || (counts.get(a) >= 5 && counts.get(b) >= 5)) continue;
    pairs.set(pair, (pairs.get(pair) || 0) + 1);
    counts.set(a, (counts.get(a) || 0) + 1);
    counts.set(b, (counts.get(b) || 0) + 1);
    bridges.add(link);
  }
  return bridges;
}

// Short map captions only. Topics, the reader and accessible names retain
// the full title. Prefer a complete phrase over an arbitrary character cut.
export function topicCaption(title) {
  const text = String(title).trim();
  if (text.length <= 16) return text;
  const phrase = text.split(/[,;:]|\s+[·—&/]\s+/)[0].trim() || text;
  const short = phrase.replace(/^(?:Möbius|User|The)\s+/i, '');
  const caption = short.charAt(0).toUpperCase() + short.slice(1);
  if (caption.length <= 21) return caption;
  const words = caption.slice(0, 22).replace(/\s+\S*$/, '').replace(/\s+(and|for|in|of|to|the|with)$/i, '');
  return words.length > 21 ? words.slice(0, 20) + '…' : words;
}
