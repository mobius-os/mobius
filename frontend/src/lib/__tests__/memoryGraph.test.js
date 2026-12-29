// The memory graph projects and the Memory app share (src/memoryGraph).
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement as h } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { buildLocalGraphData, nodeRadius, shouldShowScreenLabel } from '../../memoryGraph/nodes.js'
import { createSimulation, graphSignature } from '../../memoryGraph/simulation.mjs'
import {
  MAX_ZOOM,
  MIN_ZOOM,
  overviewProjection,
  topicTransforms,
  projectNodes,
  overviewBridges,
  noteDetailLevels,
  detailOpacity,
  topicCaption,
  pinchRendererTransform,
  scaleRendererTransformAt,
} from '../../memoryGraph/viewport.mjs'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const {
  MemoryGraphRenderer, computeRendererFitTransform, layoutRendererGraphData, normalizeRendererGraphData,
} = await vite.ssrLoadModule('/src/memoryGraph/index.js')

test('the graph is a named canvas that keyboard and screen readers can use', () => {
  const html = renderToStaticMarkup(h(MemoryGraphRenderer, { graphData: { nodes: [], links: [] }, width: 400, height: 300 }))
  assert.match(html, /<canvas[^>]*role="application"/)
  assert.match(html, /aria-live="polite"/)
  assert.match(html, /aria-label="Graph zoom controls"/)
})

test('nodeRadius uses observed reads and ignores legacy importance metadata', () => {
  assert.equal(nodeRadius({ access_count: 0 }), 3.88)
  assert.equal(nodeRadius({ importance: 99, access_count: 0 }), 3.88)
  assert.ok(Math.abs(nodeRadius({ access_count: 7 }) - 7.72) < 1e-9)
})

test('nodeRadius applies the MOC multiplier', () => {
  assert.ok(Math.abs(nodeRadius({ type: 'moc', access_count: 0 }) - 5.1216) < 1e-9)
})

test('nodeRadius guards sparse and malformed node data', () => {
  assert.equal(nodeRadius(), 3.88)
  assert.equal(nodeRadius({ access_count: -2 }), 3.88)
  assert.equal(nodeRadius({ access_count: Infinity }), 3.88)
})

test('buildLocalGraphData returns a depth-limited neighborhood', () => {
  const graph = {
    nodes: [
      { id: 'a', title: 'A' },
      { id: 'b', title: 'B' },
      { id: 'c', title: 'C' },
      { id: 'd', title: 'D' },
      { id: 'e', title: 'E' },
      { id: 'f', title: 'F' },
    ],
    edges: [
      { source: 'a', target: 'b', kind: 'link' },
      { source: 'b', target: 'c', kind: 'link' },
      { source: 'c', target: 'd', kind: 'link' },
      { source: 'd', target: 'e', kind: 'link' },
      { source: 'e', target: 'f', kind: 'link' },
    ],
  }
  const oneHop = buildLocalGraphData(graph, 'a', 1)
  assert.deepEqual(oneHop.nodes.map((n) => n.id).sort(), ['a', 'b'])
  assert.equal(oneHop.nodes.find((n) => n.id === 'a').localDepth, 0)
  assert.equal(oneHop.nodes.find((n) => n.id === 'b').localDepth, 1)
  assert.equal(oneHop.nodes.every((n) => n.showLabelAlways), true)
  assert.deepEqual(oneHop.links.map((e) => `${e.source}-${e.target}`), ['a-b'])

  const capped = buildLocalGraphData(graph, 'a', 99)
  assert.deepEqual(capped.nodes.map((n) => n.id).sort(), ['a', 'b', 'c', 'd', 'e'])
  assert.equal(capped.links.length, 4)
})

test('screen labels keep global graph selective at low zoom', () => {
  assert.equal(shouldShowScreenLabel({ id: 'hub', type: 'moc' }, 0.2, 0, { mode: 'global', compact: true }), true)
  // Topic names may all show once zoom reaches the readable floor: the
  // renderer drops any label that would overlap another.
  assert.equal(shouldShowScreenLabel({ id: 'hub', type: 'moc' }, 0.2, 1, { mode: 'global', compact: true }), true)
  assert.equal(shouldShowScreenLabel({ id: 'hub', type: 'moc' }, 0.15, 1, { mode: 'global', compact: true }), false)
  assert.equal(shouldShowScreenLabel({ id: 'plain' }, 0.89, 0, { mode: 'global' }), false)
  assert.equal(shouldShowScreenLabel({ id: 'plain' }, 1.1, 5, { mode: 'global' }), true)
  assert.equal(shouldShowScreenLabel({ id: 'plain' }, 1.1, 6, { mode: 'global' }), false)
  assert.equal(shouldShowScreenLabel({ id: 'plain' }, 1.1, 1, { mode: 'global', compact: true }), true)
  assert.equal(shouldShowScreenLabel({ id: 'plain' }, 1.1, 2, { mode: 'global', compact: true }), false)
})

test('screen labels show local center and nearby nodes before distant nodes', () => {
  assert.equal(shouldShowScreenLabel({ id: 'center', localDepth: 0 }, 0.1, 99, { mode: 'local' }), true)
  assert.equal(shouldShowScreenLabel({ id: 'near', localDepth: 1 }, 0.72, 99, { mode: 'local' }), true)
  assert.equal(shouldShowScreenLabel({ id: 'far', localDepth: 2 }, 1.14, 0, { mode: 'local' }), false)
  assert.equal(shouldShowScreenLabel({ id: 'far', localDepth: 2 }, 1.15, 0, { mode: 'local' }), true)
})

test('screen labels keep local hubs labelled as navigation anchors when zoomed out', () => {
  // Below every local distance threshold (0.72 / 1.15 / 1.7) and outranked,
  // so only the hub guarantee can keep these labels on screen.
  assert.equal(shouldShowScreenLabel({ id: 'hub', type: 'moc', localDepth: 1 }, 0.5, 99, { mode: 'local' }), true)
  assert.equal(shouldShowScreenLabel({ id: 'hub', type: 'moc', localDepth: 2 }, 1.1, 99, { mode: 'local' }), true)
  assert.equal(shouldShowScreenLabel({ id: 'hub', type: 'moc', localDepth: 4 }, 0.2, 99, { mode: 'local', compact: true }), true)
  // Non-hubs at the same distance and zoom stay suppressed.
  assert.equal(shouldShowScreenLabel({ id: 'plain', localDepth: 1 }, 0.5, 99, { mode: 'local' }), false)
  assert.equal(shouldShowScreenLabel({ id: 'plain', localDepth: 4 }, 0.2, 99, { mode: 'local', compact: true }), false)
})

test('normalizeRendererGraphData clones nodes and drops dangling links', () => {
  const out = normalizeRendererGraphData({
    nodes: [
      { id: 'a', title: 'A' },
      { id: 'b', title: 'B', x: 12, y: -3 },
    ],
    links: [
      { source: 'a', target: 'b', kind: 'link' },
      { source: 'a', target: 'missing', kind: 'link' },
    ],
  }, 400, 300)

  assert.equal(out.nodes.length, 2)
  assert.equal(out.links.length, 1)
  assert.equal(out.links[0].source.id, 'a')
  assert.equal(out.links[0].target.id, 'b')
  assert.equal(out.nodes.find((n) => n.id === 'b').x, 12)
  assert.equal(Number.isFinite(out.nodes.find((n) => n.id === 'a').x), true)
})

test('computeRendererFitTransform centers finite graph bounds within limits', () => {
  const fit = computeRendererFitTransform([
    { id: 'a', x: -100, y: -50 },
    { id: 'b', x: 100, y: 50 },
  ], 400, 300, { padding: 40, minScale: 0.5, maxScale: 1.2 })

  assert.equal(fit.k <= 1.2, true)
  assert.equal(fit.k >= 0.5, true)
  assert.equal(Math.round(fit.x), 200)
  assert.equal(Math.round(fit.y), 150)
})

test('SVG graph layout is deterministic, finite, and does not mutate input', () => {
  const input = {
    nodes: Array.from({ length: 60 }, (_, index) => ({
      id: `node-${index}`,
      title: `Node ${index}`,
      type: index % 15 === 0 ? 'moc' : 'note',
      access_count: index % 10,
    })),
    links: Array.from({ length: 59 }, (_, index) => ({
      source: `node-${index}`,
      target: `node-${index + 1}`,
      kind: index % 8 === 0 ? 'moc' : 'link',
    })),
  }
  const snapshot = structuredClone(input)
  const first = layoutRendererGraphData(input, 960, 640, { mode: 'global' })
  const second = layoutRendererGraphData(input, 960, 640, { mode: 'global' })

  assert.deepEqual(input, snapshot)
  assert.equal(first.nodes.length, 60)
  assert.equal(first.links.length, 59)
  assert.deepEqual(
    first.nodes.map(({ x, y }) => [x, y]),
    second.nodes.map(({ x, y }) => [x, y]),
  )
  for (const node of first.nodes) {
    assert.equal(Number.isFinite(node.x), true, `${node.id} x`)
    assert.equal(Number.isFinite(node.y), true, `${node.id} y`)
  }
})

test('graph layout separates topics: members sit nearer their own topic than any other', () => {
  const topics = ['alpha', 'beta', 'gamma', 'delta']
  const nodes = []
  const links = []
  for (const topic of topics) {
    nodes.push({ id: topic, title: topic, type: 'moc' })
    for (let i = 0; i < 40; i += 1) {
      const id = `${topic}-${i}`
      nodes.push({ id, title: id, type: 'note', mocs: [topic] })
      links.push({ source: id, target: topic, kind: 'moc' })
      if (i) links.push({ source: id, target: `${topic}-${i - 1}`, kind: 'link' })
    }
  }
  // Cross-topic links that would collapse a naive layout into one ball.
  for (let i = 0; i < 40; i += 3) {
    links.push({ source: `alpha-${i}`, target: `beta-${i}`, kind: 'link' })
    links.push({ source: `gamma-${i}`, target: `delta-${i}`, kind: 'link' })
    links.push({ source: `beta-${i}`, target: `gamma-${(i + 7) % 40}`, kind: 'link' })
  }
  const out = layoutRendererGraphData({ nodes, links }, 960, 640, { mode: 'global' })
  const centroid = (topic) => {
    const members = out.nodes.filter((node) => (node.mocs?.[0] || node.id) === topic)
    return {
      x: members.reduce((sum, node) => sum + node.x, 0) / members.length,
      y: members.reduce((sum, node) => sum + node.y, 0) / members.length,
    }
  }
  const centers = Object.fromEntries(topics.map((topic) => [topic, centroid(topic)]))
  let nearestOwn = 0
  for (const node of out.nodes) {
    const own = node.mocs?.[0] || node.id
    const distance = (topic) => Math.hypot(node.x - centers[topic].x, node.y - centers[topic].y)
    if (topics.every((topic) => topic === own || distance(own) < distance(topic))) nearestOwn += 1
  }
  assert.ok(nearestOwn / out.nodes.length > 0.97, `only ${nearestOwn}/${out.nodes.length} nodes sit with their topic`)
})

test('graph layout scales to large graphs and reuses cached positions', () => {
  const nodes = Array.from({ length: 1500 }, (_, index) => ({
    id: `n${index}`,
    type: index % 100 === 0 ? 'moc' : 'note',
    mocs: index % 100 === 0 ? [] : [`n${Math.floor(index / 100) * 100}`],
  }))
  const links = nodes.slice(1).map((node, index) => ({ source: node.id, target: `n${index}`, kind: 'link' }))
  const started = performance.now()
  const graph = normalizeRendererGraphData({ nodes, links })
  const sim = createSimulation(graph.nodes, graph.links, { mode: 'global' })
  sim.tick(20)
  const perTick = (performance.now() - started) / 20
  assert.ok(perTick < 60, `tick took ${perTick.toFixed(1)}ms`)

  sim.run(400)
  const cached = sim.positions()
  const warm = createSimulation(normalizeRendererGraphData({ nodes, links }).nodes, graph.links, { mode: 'global', cached })
  assert.equal(warm.alpha, 0, 'an unchanged graph starts settled from the cache')
  assert.equal(warm.nodes[7].x, cached.get('n7').x)

  const grown = normalizeRendererGraphData({ nodes: [...nodes, { id: 'new', mocs: ['n0'] }], links })
  const partial = createSimulation(grown.nodes, grown.links, { mode: 'global', cached })
  assert.ok(partial.alpha > 0 && partial.alpha < 0.5, 'a new note warm-starts instead of a full re-layout')
  assert.equal(graphSignature(graph.nodes, graph.links), graphSignature(warm.nodes, graph.links))
  assert.notEqual(graphSignature(graph.nodes, graph.links), graphSignature(grown.nodes, grown.links))
})

test('graph normalization drops duplicate ids and their ambiguous links', () => {
  const graph = normalizeRendererGraphData({
    nodes: [
      { id: 'stable', title: 'First' },
      { id: 'stable', title: 'Duplicate' },
      { id: 'other', title: 'Other' },
    ],
    links: [
      { source: 'stable', target: 'other' },
      { source: 'missing', target: 'other' },
    ],
  }, 800, 600)

  assert.deepEqual(graph.nodes.map((node) => node.title), ['First', 'Other'])
  assert.equal(graph.links.length, 1)
})

test('anchored zoom keeps the graph point under the chosen screen point', () => {
  const start = { x: 40, y: -10, k: 0.5 }
  const anchor = { x: 140, y: 90 }
  const next = scaleRendererTransformAt(start, anchor, 1.25)

  assert.equal((anchor.x - start.x) / start.k, (anchor.x - next.x) / next.k)
  assert.equal((anchor.y - start.y) / start.k, (anchor.y - next.y) / next.k)
})

test('pinch zoom follows both finger spread and moving centroid', () => {
  const next = pinchRendererTransform(
    { x: 0, y: 0, k: 1 },
    { x: 100, y: 100 },
    { x: 120, y: 90 },
    2,
  )

  assert.deepEqual(next, { x: -80, y: -110, k: 2 })
})

test('pinch zoom remains inside the graph zoom range', () => {
  const center = { x: 0, y: 0 }
  assert.equal(pinchRendererTransform({ x: 0, y: 0, k: 1 }, center, center, 100).k, MAX_ZOOM)
  assert.equal(pinchRendererTransform({ x: 0, y: 0, k: 1 }, center, center, 0).k, MIN_ZOOM)
})

test('overview adapts to a tall or wide pane without changing stored positions', () => {
  const nodes = Array.from({ length: 10 }, (_, i) => ({ x: i * 100, y: -i * 100 }))
  const phone = overviewProjection(nodes, 400, 760, 20)
  const wide = overviewProjection(nodes, 1000, 500, 20)
  assert.equal(phone.x, 1)
  assert.ok(phone.y > 1.7)
  assert.ok(wide.x > 2)
  assert.equal(wide.y, 1)
  assert.deepEqual(nodes.at(-1), { x: 900, y: -900 })
  assert.deepEqual(overviewProjection(nodes.slice(0, 2), 400, 760, 20), { x: 1, y: 1 })
})

test('overview bridges prefer well-connected notes, bounding dense pairs in both directions', () => {
  const a = { id: 'a', topic: 'A' }
  const b = id => ({ id, topic: 'B' })
  const links = [{ s: a, t: b('b1') }, { s: a, t: b('b2') }, { s: b('b3'), t: a },
    { s: a, t: a, sameCluster: true }, { s: a, t: { id: 'c', topic: 'C' } }]
  const degree = { b1: 1, b2: 3, b3: 5 }
  const bridges = overviewBridges(links, node => node.topic, new Map(), id => degree[id] || 0)
  assert.deepEqual([...bridges], [links[2], links[1], links[4]])
  assert.equal(links.length, 5)
})

test('overview captions keep complete phrases and short names', () => {
  assert.equal(topicCaption('Reading'), 'Reading')
  assert.equal(topicCaption('The weekly garden log'), 'Weekly garden log')
  assert.equal(topicCaption('Cooking & baking basics'), 'Cooking')
  assert.equal(topicCaption('Repairing old bikes'), 'Repairing old bikes')
  assert.equal(topicCaption('Garden planning for vegetable beds'), 'Garden planning')
})

test('wide, portrait and short panes spread topics without flattening their shapes', () => {
  const square = [{ x: 0, y: 0 }, { x: 80, y: 0 }, { x: 0, y: 80 }, { x: 80, y: 80 }]
  const nodes = [...square, ...square.map(({ x, y }) => ({ x: x + 1200, y: y + 1200 }))]
  const sim = { nodes, clusterKeys: ['a', 'b'], clusterOf: [0, 0, 0, 0, 1, 1, 1, 1] }
  const graph = { nodes: nodes.map(node => ({ ...node })) }
  for (const [width, height] of [[1318, 614], [390, 708], [844, 279]]) {
    const transforms = topicTransforms(sim, width, height, 20)
    projectNodes({ sim, graph, transforms })
    const [a, b, c, , d] = graph.nodes
    assert.ok(Math.abs((b.x - a.x) - (c.y - a.y)) < 1e-8)
    assert.equal(b.y, a.y)
    assert.equal(c.x, a.x)
    assert.equal(d.x - a.x > d.y - a.y, width > height)
    assert.deepEqual(nodes[4], { x: 1200, y: 1200 })
  }
})

test('the overview keeps each topic and its largest notes, then reveals smaller notes on zoom', () => {
  const sim = {
    nodes: Array.from({ length: 11 }, (_, i) => ({ id: i, type: i === 0 ? 'moc' : 'note' })),
    radii: [3, 4, 5, 6, 8, 8, 9, 10, 11, 12, 3],
    clusterOf: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1],
    clusterKeys: ['large', 'small'],
  }
  const levels = noteDetailLevels(sim, new Map([[5, new Set([0, 8])]]))
  const visible = zoom => sim.nodes.filter(n => detailOpacity(levels.get(n.id), zoom)).map(n => n.id)
  assert.deepEqual(visible(1), [0, 5, 6, 7, 8, 9, 10])
  assert.ok(visible(1.6).length > visible(1).length)
  assert.ok(visible(1.6).length < visible(2.6).length)
  assert.equal(visible(2.6).length, sim.nodes.length)
  assert.equal(detailOpacity(levels.get(1), 0.8), 0)
  const halfway = detailOpacity(levels.get(1), levels.get(1) + 0.1)
  assert.ok(halfway > 0 && halfway < 1)
  assert.equal(detailOpacity(levels.get(1), 1.4, true), 1)
  assert.equal(detailOpacity(levels.get(1), 1, true), 0)
})

test('cross-topic links favour endpoints available without zooming', () => {
  const hub = { topic: 'A', id: 'a' }
  const links = [1, 2, 3].map(id => ({ s: hub, t: { id, topic: 'B' } }))
  const bridges = overviewBridges(links, n => n.topic, new Map([[1, 1.8], [2, 1.4]]))
  assert.deepEqual([...bridges], [links[2], links[1]])
})
