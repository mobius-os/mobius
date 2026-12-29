import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Expand, Minus } from '@openai/apps-sdk-ui/components/Icon'
import {
  clamp,
  cssVar,
  labelScore,
  nodeRadius,
  shouldShowScreenLabel,
} from './nodes.js'
import {
  MAX_ZOOM,
  MIN_ZOOM,
  projectNodes,
  topicTransforms,
  overviewBridges,
  noteDetailLevels,
  detailOpacity,
  topicCaption,
  midpoint,
  pinchRendererTransform,
  pointDistance,
  scaleRendererTransformAt,
} from './viewport.mjs'
import { clusterKeyOf, createSimulation, graphSignature } from './simulation.mjs'

// Canvas renderer for the memory graph.
//
// One <canvas> replaces thousands of SVG elements: edges are batched into a
// few paths per colour, nodes into one path per colour, and labels are placed
// greedily so they never overlap. The force simulation (simulation.mjs) runs
// a few ticks per animation frame, so the graph settles visibly and dragging a
// note pulls its neighbours along. React only re-renders for prop changes and
// the zoom readout; pan, zoom, drag and simulation frames draw directly.
//
// Settled positions are cached in memory for the session and, for the global
// graph, in the app's own storage, so reopening Memory shows the finished
// layout at once. A changed graph warm-starts from the cached positions and
// only the new notes move into place.

const S = {
  svgGraph: {
    position: 'absolute', inset: 0, width: '100%', height: '100%',
    overflow: 'hidden', touchAction: 'none',
  },
  graphError: {
    position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column',
    alignItems: 'center', justifyContent: 'center', gap: 10, padding: 28,
    textAlign: 'center',
  },
  graphErrorTitle: { color: 'var(--text)', fontSize: 15, fontWeight: 650 },
  graphErrorText: {
    color: 'var(--muted)', fontSize: 13, lineHeight: 1.5, maxWidth: 360,
  },
  graphRetryBtn: {
    minHeight: 44, padding: '8px 14px', border: '1px solid var(--border)',
    borderRadius: 8, background: 'var(--surface)', color: 'var(--text)',
    font: '600 13px var(--font)', cursor: 'pointer',
  },
};

const LAYOUT_CACHE_KEY = 'graph-layout.json';
const LAYOUT_CACHE_VERSION = 2;
const CACHE_WAIT_MS = 350;
const FRAME_TICK_BUDGET_MS = 7;

// ---------------------------------------------------------------- caching --

const sessionLayouts = new Map(); // cacheKey -> Map(id -> {x, y})
let persistedLoad = null; // Promise<void>
let persistTimer = 0;

function runtimeStorage() {
  try { return window.mobius?.storage || null; } catch { return null; }
}

// Load the saved global layout once per page; safe to call repeatedly.
export function preloadGraphLayoutCache() {
  if (persistedLoad) return persistedLoad;
  const store = runtimeStorage();
  if (!store?.get) {
    persistedLoad = Promise.resolve();
    return persistedLoad;
  }
  persistedLoad = Promise.resolve()
    .then(() => store.get(LAYOUT_CACHE_KEY))
    .then((saved) => {
      if (!saved || saved.v !== LAYOUT_CACHE_VERSION || !saved.positions) return;
      if (sessionLayouts.has('global')) return;
      const map = new Map();
      for (const [id, pair] of Object.entries(saved.positions)) {
        if (Array.isArray(pair) && Number.isFinite(pair[0]) && Number.isFinite(pair[1])) {
          map.set(id, { x: pair[0], y: pair[1] });
        }
      }
      if (map.size) sessionLayouts.set('global', map);
    })
    .catch(() => {});
  return persistedLoad;
}

function rememberLayout(cacheKey, nodes, persist) {
  const map = new Map();
  for (const node of nodes) map.set(node.id, { x: node.x, y: node.y });
  sessionLayouts.set(cacheKey, map);
  if (!persist) return;
  clearTimeout(persistTimer);
  persistTimer = setTimeout(() => {
    const store = runtimeStorage();
    if (!store?.set) return;
    const positions = {};
    for (const [id, point] of map) {
      positions[id] = [Math.round(point.x * 10) / 10, Math.round(point.y * 10) / 10];
    }
    Promise.resolve()
      .then(() => store.set(LAYOUT_CACHE_KEY, {
        v: LAYOUT_CACHE_VERSION,
        saved_at: new Date().toISOString(),
        positions,
      }))
      .catch(() => {});
  }, 600);
}

function prefersReducedMotion() {
  try { return window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches === true; } catch { return false; }
}

function readTheme() {
  const font = cssVar('--font') || 'system-ui, sans-serif';
  return {
    text: cssVar('--text') || '#e8e8e8',
    muted: cssVar('--muted') || '#999',
    bg: cssVar('--bg') || '#111',
    accent: cssVar('--accent') || '#8b5cf6',
    font,
  };
}

// --------------------------------------------------------------- component --

export function MemoryGraphRenderer({
  graphData,
  width,
  height,
  mode,
  selectedId,
  hoverId,
  colorForNode,
  radiusForNode,
  onNodeClick,
  onNodeHover,
  onBackgroundClick,
  focusIds = null,
  focusNonce = 0,
  revealId = null,
}) {
  const local = mode === 'local';
  const canvasRef = useRef(null);
  const transformRef = useRef({ x: width / 2, y: height / 2, k: 1 });
  const viewTouchedRef = useRef(false);
  const markTouched = () => { viewTouchedRef.current = true; focusFollowRef.current = null; };
  // Notes the view should keep framing while the layout is still moving.
  const focusFollowRef = useRef(null);
  const animRef = useRef(null);
  const rafRef = useRef(0);
  const visibleRef = useRef(true);
  const interactionRef = useRef(null);
  const pointersRef = useRef(new Map());
  const latestRef = useRef({});
  const themeRef = useRef(null);
  const textWidthCache = useRef(new Map());
  const keyboardRef = useRef({ id: null, visible: false });
  const [retryKey, setRetryKey] = useState(0);
  const [cacheReady, setCacheReady] = useState(local || sessionLayouts.has('global'));
  const [drawError, setDrawError] = useState(null);
  const [announce, setAnnounce] = useState('');
  const [themeTick, setThemeTick] = useState(0);

  latestRef.current = {
    selectedId, hoverId, onNodeClick, onNodeHover, onBackgroundClick, width, height,
    focusIds: focusIds instanceof Set && focusIds.size ? focusIds : null,
  };

  // Wait briefly for the saved layout so the first frame is the finished one.
  useEffect(() => {
    if (cacheReady) return undefined;
    let live = true;
    const timer = setTimeout(() => { if (live) setCacheReady(true); }, CACHE_WAIT_MS);
    preloadGraphLayoutCache().then(() => { if (live) setCacheReady(true); });
    return () => { live = false; clearTimeout(timer); };
  }, [cacheReady]);

  // Theme changes repaint with fresh colours.
  useEffect(() => {
    themeRef.current = readTheme();
    const refresh = () => {
      themeRef.current = readTheme();
      setThemeTick((value) => value + 1);
    };
    let observer = null;
    try {
      observer = new MutationObserver(refresh);
      observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] });
    } catch {}
    const media = window.matchMedia?.('(prefers-color-scheme: dark)');
    media?.addEventListener?.('change', refresh);
    return () => {
      observer?.disconnect();
      media?.removeEventListener?.('change', refresh);
    };
  }, []);

  // ---- scene ------------------------------------------------------------
  const scene = useMemo(() => {
    if (!cacheReady) return null;
    try {
      const graph = normalizeRendererGraphData(graphData);
      const signature = graphSignature(graph.nodes, graph.links);
      const cacheKey = local ? `local:${signature}` : 'global';
      const radius = (node) => safeRendererRadius(radiusForNode, node);
      const sim = createSimulation(graph.nodes, graph.links, {
        mode: local ? 'local' : 'global',
        radius,
        cached: sessionLayouts.get(cacheKey),
      });
      if (prefersReducedMotion()) {
        sim.run(500);
      } else if (sim.alpha >= 0.99) {
        // Cold start: a short synchronous warm-up removes the initial jitter;
        // the rest of the settling is animated.
        const started = performance.now();
        while (performance.now() - started < 24 && sim.ticks < 40) sim.tick(1);
      }
      // All rendering, hit testing and framing use the same projected positions.
      // Dragging and persistence alone use the simulation's original coordinates.
      if (!local) graph.nodes = sim.nodes.map(node => ({ ...node }));
      const nodesById = new Map(graph.nodes.map((node) => [node.id, node]));
      const neighbors = buildRendererNeighborMap(graph.links);
      const ranks = buildLabelRankMap(graph.nodes, local);
      const levels = local ? new Map() : noteDetailLevels(sim, neighbors);
      const linkIdx = graph.links.map((link) => ({
        s: nodesById.get(link.sourceId),
        t: nodesById.get(link.targetId),
        kind: link.kind,
        sameCluster: clusterKeyOf(nodesById.get(link.sourceId)) === clusterKeyOf(nodesById.get(link.targetId)),
      }));
      return {
        transforms: null,
        levels, opacity: new Map(), fitScale: 1,
        bridges: local ? null : overviewBridges(linkIdx, clusterKeyOf, levels, (id) => neighbors.get(id)?.size || 0),
        graph, sim, signature, cacheKey, nodesById, neighbors, ranks, links: linkIdx,
        indexById: new Map(graph.nodes.map((node, index) => [node.id, index])),
        savedAtTick: sim.settled ? sim.ticks : -1,
        error: null,
      };
    } catch (error) {
      return { error };
    }
  }, [graphData, local, radiusForNode, retryKey, cacheReady]); // eslint-disable-line react-hooks/exhaustive-deps

  // Node colours resolve once per graph/theme, not once per frame.
  const colors = useMemo(() => {
    const map = new Map();
    if (!scene?.graph) return map;
    for (const node of scene.graph.nodes) map.set(node.id, safeRendererColor(colorForNode, node));
    return map;
  }, [scene, colorForNode, themeTick]); // eslint-disable-line react-hooks/exhaustive-deps

  const sceneRef = useRef(scene);
  sceneRef.current = scene;
  const colorsRef = useRef(colors);
  colorsRef.current = colors;

  const fitFor = useCallback((nodes, w, h) => computeRendererFitTransform(nodes, w, h, {
    padding: local ? 30 : overviewPadding(w, h),
    minScale: MIN_ZOOM,
    maxScale: local ? 1.5 : 1.25,
  }), [local]);

  // ---- drawing -----------------------------------------------------------
  const draw = useCallback(() => {
    const canvas = canvasRef.current;
    const current = sceneRef.current;
    if (!canvas || !current?.graph) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const { width: w, height: h, hoverId: hov, selectedId: sel, focusIds: group } = latestRef.current;
    const dpr = canvas.width / Math.max(1, w);
    const theme = themeRef.current || readTheme();
    const t = transformRef.current;
    const k = t.k || 1;
    const nodes = current.graph.nodes;
    const radii = current.sim.radii;
    const nodeColors = colorsRef.current;
    const kb = keyboardRef.current;
    const { levels, opacity } = current;
    const zoom = k / current.fitScale;
    for (const node of nodes) {
      // Direct navigation must always expose the destination.
      const pinned = node.id === sel || (kb.visible && node.id === kb.id);
      opacity.set(node.id, pinned ? 1 : detailOpacity(levels.get(node.id), zoom, group?.has(node.id)));
    }
    const focusId = hov && opacity.get(hov) ? hov : null;
    const focusSet = focusId ? current.neighbors.get(focusId) : null;
    // Hovering a note wins; otherwise a focused topic highlights its members.
    const inFocus = focusId
      ? (id) => id === focusId || focusSet?.has(id)
      : group ? (id) => group.has(id) : () => true;
    const dimmed = Boolean(focusId || group);

    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.setTransform(dpr * k, 0, 0, dpr * k, dpr * t.x, dpr * t.y);

    // Visible world rectangle, with a margin for radii and strokes.
    const margin = 40 / k;
    const vx0 = -t.x / k - margin;
    const vy0 = -t.y / k - margin;
    const vx1 = (w - t.x) / k + margin;
    const vy1 = (h - t.y) / k + margin;
    const visible = (node) => node.x >= vx0 && node.x <= vx1 && node.y >= vy0 && node.y <= vy1;

    // All links use a neutral stroke. A link fades in with the later of
    // its two dots; a hidden endpoint must never leave a dangling line.
    ctx.lineCap = 'round';
    ctx.strokeStyle = theme.text;
    const groups = new Map();
    for (const link of current.links) {
      const { s, t: target } = link;
      const alpha = Math.min(opacity.get(s.id), opacity.get(target.id));
      if (!alpha) continue;
      if ((s.x < vx0 && target.x < vx0) || (s.x > vx1 && target.x > vx1)
        || (s.y < vy0 && target.y < vy0) || (s.y > vy1 && target.y > vy1)) continue;
      const highlighted = focusId === s.id || focusId === target.id;
      if (!highlighted && !local && !group && !link.sameCluster && !current.bridges.has(link)) continue;
      const outside = group && !focusId && !(group.has(s.id) && group.has(target.id));
      if (outside && !local) continue;
      const strength = highlighted ? 0.78 : outside ? 0.03 : focusId ? 0.05
        : local ? 0.36 : link.sameCluster ? 0.28 : 0.19;
      const key = strength * alpha;
      let batch = groups.get(key);
      if (!batch) {
        batch = { links: [], width: highlighted ? 1.3 : local ? 1 : 0.8 };
        groups.set(key, batch);
      }
      batch.links.push(link);
    }
    for (const [alpha, { links, width }] of groups) {
      ctx.beginPath();
      for (const { s, t: target } of links) {
        ctx.moveTo(s.x, s.y);
        ctx.lineTo(target.x, target.y);
      }
      ctx.globalAlpha = alpha;
      ctx.lineWidth = width / k;
      ctx.stroke();
    }

    // Nodes: one path per (colour, focus) bucket. Tiny circles keep a
    // minimum on-screen size so the far-zoomed map still reads as dots.
    const radiusAt = i => displayRadius(nodes[i], radii[i], k, local);
    const buckets = new Map();
    const hubs = [];
    for (let i = 0; i < nodes.length; i += 1) {
      const node = nodes[i];
      const alpha = opacity.get(node.id);
      if (!alpha || !visible(node)) continue;
      const fill = nodeColors.get(node.id) || theme.muted;
      const tone = local || node.type === 'moc' || dimmed ? 1 : 0.82;
      const key = `${fill}|${alpha * (inFocus(node.id) ? tone : 0.16)}`;
      let list = buckets.get(key);
      if (!list) { list = []; buckets.set(key, list); }
      list.push(i);
      if (node.type === 'moc') hubs.push(i);
    }
    for (const [key, list] of buckets) {
      const bar = key.lastIndexOf('|');
      ctx.fillStyle = key.slice(0, bar);
      ctx.globalAlpha = Number(key.slice(bar + 1));
      ctx.beginPath();
      for (const i of list) {
        const node = nodes[i];
        const r = radiusAt(i);
        ctx.moveTo(node.x + r, node.y);
        ctx.arc(node.x, node.y, r, 0, Math.PI * 2);
      }
      ctx.fill();
    }
    if (hubs.length) {
      ctx.beginPath();
      for (const i of hubs) {
        const node = nodes[i];
        const r = radiusAt(i) + 3 / k;
        ctx.moveTo(node.x + r, node.y);
        ctx.arc(node.x, node.y, r, 0, Math.PI * 2);
      }
      ctx.strokeStyle = theme.text;
      ctx.globalAlpha = dimmed ? 0.12 : 0.42;
      ctx.lineWidth = 1.1 / k;
      ctx.stroke();
    }

    const ring = (id, width, alpha, gap, halo) => {
      const node = current.nodesById.get(id);
      if (!node) return;
      const r = radiusAt(current.indexById.get(id)) + gap / k;
      if (halo) {
        ctx.beginPath();
        ctx.arc(node.x, node.y, r + 7 / k, 0, Math.PI * 2);
        ctx.fillStyle = theme.accent;
        ctx.globalAlpha = 0.16;
        ctx.fill();
      }
      ctx.beginPath();
      ctx.arc(node.x, node.y, r, 0, Math.PI * 2);
      ctx.strokeStyle = theme.accent;
      ctx.globalAlpha = alpha;
      ctx.lineWidth = width / k;
      ctx.stroke();
    };
    if (sel) ring(sel, 2, 0.95, 3, true);
    if (focusId && focusId !== sel) ring(focusId, 1.6, 0.9, 2.5, false);
    if (kb.visible && kb.id) ring(kb.id, 2.4, 1, 6, false);

    // Labels in screen space, highest rank first, skipping any that would
    // overlap a label already placed.
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.globalAlpha = 1;
    const compact = w < 600;
    const forced = [];
    const ranked = [];
    for (const node of nodes) {
      if (!opacity.get(node.id)) continue;
      const sx = node.x * k + t.x;
      const sy = node.y * k + t.y;
      if (sx < -120 || sx > w + 120 || sy < -40 || sy > h + 40) continue;
      const rank = current.ranks.get(node.id) ?? 9999;
      const isForced = node.id === hov || node.id === sel || node.localDepth === 0
        || (kb.visible && node.id === kb.id);
      if (isForced) { forced.push(node); continue; }
      if (dimmed && !inFocus(node.id)) continue;
      const neighborOfFocus = (focusId ? focusSet?.has(node.id) : group?.has(node.id)) && k >= 0.6;
      if (neighborOfFocus || shouldShowScreenLabel(node, k, rank, {
        mode, compact, hoverId: hov, selectedId: sel,
      })) ranked.push({ node, rank });
    }
    ranked.sort((a, b) => a.rank - b.rank);
    const placed = [];
    const maxLabels = local ? (compact ? 16 : 48)
      : Math.min(compact ? 16 : 48, Math.max(compact ? 8 : 12, Math.floor(w * h * k / 90000)));
    const drawLabel = (node, strong, force) => {
      const hub = node.type === 'moc' && !local;
      const r = radiusAt(current.indexById.get(node.id)) * k;
      const sx = node.x * k + t.x;
      // Keep the centre and ring visible above the label.
      const title = node.title || node.id;
      const label = hub && !force && k < 1.3 ? topicCaption(title) : truncateGraphLabel(title);
      const size = hub ? (compact ? 11.5 : 13) : 12;
      const weight = hub || force ? 600 : 500;
      const font = `${weight} ${size}px ${theme.font}`;
      const cacheKey = `${font}|${label}`;
      let textW = textWidthCache.current.get(cacheKey);
      if (textW == null) {
        ctx.font = font;
        textW = ctx.measureText(label).width;
        textWidthCache.current.set(cacheKey, textW);
      }
      const bh = force ? 22 : size + 6;
      const bw = textW + (force ? 16 : 6);
      const top = node.y * k + t.y + r + 5;
      // Keep labels on screen: nudge any that would run off an edge.
      const cx = Math.min(Math.max(sx, bw / 2 + 6), w - bw / 2 - 6);
      const box = { x0: cx - bw / 2, y0: top, x1: cx + bw / 2, y1: top + bh };
      if (!force) {
        for (const other of placed) {
          if (box.x0 < other.x1 + 4 && box.x1 > other.x0 - 4 && box.y0 < other.y1 + 2 && box.y1 > other.y0 - 2) return;
        }
      }
      placed.push(box);
      ctx.font = font;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      const cy = top + bh / 2 + 0.5;
      if (force) {
        ctx.beginPath();
        roundRect(ctx, box.x0, box.y0, bw, bh, 8);
        ctx.fillStyle = theme.bg;
        ctx.globalAlpha = 0.92;
        ctx.fill();
        ctx.strokeStyle = theme.accent;
        ctx.globalAlpha = 0.6;
        ctx.lineWidth = 1;
        ctx.stroke();
      } else if (hub) {
        ctx.fillStyle = theme.bg;
        ctx.globalAlpha = 0.92;
        ctx.fillRect(box.x0, box.y0, bw, bh);
      } else {
        // A background-coloured halo keeps text legible over dots and links.
        ctx.lineJoin = 'round';
        ctx.strokeStyle = theme.bg;
        ctx.globalAlpha = 0.85;
        ctx.lineWidth = 4;
        ctx.strokeText(label, cx, cy);
      }
      ctx.fillStyle = theme.text;
      ctx.globalAlpha = hub || force ? 1 : 0.78;
      ctx.fillText(label, cx, cy);
    };
    for (const node of forced) drawLabel(node, true, true);
    let count = 0;
    for (const { node } of ranked) {
      if (count >= maxLabels) break;
      const before = placed.length;
      drawLabel(node, node.type === 'moc', false);
      if (placed.length > before) count += 1;
    }
    ctx.globalAlpha = 1;
  }, [mode, local]);

  // ---- frame loop ----------------------------------------------------------
  const frame = useCallback(() => {
    rafRef.current = 0;
    const current = sceneRef.current;
    if (!current?.graph || !visibleRef.current) return;
    let again = false;
    const now = performance.now();
    const { sim } = current;

    if (!sim.settled) {
      const started = performance.now();
      let ticks = 0;
      do { sim.tick(1); ticks += 1; } while (
        !sim.settled && ticks < 4 && performance.now() - started < FRAME_TICK_BUDGET_MS
      );
      if (!local) {
        // Follow a cold layout as it settles. Once touched, keep offsets
        // fixed so dragging any one note never shifts its entire topic.
        if (!viewTouchedRef.current) {
          const { width, height } = latestRef.current;
          current.transforms = topicTransforms(sim, width, height, overviewPadding(width, height));
        }
        projectNodes(current);
      }
      again = true;
    } else if (current.savedAtTick !== sim.ticks) {
      current.savedAtTick = sim.ticks;
      rememberLayout(current.cacheKey, sim.nodes, !local);
    }

    const anim = animRef.current;
    if (anim && focusFollowRef.current) {
      // The layout may still be moving: aim at where the topic is now.
      const { width: w, height: h } = latestRef.current;
      anim.to = focusFit(focusFollowRef.current, w, h);
    }
    if (anim) {
      const p = clamp((now - anim.start) / anim.duration, 0, 1);
      const e = 1 - Math.pow(1 - p, 3);
      transformRef.current = {
        x: anim.from.x + (anim.to.x - anim.from.x) * e,
        y: anim.from.y + (anim.to.y - anim.from.y) * e,
        k: anim.from.k + (anim.to.k - anim.from.k) * e,
      };
      if (p >= 1) animRef.current = null; else again = true;
    } else if (!sim.settled && (focusFollowRef.current || !viewTouchedRef.current)) {
      // Follow the settling graph (or the focused topic) until the reader
      // takes over the view.
      const { width: w, height: h } = latestRef.current;
      const fit = focusFollowRef.current
        ? focusFit(focusFollowRef.current, w, h)
        : fitFor(current.graph.nodes, w, h);
      if (!focusFollowRef.current) current.fitScale = fit.k;
      const cur = transformRef.current;
      transformRef.current = {
        x: cur.x + (fit.x - cur.x) * 0.12,
        y: cur.y + (fit.y - cur.y) * 0.12,
        k: cur.k + (fit.k - cur.k) * 0.12,
      };
    }

    try {
      draw();
    } catch (error) {
      setDrawError(error);
      return;
    }
    if (again) rafRef.current = requestAnimationFrame(frame);
  }, [draw, fitFor, local]);

  const invalidate = useCallback(() => {
    if (!rafRef.current && visibleRef.current) rafRef.current = requestAnimationFrame(frame);
  }, [frame]);

  useEffect(() => () => {
    if (rafRef.current) cancelAnimationFrame(rafRef.current);
    rafRef.current = 0;
  }, []);

  // Pause all drawing and simulation while the app is hidden.
  useEffect(() => {
    const apply = (visible) => {
      visibleRef.current = visible !== false;
      if (visibleRef.current) invalidate();
      else if (rafRef.current) { cancelAnimationFrame(rafRef.current); rafRef.current = 0; }
    };
    let stop = null;
    try { stop = window.mobius?.onVisibilityChange?.(apply); } catch {}
    const onDoc = () => apply(!document.hidden && window.mobius?.visible !== false);
    if (typeof stop !== 'function') document.addEventListener('visibilitychange', onDoc);
    return () => {
      if (typeof stop === 'function') stop();
      else document.removeEventListener('visibilitychange', onDoc);
    };
  }, [invalidate]);

  // New scene: reset the view to fit it.
  useEffect(() => {
    if (!scene?.graph) return;
    animRef.current = null;
    interactionRef.current = null;
    pointersRef.current.clear();
    viewTouchedRef.current = false;
    focusFollowRef.current = null;
    const ids = scene.graph.nodes;
    if (!ids.some((node) => node.id === keyboardRef.current.id)) {
      keyboardRef.current.id = (ids.find((node) => node.id === selectedId) || ids[0])?.id || null;
    }
    invalidate();
    // width/height deliberately omitted: resizing is handled below.
  }, [scene]); // eslint-disable-line react-hooks/exhaustive-deps

  // Size the backing store for the device pixel ratio.
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const dpr = Math.min(2.5, Math.max(1, window.devicePixelRatio || 1));
    canvas.width = Math.max(1, Math.round(width * dpr));
    canvas.height = Math.max(1, Math.round(height * dpr));
    const current = sceneRef.current;
    if (current?.graph) {
      if (!local) {
        const t = transformRef.current;
        const old = current.size;
        // Anchor a zoomed-in view to its nearest topic through a resize.
        let anchor;
        if (viewTouchedRef.current && old) {
          const cx = (old.width / 2 - t.x) / t.k;
          const cy = (old.height / 2 - t.y) / t.k;
          let nearest = Infinity;
          for (const node of current.graph.nodes) {
            const distance = Math.hypot(node.x - cx, node.y - cy);
            if (distance < nearest) {
              nearest = distance;
              anchor = { node, dx: node.x - cx, dy: node.y - cy };
            }
          }
        }
        current.transforms = topicTransforms(current.sim, width, height, overviewPadding(width, height));
        projectNodes(current);
        if (anchor) {
          animRef.current = null;
          t.x = width / 2 - (anchor.node.x - anchor.dx) * t.k;
          t.y = height / 2 - (anchor.node.y - anchor.dy) * t.k;
        }
      }
      current.size = { width, height };
      const fit = fitFor(current.graph.nodes, width, height);
      current.fitScale = fit.k;
      if (!viewTouchedRef.current) transformRef.current = fit;
    }
    invalidate();
  }, [width, height, scene, fitFor, invalidate, local]);

  useEffect(() => { invalidate(); }, [hoverId, selectedId, colors, focusIds, invalidate]);

  // A focus request (e.g. "show this topic") glides the view onto its notes.
  useEffect(() => {
    const current = sceneRef.current;
    if (!focusNonce || !current?.graph) return;
    if (!focusIds?.size) {
      focusFollowRef.current = null;
      resetView();
      return;
    }
    const members = current.graph.nodes.filter((node) => focusIds.has(node.id));
    if (!members.length) return;
    markTouched();
    focusFollowRef.current = coreOf(members);
    setTransform(focusFit(focusFollowRef.current, width, height), true);
    invalidate();
  }, [focusNonce, scene]); // eslint-disable-line react-hooks/exhaustive-deps

  // Frame a search hit in the space beside the reader. Restore the exact
  // pan and zoom on return rather than losing the reader's place.
  useEffect(() => {
    const hit = scene?.nodesById?.get(revealId);
    if (!hit || width <= 640) return;
    const previous = transformRef.current;
    const following = focusFollowRef.current;
    const touched = viewTouchedRef.current;
    const available = width - clamp(width * 0.45, 440, 680);
    const k = Math.max(1.45, previous.k);
    markTouched();
    setTransform({ x: available / 2 - hit.x * k, y: height / 2 - hit.y * k, k }, true);
    return () => {
      focusFollowRef.current = following;
      viewTouchedRef.current = touched;
      setTransform(previous, false);
    };
  }, [revealId, scene, width, height]); // eslint-disable-line react-hooks/exhaustive-deps

  // Non-passive wheel so zooming never scrolls the page behind.
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return undefined;
    const onWheel = (event) => {
      event.preventDefault();
      const point = pointFromClient(event.clientX, event.clientY);
      const speed = event.ctrlKey ? 0.01 : event.deltaMode === 1 ? 0.05 : 0.0018;
      zoomAt(point, Math.exp(-event.deltaY * speed), false);
    };
    canvas.addEventListener('wheel', onWheel, { passive: false });
    return () => canvas.removeEventListener('wheel', onWheel);
  }); // re-bind each render: cheap, and always sees fresh closures

  // ---- interaction -------------------------------------------------------
  function pointFromClient(clientX, clientY) {
    const rect = canvasRef.current?.getBoundingClientRect();
    if (!rect) return { x: 0, y: 0 };
    return {
      x: (clientX - rect.left) * (width / Math.max(1, rect.width)),
      y: (clientY - rect.top) * (height / Math.max(1, rect.height)),
    };
  }

  function nodeAt(point, slop) {
    const current = sceneRef.current;
    if (!current?.graph) return null;
    const t = transformRef.current;
    const wx = (point.x - t.x) / t.k;
    const wy = (point.y - t.y) / t.k;
    let best = null;
    let bestScore = Infinity;
    const nodes = current.graph.nodes;
    for (let i = 0; i < nodes.length; i += 1) {
      const node = nodes[i];
      if (!current.opacity.get(node.id)) continue;
      const reach = displayRadius(node, current.sim.radii[i], t.k, local) + slop / t.k;
      const d = Math.hypot(node.x - wx, node.y - wy);
      if (d > reach) continue;
      const score = d / reach;
      if (score < bestScore) { bestScore = score; best = node; }
    }
    return best;
  }

  function setTransform(next, animate) {
    animRef.current = null;
    if (animate && !prefersReducedMotion()) {
      animRef.current = {
        from: { ...transformRef.current }, to: next, start: performance.now(), duration: 220,
      };
    } else {
      transformRef.current = next;
    }
    invalidate();
  }

  function zoomAt(point, factor, animate = true) {
    markTouched();
    const base = animRef.current?.to || transformRef.current;
    const nextScale = clamp(base.k * factor, MIN_ZOOM, MAX_ZOOM);
    if (nextScale === base.k) return;
    setTransform(scaleRendererTransformAt(base, point, nextScale), animate);
  }

  function resetView() {
    const current = sceneRef.current;
    if (!current?.graph) return;
    viewTouchedRef.current = false;
    const fit = fitFor(current.graph.nodes, width, height);
    current.fitScale = fit.k;
    setTransform(fit, true);
  }

  const onPointerDown = (event) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    const canvas = canvasRef.current;
    if (!canvas || pointersRef.current.size >= 2) return;
    event.preventDefault();
    canvas.focus({ preventScroll: true });
    keyboardRef.current.visible = false;
    const point = pointFromClient(event.clientX, event.clientY);
    try { canvas.setPointerCapture(event.pointerId); } catch {}
    pointersRef.current.set(event.pointerId, point);
    animRef.current = null;

    if (pointersRef.current.size === 2) {
      const [a, b] = [...pointersRef.current.entries()];
      releaseDraggedNode();
      // The first touch may have highlighted a note. A pinch owns both
      // pointers now, so the single-note release handler won't run.
      latestRef.current.onNodeHover?.(null);
      interactionRef.current = {
        kind: 'pinch',
        ids: [a[0], b[0]],
        startCenter: midpoint(a[1], b[1]),
        startDistance: Math.max(1, pointDistance(a[1], b[1])),
        startTransform: { ...transformRef.current },
      };
      markTouched();
      return;
    }

    const node = nodeAt(point, event.pointerType === 'mouse' ? 6 : 16);
    if (node) {
      keyboardRef.current.id = node.id;
      latestRef.current.onNodeHover?.(node);
    }
    interactionRef.current = {
      kind: node ? 'node' : 'pan',
      pointerId: event.pointerId,
      node: node && scene.sim.nodes[scene.indexById.get(node.id)],
      startPoint: point,
      startTransform: { ...transformRef.current },
      startedAt: performance.now(),
      moved: false,
      threshold: event.pointerType === 'mouse' ? 3 : 7,
    };
  };

  function releaseDraggedNode() {
    const interaction = interactionRef.current;
    if (interaction?.kind === 'node' && interaction.dragging && interaction.node) {
      interaction.node.fx = null;
      interaction.node.fy = null;
      const sim = sceneRef.current?.sim;
      if (sim) sim.alphaTarget = 0;
    }
  }

  const onPointerMove = (event) => {
    const point = pointFromClient(event.clientX, event.clientY);
    if (!pointersRef.current.has(event.pointerId)) {
      // Plain hover (mouse or pen without a press).
      if (event.pointerType === 'touch') return;
      const node = nodeAt(point, 6);
      const canvas = canvasRef.current;
      if (canvas) canvas.style.cursor = node ? 'pointer' : 'grab';
      if ((node?.id || null) !== (latestRef.current.hoverId || null)) {
        latestRef.current.onNodeHover?.(node || null);
      }
      return;
    }
    event.preventDefault();
    pointersRef.current.set(event.pointerId, point);
    const interaction = interactionRef.current;
    if (!interaction) return;

    if (interaction.kind === 'pinch') {
      const a = pointersRef.current.get(interaction.ids[0]);
      const b = pointersRef.current.get(interaction.ids[1]);
      if (!a || !b) return;
      transformRef.current = pinchRendererTransform(
        interaction.startTransform,
        interaction.startCenter,
        midpoint(a, b),
        pointDistance(a, b) / interaction.startDistance,
      );
      invalidate();
      return;
    }
    if (interaction.pointerId !== event.pointerId) return;
    const distance = Math.hypot(point.x - interaction.startPoint.x, point.y - interaction.startPoint.y);
    if (!interaction.moved && distance < interaction.threshold) return;
    interaction.moved = true;

    if (interaction.kind === 'pan') {
      markTouched();
      if (canvasRef.current) canvasRef.current.style.cursor = 'grabbing';
      transformRef.current = {
        ...interaction.startTransform,
        x: interaction.startTransform.x + point.x - interaction.startPoint.x,
        y: interaction.startTransform.y + point.y - interaction.startPoint.y,
      };
      invalidate();
      return;
    }

    // Dragging a note pins it under the pointer and gently reheats the
    // simulation so its neighbours follow.
    const t = transformRef.current;
    const node = interaction.node;
    const { sim, transforms, indexById } = sceneRef.current;
    const group = transforms?.[sim.clusterOf[indexById.get(node.id)]];
    node.fx = ((point.x - t.x) / t.k - (group?.x ?? 0)) / (group?.k ?? 1);
    node.fy = ((point.y - t.y) / t.k - (group?.y ?? 0)) / (group?.k ?? 1);
    node.x = node.fx;
    node.y = node.fy;
    sim.alphaTarget = 0.22;
    sim.reheat(0.22);
    interaction.dragging = true;
    markTouched();
    invalidate();
  };

  const finishPointer = (event, cancelled) => {
    if (!pointersRef.current.has(event.pointerId)) return;
    pointersRef.current.delete(event.pointerId);
    try { canvasRef.current?.releasePointerCapture(event.pointerId); } catch {}
    const interaction = interactionRef.current;
    if (!interaction) return;

    if (interaction.kind === 'pinch') {
      const remaining = [...pointersRef.current.entries()][0];
      interactionRef.current = remaining ? {
        kind: 'pan',
        pointerId: remaining[0],
        startPoint: remaining[1],
        startTransform: { ...transformRef.current },
        startedAt: performance.now(),
        moved: true,
        threshold: 0,
      } : null;
      return;
    }
    if (interaction.pointerId !== event.pointerId) return;
    releaseDraggedNode();
    interactionRef.current = null;
    if (canvasRef.current) canvasRef.current.style.cursor = '';
    invalidate();
    if (event.pointerType === 'touch') latestRef.current.onNodeHover?.(null);
    if (cancelled) return;
    if (interaction.kind === 'pan') {
      if (!interaction.moved) latestRef.current.onBackgroundClick?.();
      return;
    }
    const isClick = !interaction.moved && performance.now() - interaction.startedAt < 600;
    if (isClick && interaction.node) latestRef.current.onNodeClick?.(interaction.node);
  };

  const onPointerLeave = (event) => {
    if (event.pointerType === 'touch') return;
    if (!pointersRef.current.size) latestRef.current.onNodeHover?.(null);
  };

  // Keyboard: arrows move to the nearest note in that direction, Enter opens,
  // Escape closes, + / - zoom, 0 resets.
  const focusKeyboardNode = (node) => {
    if (!node) return;
    keyboardRef.current = { id: node.id, visible: true };
    latestRef.current.onNodeHover?.(node);
    setAnnounce(graphNodeAriaLabel(node));
    const t = transformRef.current;
    const sx = node.x * t.k + t.x;
    const sy = node.y * t.k + t.y;
    if (sx < 40 || sx > width - 40 || sy < 40 || sy > height - 80) {
      markTouched();
      setTransform({ k: t.k, x: width / 2 - node.x * t.k, y: height / 2 - node.y * t.k }, true);
    }
    invalidate();
  };

  const onKeyDown = (event) => {
    const current = sceneRef.current;
    if (!current?.graph?.nodes.length) return;
    const nodes = current.graph.nodes.filter(node => current.opacity.get(node.id));
    if (!nodes.length) return;
    const active = current.opacity.get(keyboardRef.current.id)
      ? current.nodesById.get(keyboardRef.current.id) : null;
    const center = { x: width / 2, y: height / 2 };
    const key = event.key;
    if (key === 'Enter' || key === ' ') {
      event.preventDefault();
      if (active) latestRef.current.onNodeClick?.(active);
      return;
    }
    if (key === 'Escape') {
      event.preventDefault();
      latestRef.current.onBackgroundClick?.();
      return;
    }
    if (key === '+' || key === '=') { event.preventDefault(); zoomAt(center, 1.35); return; }
    if (key === '-' || key === '_') { event.preventDefault(); zoomAt(center, 1 / 1.35); return; }
    if (key === '0') { event.preventDefault(); resetView(); return; }
    if (key === 'Home' || key === 'End') {
      event.preventDefault();
      const order = [...nodes].sort((a, b) => (current.ranks.get(a.id) ?? 0) - (current.ranks.get(b.id) ?? 0));
      focusKeyboardNode(key === 'Home' ? order[0] : order[order.length - 1]);
      return;
    }
    const dirs = { ArrowRight: [1, 0], ArrowLeft: [-1, 0], ArrowDown: [0, 1], ArrowUp: [0, -1] };
    const dir = dirs[key];
    if (!dir) return;
    event.preventDefault();
    if (!active) { focusKeyboardNode(nodes[0]); return; }
    if (!keyboardRef.current.visible) { focusKeyboardNode(active); return; }
    let best = null;
    let bestScore = Infinity;
    for (const node of nodes) {
      if (node === active) continue;
      const dx = node.x - active.x;
      const dy = node.y - active.y;
      const along = dx * dir[0] + dy * dir[1];
      if (along <= 0) continue;
      const across = Math.abs(dx * dir[1] - dy * dir[0]);
      if (across > along * 1.6) continue;
      const score = along + across * 2.2;
      if (score < bestScore) { bestScore = score; best = node; }
    }
    if (best) focusKeyboardNode(best);
  };

  // ---- render ------------------------------------------------------------
  const failure = scene?.error || drawError;
  useEffect(() => {
    if (!failure) return;
    console.error('[Memory] graph render failed', failure);
    try {
      window.mobius?.signal?.('error', {
        phase: 'graph_layout',
        renderer: 'canvas',
        mode,
        node_count: Array.isArray(graphData?.nodes) ? graphData.nodes.length : 0,
        message: String(failure?.message || failure).slice(0, 300),
      });
    } catch {}
  }, [failure, graphData, mode]);

  if (failure) {
    return (
      <div style={S.graphError} role="alert" aria-live="polite">
        <div style={S.graphErrorTitle}>Graph unavailable</div>
        <div style={S.graphErrorText}>
          Switch to {local ? 'Text' : 'List'} to keep browsing, or
          try laying out the graph again.
        </div>
        <button
          type="button"
          style={S.graphRetryBtn}
          onClick={() => { setDrawError(null); setRetryKey((value) => value + 1); }}
        >
          Retry graph
        </button>
      </div>
    );
  }

  const nodeCount = scene?.graph?.nodes.length || 0;
  const label = local ? 'Local note graph' : 'Memory graph';

  return (
    <>
      <canvas
        ref={canvasRef}
        style={S.svgGraph}
        className="mg-graph-canvas"
        tabIndex={0}
        role="application"
        aria-roledescription="graph"
        aria-label={`${label}, ${nodeCount} notes. Arrow keys move between notes, Enter opens one, Escape closes it, plus and minus zoom.`}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={(event) => finishPointer(event, false)}
        onPointerCancel={(event) => finishPointer(event, true)}
        onPointerLeave={onPointerLeave}
        onDoubleClick={(event) => zoomAt(pointFromClient(event.clientX, event.clientY), 1.6)}
        onKeyDown={onKeyDown}
        onFocus={(event) => {
          // Keyboard focus shows the note ring at once, rather than a frame
          // around the whole pane, so Tab never lands on an unmarked graph.
          if (event.currentTarget.matches(':focus-visible')) {
            const kb = keyboardRef.current;
            if (!kb.id) kb.id = sceneRef.current?.graph?.nodes[0]?.id || null;
            kb.visible = Boolean(kb.id);
          }
          invalidate();
        }}
        onBlur={() => {
          keyboardRef.current.visible = false;
          if (!pointersRef.current.size) latestRef.current.onNodeHover?.(null);
          invalidate();
        }}
      />
      <div className="mg-sr-only" aria-live="polite">{announce}</div>
      {/* Pinch and double-tap need gestures; these give one pointer a way back out. */}
      <div className="mg-graph-controls" role="group" aria-label="Graph zoom controls">
        <button
          type="button"
          className="mg-graph-control"
          aria-label="Zoom out"
          title="Zoom out"
          onClick={() => zoomAt({ x: width / 2, y: height / 2 }, 1 / 1.35)}
        >
          <Minus aria-hidden="true" />
        </button>
        <button type="button" className="mg-graph-control" aria-label="Fit graph to view" title="Fit to view" onClick={resetView}>
          <Expand aria-hidden="true" />
        </button>
      </div>
    </>
  );
}

// ------------------------------------------------------------ pure helpers --

// Synchronous full layout; used by tests and anything that needs final
// positions without animation.
export function layoutRendererGraphData(graphData = {}, _width = 0, _height = 0, opts = {}) {
  const graph = normalizeRendererGraphData(graphData);
  if (graph.nodes.length < 1) return graph;
  const sim = createSimulation(graph.nodes, graph.links, {
    mode: opts.mode === 'local' ? 'local' : 'global',
    radius: (node) => safeRendererRadius(opts.radiusForNode, node),
    cached: opts.cached,
  });
  sim.run(opts.maxTicks ?? 400);
  return graph;
}

export function normalizeRendererGraphData(graphData = {}) {
  const rawNodes = Array.isArray(graphData.nodes) ? graphData.nodes : [];
  const rawLinks = Array.isArray(graphData.links) ? graphData.links : [];
  const seen = new Set();
  // Clone so layout coordinates never leak into the caller's graph; the
  // first occurrence of a duplicated id wins. Every node gets a finite start
  // so callers that read positions before a simulation runs never see NaN.
  const nodes = rawNodes
    .filter((node) => {
      if (!node?.id || seen.has(node.id)) return false;
      seen.add(node.id);
      return true;
    })
    .map((node) => ({
      ...node,
      x: Number.isFinite(node.x) ? node.x : 0,
      y: Number.isFinite(node.y) ? node.y : 0,
    }));
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const links = rawLinks
    .map((link) => {
      const sourceId = typeof link.source === 'object' ? link.source?.id : link.source;
      const targetId = typeof link.target === 'object' ? link.target?.id : link.target;
      const source = byId.get(sourceId);
      const target = byId.get(targetId);
      if (!source || !target) return null;
      return { ...link, source, target, sourceId, targetId };
    })
    .filter(Boolean);
  return { nodes, links };
}

export function computeRendererFitTransform(nodes = [], width = 0, height = 0, opts = {}) {
  const finiteNodes = (Array.isArray(nodes) ? nodes : [])
    .filter((node) => Number.isFinite(node.x) && Number.isFinite(node.y));
  const padding = Number.isFinite(opts.padding) ? opts.padding : 64;
  const minScale = Number.isFinite(opts.minScale) ? opts.minScale : 0.35;
  const maxScale = Number.isFinite(opts.maxScale) ? opts.maxScale : 1.15;
  if (!finiteNodes.length || width <= 0 || height <= 0) {
    return { x: width / 2, y: height / 2, k: 1 };
  }
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const node of finiteNodes) {
    minX = Math.min(minX, node.x);
    minY = Math.min(minY, node.y);
    maxX = Math.max(maxX, node.x);
    maxY = Math.max(maxY, node.y);
  }
  const graphW = Math.max(1, maxX - minX);
  const graphH = Math.max(1, maxY - minY);
  const scale = clamp(
    Math.min(
      Math.max(1, width - padding * 2) / graphW,
      Math.max(1, height - padding * 2) / graphH,
    ),
    minScale,
    maxScale,
  );
  const centerX = (minX + maxX) / 2;
  const centerY = (minY + maxY) / 2;
  return {
    x: width / 2 - centerX * scale,
    y: height / 2 - centerY * scale,
    k: scale,
  };
}

function buildRendererNeighborMap(links = []) {
  const map = new Map();
  const add = (a, b) => {
    if (!map.has(a)) map.set(a, new Set());
    map.get(a).add(b);
  };
  for (const link of links) {
    const source = link.sourceId ?? link.source?.id ?? link.source;
    const target = link.targetId ?? link.target?.id ?? link.target;
    if (!source || !target) continue;
    add(source, target);
    add(target, source);
  }
  return map;
}

// Drawing and picking must agree, especially for hubs on a phone.
function displayRadius(node, radius, zoom, local) {
  if (local) return Math.max(1.4 / zoom, radius);
  if (node.type === 'moc') return Math.max(6 / zoom, Math.min(7.5, radius * 0.9));
  return Math.max(clamp(radius * 0.4, 2, 3.5) / zoom, Math.min(4.5, radius * 0.72));
}

function overviewPadding(w, h) {
  return Math.min(64, Math.max(20, Math.min(w, h) * 0.055));
}

function buildLabelRankMap(nodes, local) {
  const members = new Map();
  if (!local) for (const node of nodes) {
    if (node.type === 'moc') continue;
    const topic = clusterKeyOf(node);
    members.set(topic, (members.get(topic) || 0) + 1);
  }
  const ranked = [...nodes]
    .map((node) => ({ node, score: labelScore(node) }))
    .sort((a, b) => (members.get(b.node.id) || 0) - (members.get(a.node.id) || 0) || b.score - a.score);
  return new Map(ranked.map(({ node }, index) => [node.id, index]));
}

// The island a group mostly lives on: members within ~2x the median
// distance from the group's centroid. Notes also filed under a far-away topic
// stay highlighted but do not drag the framing off the island.
function coreOf(members) {
  if (members.length < 4) return members;
  let cx = 0;
  let cy = 0;
  for (const node of members) { cx += node.x; cy += node.y; }
  cx /= members.length;
  cy /= members.length;
  const dist = members.map((node) => Math.hypot(node.x - cx, node.y - cy));
  const median = [...dist].sort((a, b) => a - b)[Math.floor(dist.length / 2)];
  const core = members.filter((_, i) => dist[i] <= median * 2.2 + 1);
  return core.length >= 3 ? core : members;
}

function focusFit(members, width, height) {
  return computeRendererFitTransform(members, width, height, {
    padding: Math.min(96, Math.max(32, Math.min(width, height) * 0.12)),
    minScale: MIN_ZOOM,
    maxScale: 1.8,
  });
}

function roundRect(ctx, x, y, w, h, r) {
  if (typeof ctx.roundRect === 'function') {
    ctx.roundRect(x, y, w, h, r);
    return;
  }
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

function safeRendererRadius(radiusForNode, node) {
  try {
    const radius = radiusForNode?.(node) ?? nodeRadius(node);
    return Number.isFinite(radius) ? clamp(radius, 3, 40) : nodeRadius(node);
  } catch {
    return nodeRadius(node);
  }
}

function safeRendererColor(colorForNode, node) {
  try {
    return colorForNode?.(node) || cssVar('--muted');
  } catch {
    return cssVar('--muted');
  }
}

function truncateGraphLabel(label) {
  const text = String(label || '');
  if (text.length <= 34) return text;
  return `${text.slice(0, 31).trimEnd()}…`;
}

export function graphNodeAriaLabel(node) {
  const title = String(node.title || node.id || 'Untitled note');
  if (node.type === 'moc') return `${title}, map of content`;
  if (node.localDepth === 0) return `${title}, current note`;
  return `${title}, memory note`;
}
