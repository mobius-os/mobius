import test from 'node:test'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import assert from 'node:assert/strict'
import {
  POINTER_SLOP, HELD_MOVE_PX, PRESS_HOLD_MS,
  PRE_HOLD_MOVE_PX, RELEASE_IN_PLACE_PX,
  HYSTERESIS_PX, ROOT_EDGE_PX, CARET_W, CARET_H, CENTER_INSET, DRAWER_EXIT_PX,
  CHIP_MOUSE_DX, CHIP_MOUSE_DY, CHIP_TOUCH_ABOVE,
  EDGE_BAND_MIN, EDGE_BAND_FRACTION,
  passedSlop, touchTabMoveIntent, drawerRowMoveIntent, releasedInPlace, chipOffset,
  crossedDrawerExit, edgeBands, edgePreviewRect, caretZone, edgeZone, centerZone,
  rootEdgeZone, hitTest, zoneTarget, releaseZone, zoneEq, buildScene,
} from '../dragController.js'
import * as paneModel from '../paneModel.js'
import { STRIP_H } from '../paneModel.js'

// A scene helper: a list of panes + the ambient flags hitTest reads. canSplit
// defaults to all-true so edge suppression is opt-in per test.
function pane(paneId, rect, opts = {}) {
  return {
    paneId,
    rect,
    stripRect: opts.stripRect || { x: rect.x, y: rect.y, w: rect.w, h: STRIP_H },
    tabs: opts.tabs || [],
    canSplit: { left: true, right: true, top: true, bottom: true, ...(opts.canSplit || {}) },
  }
}
function scene(panes, opts = {}) {
  return {
    contentRect: opts.contentRect || { x: 0, y: 0, w: 1000, h: 800 },
    mode: opts.mode || 'wide',
    allowRootEdge: opts.allowRootEdge || false,
    source: opts.source || null,
    panes,
    rootCanSplit: { left: true, right: true, top: true, bottom: true, ...(opts.rootCanSplit || {}) },
  }
}

// ── Threshold predicates ─────────────────────────────────────────────────────

test('passedSlop arms only past the slop radius', () => {
  assert.equal(passedSlop(POINTER_SLOP, 0), false) // exactly at slop is not past
  assert.equal(passedSlop(POINTER_SLOP + 0.1, 0), true)
  assert.equal(passedSlop(4, 4), true) // hypot 5.66 > 5
  assert.equal(passedSlop(3, 3), false) // hypot 4.24 < 5
})

test('touchTabMoveIntent reserves every pre-hold tab move for scrolling', () => {
  assert.equal(touchTabMoveIntent(8, 0), 'pending')
  assert.equal(touchTabMoveIntent(0, 8.1), 'scroll', 'vertical jitter does not bypass the hold')
  assert.equal(touchTabMoveIntent(8.1, 0), 'scroll', 'horizontal pull scrolls over a tab body')
  assert.equal(PRE_HOLD_MOVE_PX, 8)
})

test('an Apps-row icon pans its row on a sideways mouse drag and lifts when moved off it', () => {
  const strip = { strip: true }
  assert.equal(drawerRowMoveIntent(0, 0, strip), 'pending', 'a click has no drag owner')
  assert.equal(drawerRowMoveIntent(POINTER_SLOP, 0, strip), 'pending', 'exact slop is pending')
  assert.equal(drawerRowMoveIntent(0, POINTER_SLOP, strip), 'pending', 'vertical boundary is the same')
  assert.equal(drawerRowMoveIntent(0, POINTER_SLOP + 0.1, strip), 'workspace')
  assert.equal(drawerRowMoveIntent(POINTER_SLOP + 0.1, 0, strip), 'yield')
  assert.equal(drawerRowMoveIntent(3, 0, strip), 'pending')
  assert.equal(drawerRowMoveIntent(9, 2, strip), 'yield', 'sideways right pans the row')
  assert.equal(drawerRowMoveIntent(-9, 2, strip), 'yield', 'sideways left pans the row')
  assert.equal(drawerRowMoveIntent(2, 9, strip), 'workspace', 'moving off the row lifts the icon')
  assert.equal(drawerRowMoveIntent(0, 8, strip), 'workspace', 'the first vertical lift owns later turns')
  assert.equal(drawerRowMoveIntent(22, 8, strip), 'yield',
    'a later direction is different, so both handlers must latch their first decision')
  assert.equal(drawerRowMoveIntent(8, 0, strip), 'yield', 'a first horizontal move owns later turns')
  assert.equal(drawerRowMoveIntent(HELD_MOVE_PX + 1, 2, { ...strip, isTouch: true, held: true }), 'workspace',
    'a held touch still lifts the icon')
})

test('Apps-row mouse pan is directional and yields rightward lift at the start or without overflow', () => {
  const row = { scrollWidth: 500, clientWidth: 200, scrollLeft: 100 }
  const intent = (dx, dy = 0) => drawerRowMoveIntent(dx, dy, { strip: true, stripScroll: row })
  assert.equal(intent(9), 'yield')
  assert.equal(intent(-9), 'yield')
  row.scrollLeft = 0
  assert.equal(intent(9), 'workspace', 'rightward cannot pan past the start')
  assert.equal(intent(-9), 'yield', 'leftward still pans from the start')
  row.scrollLeft = 300
  assert.equal(intent(-9), 'cancel', 'leftward cannot pan past the end')
  assert.equal(intent(9), 'yield', 'rightward pans from the end')
  row.scrollWidth = row.clientWidth
  row.scrollLeft = 0
  assert.equal(intent(9), 'workspace', 'no overflow retains workspace lift')
  assert.equal(intent(-9), 'cancel', 'no overflow has no leftward pan')
  assert.equal(intent(0, 9), 'workspace', 'vertical lift does not depend on overflow')
})

test('drawerRowMoveIntent resolves one gesture without competing owners', () => {
  const touchPin = { isTouch: true, pinned: true }
  assert.equal(drawerRowMoveIntent(2, 2, touchPin), 'pending')
  assert.equal(drawerRowMoveIntent(0, 9, touchPin), 'yield',
    'vertical movement before the hold keeps native momentum scrolling')
  assert.equal(drawerRowMoveIntent(9, 0, touchPin), 'yield',
    'horizontal movement before the hold returns to drawer swipe')
  assert.equal(drawerRowMoveIntent(0, 9, { isTouch: true }), 'yield',
    'an unpinned row keeps native momentum scrolling')
  assert.equal(drawerRowMoveIntent(0, HELD_MOVE_PX + 1, { ...touchPin, held: true }), 'reorder')
  for (const lean of [HELD_MOVE_PX + 1, -HELD_MOVE_PX - 1]) {
    assert.equal(drawerRowMoveIntent(lean, 0, { ...touchPin, held: true }), 'reorder',
      'a thumb that sets off sideways can still move a pin up or down')
    assert.equal(drawerRowMoveIntent(lean, 0, { isTouch: true, held: true }),
      lean > 0 ? 'workspace' : 'cancel', 'any other row lifts outward')
  }
  assert.equal(drawerRowMoveIntent(0, HELD_MOVE_PX + 1, { isTouch: true, held: true }), 'cancel',
    'an unpinned row cannot enter the reorder branch')
  assert.equal(drawerRowMoveIntent(0, 6, { pinned: true }), 'reorder',
    'mouse rows use ordinary drag slop without a hold')
})

test('a pinned press tolerates the same wobble as any row before its hold', () => {
  for (const pinned of [true, false]) {
    assert.equal(drawerRowMoveIntent(0, PRE_HOLD_MOVE_PX, { isTouch: true, pinned }), 'pending')
    assert.equal(drawerRowMoveIntent(0, PRE_HOLD_MOVE_PX + 1, { isTouch: true, pinned }), 'yield')
  }
  assert.equal(drawerRowMoveIntent(0, HELD_MOVE_PX + 1, {
    isTouch: true, pinned: true, held: true,
  }), 'reorder', 'a deliberate stationary hold still reorders')
})

test('releasedInPlace is true only within the release radius', () => {
  assert.equal(releasedInPlace(RELEASE_IN_PLACE_PX, 0), true)
  assert.equal(releasedInPlace(RELEASE_IN_PLACE_PX + 0.1, 0), false)
})

test('a hold opens actions at 200ms and a settling finger does not leave them', () => {
  assert.equal(PRESS_HOLD_MS, 200, 'short enough to feel immediate, long enough not to be a tap')
  const held = { held: true, isTouch: true, pinned: true }
  assert.equal(drawerRowMoveIntent(0, HELD_MOVE_PX, held), 'pending')
  assert.equal(drawerRowMoveIntent(HELD_MOVE_PX + 1, 0, held), 'reorder')
})

test('chipOffset floats above a touch point and trails a mouse', () => {
  assert.deepEqual(chipOffset({ x: 100, y: 200 }, false), {
    left: 100 + CHIP_MOUSE_DX, top: 200 + CHIP_MOUSE_DY,
  })
  assert.deepEqual(chipOffset({ x: 100, y: 200 }, true), {
    left: 100 + CHIP_MOUSE_DX, top: 200 - CHIP_TOUCH_ABOVE,
  })
})

test('crossedDrawerExit fires only past the 24px glide threshold', () => {
  assert.equal(crossedDrawerExit(300, 280), false) // 20px past
  assert.equal(crossedDrawerExit(305, 280), true) // 25px past
  assert.equal(DRAWER_EXIT_PX, 24)
})

// ── Edge band geometry ───────────────────────────────────────────────────────

test('edgeBands are an uncapped proportional quarter above the floor', () => {
  assert.equal(EDGE_BAND_FRACTION, 0.25)
  // Tiny pane → both bands at the 40px floor.
  assert.deepEqual(edgeBands({ x: 0, y: 0, w: 100, h: 100 }), { w: EDGE_BAND_MIN, h: EDGE_BAND_MIN })
  // Huge pane → a proportional quarter, NO fixed pixel cap (uncapped: the old
  // 110/96 caps turned a wide pane's edge into a narrow precision target).
  assert.deepEqual(edgeBands({ x: 0, y: 0, w: 4000, h: 4000 }), { w: 1000, h: 1000 })
  // Typical desktop pane → a quarter on each axis, leaving 50% for center join.
  const b = edgeBands({ x: 0, y: 0, w: 1280, h: 900 })
  assert.ok(Math.abs(b.w - 320) < 1e-9 && Math.abs(b.h - 225) < 1e-9)
})

test('edgePreviewRect halves the pane minus the divider gap', () => {
  const r = { x: 10, y: 20, w: 407, h: 600 }
  const left = edgePreviewRect(r, 'left')
  const right = edgePreviewRect(r, 'right')
  assert.equal(left.x, 10)
  assert.equal(left.w, (407 - paneModel.PANE_GAP) / 2)
  assert.equal(right.x, 10 + 407 - (407 - paneModel.PANE_GAP) / 2)
  const top = edgePreviewRect(r, 'top')
  assert.equal(top.h, (600 - paneModel.PANE_GAP) / 2)
})

// ── Strip caret ──────────────────────────────────────────────────────────────

test('caretZone lands the index by tab midpoints', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 }, {
    tabs: [{ key: 'a', left: 10, right: 90 }, { key: 'b', left: 90, right: 170 }],
  })
  // Left of the first tab's midpoint (50) → before index 0.
  assert.equal(caretZone({ x: 20, y: 5 }, p).index, 0)
  // Between the two midpoints (50 and 130) → index 1.
  assert.equal(caretZone({ x: 100, y: 5 }, p).index, 1)
  // Past the last midpoint → append at index 2.
  assert.equal(caretZone({ x: 300, y: 5 }, p).index, 2)
  // The caret preview is the thin tall bar.
  const z = caretZone({ x: 20, y: 5 }, p)
  assert.equal(z.rect.w, CARET_W)
  assert.equal(z.rect.h, CARET_H)
})

test('caretZone on an empty strip appends at index 0', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 }, { tabs: [] })
  assert.equal(caretZone({ x: 200, y: 5 }, p).index, 0)
})

// ── hitTest: precedence ──────────────────────────────────────────────────────

test('strip caret beats every other zone at overlapping coordinates', () => {
  // A point in the top-left corner is simultaneously over the strip AND in the
  // outer root-edge band AND in the pane edge bands. Strip must win.
  const p = pane('p0', { x: 8, y: 8, w: 984, h: 784 }, {
    tabs: [{ key: 'a', left: 12, right: 80 }],
  })
  const s = scene([p], { allowRootEdge: true })
  const z = hitTest({ x: 12, y: 12 }, s)
  assert.equal(z.type, 'strip')
})

test('a shell-level Builder strip aligned to content still owns its caret preview', () => {
  const p = pane('p0', { x: 0, y: 0, w: 426, h: 768 }, {
    stripRect: { x: 0, y: 0, w: 426, h: 34 },
    tabs: [
      { key: 'chat:a', left: 9, right: 142 },
      { key: 'app:62', left: 173, right: 215 },
    ],
  })
  const z = hitTest({ x: 200, y: 17 }, scene([p], { mode: 'phone' }))
  assert.equal(z.type, 'strip')
  assert.equal(z.paneId, 'p0')
  assert.equal(z.index, 2)
  assert.equal(z.rect.y, 5, 'caret stays aligned to the measured shell strip')
})

test('root edge beats a pane edge, and only when fine pointers allow it', () => {
  const p = pane('p0', { x: 8, y: 8, w: 984, h: 784 })
  // Below the strip, in the outer 16px on the left, in the left pane-edge band.
  const point = { x: 12, y: 400 }
  const withRoot = hitTest(point, scene([p], { allowRootEdge: true }))
  assert.equal(withRoot.type, 'root-edge')
  assert.equal(withRoot.edge, 'left')
  const withoutRoot = hitTest(point, scene([p], { allowRootEdge: false }))
  assert.equal(withoutRoot.type, 'edge')
  assert.equal(withoutRoot.edge, 'left')
})

test('pane edge beats center; center is the interior fallback', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 })
  const s = scene([p])
  // In the left band, below the strip → edge left.
  assert.equal(hitTest({ x: 10, y: 300 }, s).type, 'edge')
  // Dead center → center.
  const c = hitTest({ x: 200, y: 300 }, s)
  assert.equal(c.type, 'center')
  assert.equal(c.rect.x, CENTER_INSET)
})

// ── hitTest: corner disambiguation ───────────────────────────────────────────

test('corners resolve by greater normalized penetration', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 })
  const s = scene([p])
  // (5, 585): deeper into the left band than the bottom band → left.
  assert.equal(hitTest({ x: 5, y: 585 }, s).edge, 'left')
  // (40, 595): deeper into the bottom band than the left band → bottom.
  assert.equal(hitTest({ x: 40, y: 595 }, s).edge, 'bottom')
})

// ── hitTest: hysteresis ──────────────────────────────────────────────────────

test('an owning edge holds until the pointer is 10px past its band boundary', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 }) // left band = 100px (0.25)
  const s = scene([p])
  const prev = { type: 'edge', paneId: 'p0', edge: 'left' }
  // 2px past the 100px boundary — inside the 10px hysteresis margin → stays left.
  assert.equal(hitTest({ x: 102, y: 300 }, s, prev).edge, 'left')
  // 12px past — beyond the margin → drops to center.
  assert.equal(hitTest({ x: 112, y: 300 }, s, prev).type, 'center')
})

test('an owning center makes a new edge earn 10px of penetration before it flips', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 }) // left band = 100px (0.25)
  const s = scene([p])
  const prev = { type: 'center', paneId: 'p0' }
  // Just inside the band (3px penetration) — center still owns.
  assert.equal(hitTest({ x: 97, y: 300 }, s, prev).type, 'center')
  // Well inside the band — edge takes over.
  assert.equal(hitTest({ x: 20, y: 300 }, s, prev).edge, 'left')
})

test('a previous root-edge owner widens the root band by the hysteresis margin', () => {
  const p = pane('p0', { x: 8, y: 8, w: 984, h: 784 })
  const s = scene([p], { allowRootEdge: true })
  const prev = { type: 'root-edge', edge: 'left' }
  // 20px in — past the 16px band but within 16+10 → still root-edge under owner.
  const z = rootEdgeZone({ x: 20, y: 400 }, s, prev)
  assert.equal(z.type, 'root-edge')
  // Fresh (no owner) at 20px in → no root zone.
  assert.equal(rootEdgeZone({ x: 20, y: 400 }, s, null), null)
})

// ── hitTest: cap / min suppression (shared canSplit) ─────────────────────────

test('an edge whose canSplit is false never lights; the drop degrades to center', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 }, { canSplit: { left: false } })
  const s = scene([p])
  // Deep in the (now-suppressed) left band → falls through to center.
  assert.equal(hitTest({ x: 10, y: 300 }, s).type, 'center')
  // The still-allowed right band lights normally.
  assert.equal(hitTest({ x: 395, y: 300 }, s).edge, 'right')
})

test('root-edge suppression respects rootCanSplit per edge', () => {
  const p = pane('p0', { x: 8, y: 8, w: 984, h: 784 })
  const s = scene([p], { allowRootEdge: true, rootCanSplit: { left: false } })
  // Left root split suppressed → the point falls to the pane's left edge.
  const z = hitTest({ x: 12, y: 400 }, s)
  assert.equal(z.type, 'edge')
  assert.equal(z.edge, 'left')
})

// ── hitTest: mode (phone only splits top/bottom) ─────────────────────────────

test('phone mode arms only top/bottom edges', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 })
  const s = scene([p], { mode: 'phone' })
  // A left-band point on a phone → no side split → center.
  assert.equal(hitTest({ x: 10, y: 300 }, s).type, 'center')
  // A top-band point below the strip → top split.
  assert.equal(hitTest({ x: 200, y: STRIP_H + 12 }, s).edge, 'top')
})

// ── Self-drop no-ops ─────────────────────────────────────────────────────────

test('a single-tab source pane offers no edge split of itself', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 })
  const s = scene([p], { source: { key: 'chat:1', paneId: 'p0', paneTabCount: 1 } })
  // The lone tab dropped back on its own edge would be a no-op → center-suppressed too.
  assert.equal(hitTest({ x: 10, y: 300 }, s), null) // own pane, single tab, no zone
})

test('a multi-tab source pane still offers an edge split of itself', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 })
  const s = scene([p], { source: { key: 'chat:1', paneId: 'p0', paneTabCount: 2 } })
  assert.equal(hitTest({ x: 10, y: 300 }, s).edge, 'left')
})

test('center never lights over the source pane', () => {
  const p0 = pane('p0', { x: 0, y: 0, w: 400, h: 600 })
  const p1 = pane('p1', { x: 407, y: 0, w: 400, h: 600 })
  const s = scene([p0, p1], { source: { key: 'chat:1', paneId: 'p0', paneTabCount: 2 } })
  // Dead center of the SOURCE pane → no join zone.
  assert.equal(hitTest({ x: 200, y: 300 }, s), null)
  // Dead center of the OTHER pane → join.
  assert.equal(hitTest({ x: 607, y: 300 }, s).type, 'center')
})

// ── tab-count-independent joins ─────────────────────────────────────────────

test('a pane with more than six tabs still offers center and strip joins', () => {
  const many = pane('p0', { x: 0, y: 0, w: 400, h: 600 }, {
    tabs: Array.from({ length: 9 }, (_, i) => ({
      key: `chat:${i}`,
      left: i * 40,
      right: (i + 1) * 40,
    })),
  })
  const s = scene([many], { source: { key: 'chat:new', paneId: null, paneTabCount: 0 } })
  assert.equal(hitTest({ x: 200, y: 300 }, s).type, 'center')
  assert.equal(hitTest({ x: 40, y: 5 }, s).type, 'strip')
})

// ── caret hysteresis (jitter damping at a tab midpoint) ──────────────────────

test('caret index holds through midpoint jitter within the hysteresis margin', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 }, {
    tabs: [{ key: 'a', left: 0, right: 100 }, { key: 'b', left: 100, right: 200 }],
  })
  // Owner index 0 (before tab a). Nudging 4px past tab-a's midpoint (50) → still 0.
  const prev = { type: 'strip', paneId: 'p0', index: 0 }
  assert.equal(caretZone({ x: 54, y: 5 }, p, prev).index, 0)
  // 12px past the midpoint (beyond HYSTERESIS_PX) → flips to 1.
  assert.equal(caretZone({ x: 62, y: 5 }, p, prev).index, 1)
})

// ── root-edge hysteresis widens only the SAME edge ───────────────────────────

test('root-edge hysteresis widens only the previously-owned edge', () => {
  const p = pane('p0', { x: 8, y: 8, w: 984, h: 784 })
  const s = scene([p], { allowRootEdge: true })
  // Owner = left root edge. A point 22px in on the LEFT stays left (16+10 band).
  const prevLeft = { type: 'root-edge', edge: 'left' }
  assert.equal(rootEdgeZone({ x: 22, y: 400 }, s, prevLeft).edge, 'left')
  // The SAME 22px-in point on the RIGHT is NOT widened by a left owner → no zone.
  assert.equal(rootEdgeZone({ x: 1000 - 22, y: 400 }, s, prevLeft), null)
})

// ── zoneTarget mapping (drop → exactly one reducer target) ───────────────────

test('zoneTarget maps each zone kind to one MOVE_TAB target', () => {
  assert.deepEqual(zoneTarget({ type: 'edge', paneId: 'p1', edge: 'right' }), { paneId: 'p1', edge: 'right' })
  assert.deepEqual(zoneTarget({ type: 'root-edge', edge: 'top' }), { root: true, edge: 'top' })
  assert.deepEqual(zoneTarget({ type: 'strip', paneId: 'p2', index: 3 }), { paneId: 'p2', index: 3 })
  assert.deepEqual(zoneTarget({ type: 'center', paneId: 'p0' }), { paneId: 'p0' })
  assert.equal(zoneTarget(null), null)
})

test('zoneEq compares structural identity, not rects', () => {
  assert.ok(zoneEq(
    { type: 'edge', paneId: 'p0', edge: 'left', rect: { x: 0 } },
    { type: 'edge', paneId: 'p0', edge: 'left', rect: { x: 99 } },
  ))
  assert.ok(!zoneEq(
    { type: 'edge', paneId: 'p0', edge: 'left' },
    { type: 'edge', paneId: 'p0', edge: 'right' },
  ))
  assert.ok(!zoneEq({ type: 'strip', paneId: 'p0', index: 1 }, { type: 'strip', paneId: 'p0', index: 2 }))
  assert.ok(!zoneEq(null, { type: 'center', paneId: 'p0' }))
})

// ── buildScene: shares the real canSplit / canRootSplit predicates ───────────

function twoChatPanes(a, b) {
  let ws = paneModel.seedFromFlatTabs([{ kind: 'chat', id: a }, { kind: 'chat', id: b }])
  ws = paneModel.moveTab(ws, `chat:${b}`, { root: true, edge: 'right' })
  return paneModel.focusPane(ws, 'p0')
}

test('buildScene projects panes and evaluates the shared feasibility predicates', () => {
  const ws = twoChatPanes('1', '2')
  const content = { x: 0, y: 0, w: 1400, h: 900 }
  const proj = paneModel.projectLayout(ws, 'wide', content)
  const measure = (paneId) => ({
    rect: { x: 0, y: 0, w: 700, h: STRIP_H },
    tabs: [{ key: `chat:${paneId === 'p0' ? '1' : '2'}`, left: 0, right: 60 }],
  })
  const s = buildScene(ws, proj, 'wide', content, null, true, measure)
  assert.equal(s.panes.length, 2)
  // A roomy wide layout can split further on every edge.
  assert.deepEqual(s.panes[0].canSplit, { left: true, right: true, top: true, bottom: true })
  // The root can still be wrapped (depth 1 → 2, leaves 2 → 3).
  assert.equal(s.rootCanSplit.left, true)
  // Tab measurement flowed through.
  assert.equal(s.panes[0].tabs[0].right, 60)
})

test('buildScene suppresses root split at the depth cap', () => {
  // A depth-2, 4-leaf tree: row(p0, col(...)) already at MAX_DEPTH.
  let ws = paneModel.seedFromFlatTabs([
    { kind: 'chat', id: '1' }, { kind: 'chat', id: '2' },
    { kind: 'chat', id: '3' }, { kind: 'chat', id: '4' },
  ])
  ws = paneModel.moveTab(ws, 'chat:2', { root: true, edge: 'right' })
  ws = paneModel.moveTab(ws, 'chat:3', { paneId: 'p1', edge: 'bottom' })
  ws = paneModel.moveTab(ws, 'chat:4', { paneId: 'p0', edge: 'bottom' })
  const content = { x: 0, y: 0, w: 1600, h: 1000 }
  const proj = paneModel.projectLayout(ws, 'wide', content)
  const s = buildScene(ws, proj, 'wide', content, null, true)
  // No root split possible — the tree is already as deep and as wide as allowed.
  assert.deepEqual(s.rootCanSplit, { left: false, right: false, top: false, bottom: false })
})

test('buildScene canRootSplit matches paneModel.canRootSplit directly', () => {
  const ws = twoChatPanes('1', '2')
  const content = { x: 0, y: 0, w: 1400, h: 900 }
  for (const edge of ['left', 'right', 'top', 'bottom']) {
    assert.equal(
      buildScene(
        ws, paneModel.projectLayout(ws, 'wide', content),
        'wide', content, null, true,
      ).rootCanSplit[edge],
      paneModel.canRootSplit(ws, edge, 'wide', content),
    )
  }
})

test('canRootSplit refuses a side split on a phone', () => {
  const ws = twoChatPanes('1', '2')
  const content = { x: 0, y: 0, w: 412, h: 760 }
  assert.equal(paneModel.canRootSplit(ws, 'left', 'phone', content), false)
  assert.equal(paneModel.canRootSplit(ws, 'right', 'phone', content), false)
  // Top/bottom can still stack if the halves clear the min height.
  assert.equal(paneModel.canRootSplit(ws, 'top', 'phone', content), true)
})

// ── root-edge orthogonal-axis gate (a point must be INSIDE the content box) ───

test('root-edge does not arm for a point outside the content box on the other axis', () => {
  const p = pane('p0', { x: 8, y: 8, w: 984, h: 784 })
  const s = scene([p], { allowRootEdge: true }) // content { x:0, y:0, w:1000, h:800 }
  // 8px shy of the LEFT edge but ABOVE the content (level with the header) — not
  // a left-split target: it is outside the box on the vertical axis.
  assert.equal(rootEdgeZone({ x: 8, y: -5 }, s, null), null)
  assert.equal(hitTest({ x: 8, y: -5 }, s, null), null)
  // The same horizontal offset, INSIDE the box vertically, DOES arm a left split.
  assert.equal(rootEdgeZone({ x: 8, y: 400 }, s, null).edge, 'left')
})

// ── hysteresis flips at EXACTLY 10px across every zone family ─────────────────

test('a caret crossing commits at exactly HYSTERESIS_PX, not one pixel later', () => {
  const p = pane('p0', { x: 0, y: 0, w: 400, h: 600 }, {
    tabs: [{ key: 'a', left: 0, right: 100 }, { key: 'b', left: 100, right: 200 }],
  })
  const prev = { type: 'strip', paneId: 'p0', index: 0 } // midpoint of tab a = 50
  assert.equal(caretZone({ x: 59, y: 5 }, p, prev).index, 0, '<10px past holds')
  assert.equal(caretZone({ x: 60, y: 5 }, p, prev).index, 1, 'exactly 10px past flips')
})

test('a root-edge owner is lost at exactly HYSTERESIS_PX past its band', () => {
  const p = pane('p0', { x: 8, y: 8, w: 984, h: 784 })
  const s = scene([p], { allowRootEdge: true })
  const prev = { type: 'root-edge', edge: 'left' }
  assert.equal(rootEdgeZone({ x: 25, y: 400 }, s, prev).edge, 'left', '<10px past holds')
  assert.equal(rootEdgeZone({ x: 26, y: 400 }, s, prev), null, 'exactly 10px past drops')
})

test('a challenger edge wins from an owning center at exactly HYSTERESIS_PX inside', () => {
  // A 512px pane → left band 128px; 10/128 divides FP-cleanly at the boundary, so the
  // "exactly 10px" assertion isn't at the mercy of 1 - 90/100 rounding below 0.1.
  const p = pane('p0', { x: 0, y: 0, w: 512, h: 600 })
  const s = scene([p])
  const prev = { type: 'center', paneId: 'p0' }
  // x=118 is exactly 10px inside the left band boundary (at x=128) → edge wins.
  assert.equal(hitTest({ x: 118, y: 300 }, s, prev).edge, 'left', 'exactly 10px in flips')
  assert.equal(hitTest({ x: 119, y: 300 }, s, prev).type, 'center', '9px in still center')
})

// ── releaseZone: commit only the previewed operation (TOCTOU) ─────────────────

test('releaseZone commits an identical zone and cancels a flipped one', () => {
  const previewed = { type: 'edge', paneId: 'p0', edge: 'right', rect: {} }
  const same = { type: 'edge', paneId: 'p0', edge: 'right', rect: {} }
  const flipped = { type: 'center', paneId: 'p0', rect: {} } // edge fell to a join
  assert.equal(releaseZone(same, previewed), same, 'same operation commits')
  assert.equal(releaseZone(flipped, previewed), null, 'a different operation cancels')
  assert.equal(releaseZone(null, previewed), null, 'no fresh zone cancels')
})

// ── sole-tab suppression: a drawer drag of the pane's only tab never splits ───

test('edgeZone suppresses a split of the pane holding the dragged sole tab', () => {
  const soleKey = 'chat:5'
  const p = { paneId: 'p0', rect: { x: 0, y: 0, w: 400, h: 600 }, tabs: [],
    canSplit: { left: true, right: true, top: true, bottom: true }, soleTabKey: soleKey }
  // Drawer source (no paneId) whose key IS this pane's sole tab → no edge lights.
  const s = scene([p], { source: { key: soleKey, paneId: null } })
  assert.equal(edgeZone({ x: 10, y: 300 }, p, s, null), null)
  // A different dragged item DOES light the edge.
  const other = scene([p], { source: { key: 'app:9', paneId: null } })
  assert.equal(edgeZone({ x: 10, y: 300 }, p, other, null).edge, 'left')
})

test('buildScene records each single-tab pane sole key', () => {
  const ws = paneModel.seedFromFlatTabs([{ kind: 'chat', id: '5' }])
  const content = { x: 0, y: 0, w: 1400, h: 900 }
  const proj = paneModel.projectLayout(ws, 'wide', content)
  const s = buildScene(ws, proj, 'wide', content, null, true)
  assert.equal(s.panes[0].soleTabKey, 'chat:5')
})

test('phone edge bands are proportional thirds; desktop is an uncapped quarter', () => {
  const b = edgeBands({ x: 0, y: 0, w: 400, h: 800 }, 'phone')
  assert.equal(b.h, 800 * 0.34)
  assert.equal(b.w, 400 * 0.34)
  // Desktop is now ALSO uncapped — a proportional quarter, not the old 96px cap.
  const desktop = edgeBands({ x: 0, y: 0, w: 400, h: 800 })
  assert.equal(desktop.h, 800 * 0.25)
})

// Exercise the real shell binding under its existing zero-dependency hook loader.
// This file is also run by the lib loader, so launch a single isolated child for
// hook tests rather than swapping React underneath the pure controller tests.
if (!process.env.MOBIUS_SHELL_HOOK_CHILD) {
  test('shell primary-button lifecycle regressions', () => {
    execFileSync(process.execPath, [
      '--disable-warning=ExperimentalWarning',
      '--loader=./src/components/ChatView/hooks/__tests__/react-loader.mjs',
      '--test', 'src/components/Shell/__tests__/dragController.test.js',
    ], { cwd: fileURLToPath(new URL('../../../..', import.meta.url)),
      env: { ...process.env, MOBIUS_SHELL_HOOK_CHILD: '1' }, stdio: 'pipe' })
  })
} else {
  const { renderHook } = await import('../../ChatView/hooks/__tests__/react-hook-shim.mjs')
  const { default: useWorkspaceDrag } = await import('../useWorkspaceDrag.js')
  const { watchHeldTouchPan } = await import('../heldTouchPan.js')
  const { seedFromFlatTabs } = paneModel
function eventSurface() {
  const listeners = new Map()
  return {
    addEventListener(type, callback) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(callback)
    },
    removeEventListener(type, callback) { listeners.get(type)?.delete(callback) },
    listenerCount(type) { return listeners.get(type)?.size || 0 },
    fire(type, event) {
      for (const callback of [...(listeners.get(type) || [])]) callback(event)
    },
  }
}

function harness(t, {
  pinned = true,
  acceptReorder = true,
  dragKey = 'chat:pin',
  drawerKey,
  otherGestures = [],
  inSidewaysRow = false,
  pointerType = 'touch',
  workspaceDrag = false,
} = {}) {
  const restorers = []
  const window = eventSurface()
  const overlays = []
  const document = {
    ...eventSurface(),
    body: { style: {}, appendChild(node) { overlays.push(node) } },
    documentElement: { currentCSSZoom: 1, clientWidth: 1000, clientHeight: 700,
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000, height: 700 }) },
    createElement: () => ({ style: {}, classList: { add() {}, remove() {}, toggle() {} },
      removed: false, remove() { this.removed = true }, offsetWidth: 50 }),
    getElementById: () => workspaceDrag ? { currentCSSZoom: 1, clientWidth: 340, clientHeight: 700,
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 340, height: 700 }) } : null,
  }
  for (const [name, value] of Object.entries({ window, document })) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    restorers.push(() => {
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
  let now = 0
  let id = 0
  const timers = new Map()
  const frames = new Map()
  t.mock.method(performance, 'now', () => now)
  t.mock.method(globalThis, 'setTimeout', (callback, delay) => {
    timers.set(++id, { callback, at: now + delay })
    return id
  })
  t.mock.method(globalThis, 'clearTimeout', id => timers.delete(id))
  for (const [name, value] of Object.entries({
    requestAnimationFrame(callback) { frames.set(++id, callback); return id },
    cancelAnimationFrame(id) { frames.delete(id) },
  })) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    restorers.push(() => {
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
  const scroller = {
    scrollTop: 200, clientHeight: 700, clientWidth: 340, currentCSSZoom: 1,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 340, height: 700 }),
  }
  const source = {
    ...eventSurface(),
    dataset: drawerKey ? { dragKey, drawerKey } : { dragKey }, style: {}, blur() {},
    hasAttribute: name => name === 'data-pinned-key' && pinned,
    captured: false,
    setPointerCapture() { this.captured = true },
    releasePointerCapture() { this.captured = false },
    hasPointerCapture() { return this.captured },
    closest(selector) {
      if (selector === '[data-drag-key]') return source
      if (selector === '#navigation-drawer') return {}
      if (selector === '.drawer__scroll') return scroller
      if (selector === '[data-drawer-hscroll]') return inSidewaysRow ? {} : null
      return null
    },
  }
  const actions = { reorders: [], menus: [] }
  const content = { currentCSSZoom: 1, clientWidth: 1000, clientHeight: 700,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000, height: 700 }),
    closest: () => ({ querySelector: () => null }), appendChild() {} }
  const ws = workspaceDrag ? seedFromFlatTabs([{ kind: 'chat', id: 'open' }]) : null
  const hook = renderHook(useWorkspaceDrag, {
    dragActiveRef: { current: false },
    contentElRef: { current: content },
    workspaceStateRef: { current: { ws } },
    sceneInputsRef: { current: { projection: { visibleLeaves: ['p0'],
      rects: { p0: { x: 0, y: 0, w: 1000, h: 700 } } },
      mode: 'wide', contentRect: { x: 0, y: 0, w: 1000, h: 700 } } },
    labelForTabRef: { current: () => 'Pinned' },
    drawerRowGesturesRef: { current: new Map([[drawerKey || dragKey, { current: {
      beginReorder: args => { actions.reorders.push(args); return acceptReorder },
      openMenu: point => actions.menus.push(point),
    } }], ...otherGestures]) },
  })
  t.after(() => {
    hook.unmount()
    actions.reorders.forEach(session => session.releaseHeldTouchPan?.())
    for (const restore of restorers.reverse()) restore()
  })
  function advance(ms) {
    const end = now + ms
    while (true) {
      const next = [...timers].filter(([, timer]) => timer.at <= end)
        .sort((a, b) => a[1].at - b[1].at)[0]
      if (!next) break
      timers.delete(next[0]); now = next[1].at; next[1].callback()
    }
    now = end
  }
  function pointer(type, dx = 0, dy = 0, overrides = {}) {
    const event = {
      target: source, pointerId: 1, pointerType, isPrimary: true,
      button: 0, clientX: 100 + dx, clientY: 400 + dy,
      preventDefault() {},
      ...overrides,
    }
    if (type === 'pointerdown') window.fire(type, event) // capture precedes document
    ;(type === 'pointerdown' ? document : window).fire(type, event)
  }
  watchHeldTouchPan(source)
  function panBlocked() {
    let prevented = false
    source.fire('touchmove', { touches: [{}], preventDefault() { prevented = true } })
    return prevented
  }
  return { scroller, source, actions, pointer, advance, frames, hook, window, overlays, panBlocked }
}

test('a mouse chord retires an unmoved shell session before right-only travel', t => {
  const h = harness(t, { pointerType: 'mouse', pinned: false })
  h.pointer('pointerdown', 0, 0, { buttons: 1 })
  h.pointer('pointerdown', 0, 0, { button: 2, buttons: 3 })
  assert.equal(h.window.listenerCount('pointermove'), 0, 'secondary down cannot keep a pending primary session')
  // Chromium keeps the same pointer stream through the second button press;
  // there is no primary pointerup until the last button is released.
  h.pointer('pointermove', 0, 80, { buttons: 2, button: -1 })
  assert.equal(h.window.listenerCount('pointermove'), 0, 'the pending session is gone')
  assert.equal(h.overlays.length, 0, 'no chip, preview, or shield was created')
  assert.equal(h.actions.reorders.length, 0)
  assert.equal(h.actions.menus.length, 0)
  h.pointer('pointerup', 0, 80, { buttons: 0, button: 2 })
  h.pointer('pointerdown', 0, 0, { buttons: 1 })
  assert.equal(h.window.listenerCount('pointermove'), 1, 'the next primary interaction still starts')
  h.pointer('pointerup', 0, 0, { buttons: 0 })
})

test('a mouse primary release during a chord cannot become a drop', t => {
  const h = harness(t, { pointerType: 'mouse', pinned: false })
  h.pointer('pointerdown', 0, 0, { buttons: 1 })
  h.pointer('pointerup', 0, 0, { button: 0, buttons: 2 })
  assert.equal(h.window.listenerCount('pointermove'), 0)
  assert.equal(h.actions.reorders.length, 0)
  h.pointer('pointerdown', 0, 0, { buttons: 1 })
  assert.equal(h.window.listenerCount('pointermove'), 1)
  h.pointer('pointerup', 0, 0, { buttons: 0 })
})

for (const pointerType of ['touch', 'mouse']) {
  test(`a pin carried past the drawer's edge by ${pointerType} becomes a workspace drag`, t => {
    const h = harness(t, { pointerType, workspaceDrag: true })
    h.pointer('pointerdown', 0, 0, { buttons: 1 })
    h.advance(210)
    h.pointer('pointermove', 20, 4, { buttons: 1 })
    const [session] = h.actions.reorders
    assert.equal(h.overlays.length, 0, 'inside the drawer it only reorders')
    assert.equal(session.leavesDrawer({ clientX: 340 + DRAWER_EXIT_PX }), false)
    const out = { pointerId: 1, buttons: 1, clientX: 341 + DRAWER_EXIT_PX, clientY: 300, preventDefault() {} }
    assert.equal(session.leavesDrawer(out), true)
    session.releaseHeldTouchPan?.()
    session.placeOutside(out)
    assert.equal(h.overlays.length, 3, 'lifted at once, with no second hold')
    assert.equal(h.actions.menus.length, pointerType === 'touch' ? 1 : 0)
    assert.equal(h.panBlocked(), pointerType === 'touch',
      'the browser still cannot take the finger for scrolling')
    h.advance(1000)
    assert.equal(h.actions.menus.length, pointerType === 'touch' ? 1 : 0, 'no menu reopens mid-drag')
    h.pointer('pointercancel')
    assert.equal(h.panBlocked(), false)
    assert.ok(h.overlays.every(node => node.removed))
  })
}

test('right-only movement tears down an established shell drag and capture', t => {
  const h = harness(t, { pointerType: 'mouse', workspaceDrag: true, pinned: false })
  h.pointer('pointerdown', 0, 0, { buttons: 1 })
  h.pointer('pointermove', 10, 0, { buttons: 1, button: -1 })
  assert.equal(h.source.captured, true, 'the workspace drag armed')
  assert.equal(h.overlays.length, 3, 'drag overlays were mounted')
  h.pointer('pointermove', 10, 60, { buttons: 2, button: -1 })
  assert.equal(h.source.captured, false)
  assert.equal(h.window.listenerCount('pointermove'), 0)
  assert.ok(h.overlays.every(node => node.removed), 'chip, preview, and shield were removed')
  h.pointer('pointerup', 10, 60, { buttons: 0, button: 2 })
  h.pointer('pointerdown', 0, 0, { buttons: 1 })
  assert.equal(h.window.listenerCount('pointermove'), 1)
  h.pointer('pointerup', 0, 0, { buttons: 0 })
})


}
