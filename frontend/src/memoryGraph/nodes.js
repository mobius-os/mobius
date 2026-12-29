// What the graph and the pages around it share: the topic colours, how big a
// note's dot is, which names show, and one note's neighbourhood.

// Stable, theme-agnostic accent palette for primary-MOC color coding.
// Chosen for distinguishability in both light and dark mode; MOC nodes
// themselves render in the theme accent so they read as "hubs".
export const PALETTE = [
  '#6ea8fe', '#f59e8b', '#7dd3a8', '#c7a3f0', '#f0c674',
  '#5fc8d8', '#ef9bc4', '#9bd065', '#f08c5a', '#8ea0ec',
  '#d99bef', '#5bbf9e',
];

export function nodeRadius(node = {}) {
  const accessCount = Number(node.access_count);
  const safeAccessCount = Number.isFinite(accessCount) && accessCount > 0 ? accessCount : 0;
  const base = 1 + Math.log2(1 + safeAccessCount);
  // Keep dense graphs legible on phones: usage still changes prominence, but
  // no individual circle should consume the space needed to read its links.
  const radius = 2.6 + base * 1.28;
  return node.type === 'moc' ? radius * 1.32 : radius;
}

const MAX_LOCAL_DEPTH = 4;

export function buildLocalGraphData(graph, centerId, depth = 1) {
  if (!graph || !centerId) return { nodes: [], links: [] };
  const nodes = Array.isArray(graph.nodes) ? graph.nodes : [];
  const edges = Array.isArray(graph.edges) ? graph.edges : [];
  const byId = new Map(nodes.map((n) => [n.id, n]));
  if (!byId.has(centerId)) return { nodes: [], links: [] };

  const maxDepth = Math.max(0, Math.min(MAX_LOCAL_DEPTH, Number(depth) || 0));
  const adj = new Map();
  const add = (a, b) => {
    if (!adj.has(a)) adj.set(a, new Set());
    adj.get(a).add(b);
  };
  for (const e of edges) {
    const s = typeof e.source === 'object' ? e.source.id : e.source;
    const t = typeof e.target === 'object' ? e.target.id : e.target;
    if (!byId.has(s) || !byId.has(t)) continue;
    add(s, t); add(t, s);
  }

  const seen = new Map([[centerId, 0]]);
  const q = [centerId];
  while (q.length) {
    const cur = q.shift();
    const d = seen.get(cur) || 0;
    if (d >= maxDepth) continue;
    for (const next of adj.get(cur) || []) {
      if (seen.has(next)) continue;
      seen.set(next, d + 1);
      q.push(next);
    }
  }

  const keep = new Set(seen.keys());
  const showLabelAlways = keep.size <= 150;
  return {
    nodes: [...keep].map((id) => ({
      ...byId.get(id),
      localDepth: seen.get(id) || 0,
      showLabelAlways,
    })),
    links: edges
      .map((e) => ({
        source: typeof e.source === 'object' ? e.source.id : e.source,
        target: typeof e.target === 'object' ? e.target.id : e.target,
        kind: e.kind,
      }))
      .filter((e) => keep.has(e.source) && keep.has(e.target)),
  };
}

export function clamp(v, min, max) {
  return Math.max(min, Math.min(max, v));
}

export function labelScore(node = {}) {
  const access = Number(node.access_count) || 0;
  const mocBonus = node.type === 'moc' ? 1000 : 0;
  const linkedBonus = Array.isArray(node.mocs) && node.mocs.length > 0 ? 18 : 0;
  const localBonus = node.localDepth === 0 ? 800 : node.localDepth === 1 ? 120 : 0;
  return mocBonus + localBonus + access * 4 + linkedBonus;
}

export function shouldShowScreenLabel(node = {}, scale = 1, labelRank = 0, opts = {}) {
  const isHover = node.id === opts.hoverId;
  const isSelected = node.id === opts.selectedId;
  const isHub = node.type === 'moc';
  const isLocalCenter = node.localDepth === 0;
  if (isHover || isSelected || isLocalCenter) return true;

  // Hub policy is per-mode, so it sits below the shared guard rather than in
  // it: a bounded local neighbourhood always labels its hubs as navigation
  // anchors, while the global view holds every hub at once and only lets a hub
  // outrank others (scale < 0.9) so phone-width graphs stay readable.
  if (opts.mode === 'local') {
    if (isHub) return true;
    if (node.localDepth === 1 && scale >= 0.72) return true;
    if (node.localDepth === 2 && scale >= 1.15) return true;
    return scale >= 1.7 && labelRank < 18;
  }

  const compact = opts.compact === true;
  // Topics are laid out as separate islands and the renderer drops any label
  // that would overlap another, so every hub may name its island once the
  // map is large enough to read.
  if (isHub && scale >= (compact ? 0.18 : 0.3)) return true;
  if (scale < 0.9) return isHub && labelRank < (compact ? 1 : 4);
  if (scale < 1.25) return labelRank < (compact ? 2 : 6);
  if (scale < 1.7) return labelRank < (compact ? 6 : 14);
  if (scale < 2.2) return labelRank < (compact ? 10 : 26);
  return labelRank < (compact ? 18 : 60);
}

// Read a CSS custom property off :root (computed) with a fallback.
// Re-read on each entry because the parent can swap the theme live
// (moebius:frame-theme); caching the computed style would freeze the old
// palette after a light/dark toggle.
export function cssVar(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}
