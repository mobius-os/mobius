import { test } from 'node:test'
import assert from 'node:assert/strict'
import { endRowDragSession, mouseRowMoveIntent, workspaceOwnsMouseRowGesture } from '../../Drawer/DrawerAppsStrip.jsx'

import {
  appTileLabel,
  appTileMarker,
  buildDrawerSections,
  findDrawerMenuItem,
  mouseDragWentStale,
  nextPendingPinnedAt,
  projectPendingDrawerPins,
  reconcileStripOrder,
  visibleStripCount,
  wheelRowScrollDelta,
} from '../../Drawer/drawerInformationArchitecture.js'

test('a pending chat pin stays in Pinned across an older list snapshot', () => {
  const staleChat = {
    id: 'chat-1', title: 'Race-safe chat', has_messages: true,
    activity_at: '2026-09-12T12:00:00', pinned_at: null,
  }
  const pending = new Map([[
    'chat:chat-1',
    { pinned: true, pinnedAt: '2026-09-12T12:01:00.000Z' },
  ]])

  const projected = projectPendingDrawerPins([staleChat], [], [], pending)
  const result = buildDrawerSections(
    projected.chats,
    projected.apps,
    projected.projects,
  )

  assert.deepEqual(result.pinned.map(row => `${row.kind}:${row.item.id}`), [
    'chat:chat-1',
  ])
  assert.equal(result.recents.some(row => row.item.id === staleChat.id), false)
})

test('a newer pending unpin wins over a stale pinned list snapshot', () => {
  const staleApp = {
    id: 7, name: 'Race-safe app', created_at: '2026-09-12T12:00:00',
    pinned_at: '2026-09-12T12:01:00',
  }
  const pending = new Map([[
    'app:7',
    { pinned: false, pinnedAt: null },
  ]])

  const projected = projectPendingDrawerPins([], [staleApp], [], pending)
  const result = buildDrawerSections(
    projected.chats,
    projected.apps,
    projected.projects,
  )

  assert.equal(result.pinned.some(row => row.item.id === staleApp.id), false)
  assert.deepEqual(result.recentApps.map(app => app.id), [7])
})

// The Projects list renders this projection, so a project pin or unpin still
// in flight is what the list shows, whatever an older list read says.
test('a pending project pin or unpin overrides an older project list', () => {
  const stalePinned = { id: 'p-1', name: 'Was pinned', pinned_at: '2026-09-12T12:01:00' }
  const staleUnpinned = { id: 'p-2', name: 'Was unpinned', pinned_at: null }
  const pending = new Map([
    ['project:p-1', { pinned: false, pinnedAt: null }],
    ['project:p-2', { pinned: true, pinnedAt: '2026-09-12T12:02:00.000Z' }],
  ])

  const { projects } = projectPendingDrawerPins([], [], [stalePinned, staleUnpinned], pending)

  assert.deepEqual(projects.map(row => [row.id, row.pinned_at]), [
    ['p-1', null],
    ['p-2', '2026-09-12T12:02:00.000Z'],
  ])
})

test('a pending pin appends even when the browser clock is behind', () => {
  const chats = [{
    id: 'chat-1', title: 'Existing pin', has_messages: true,
    pinned_at: '2031-01-01T00:00:00.999900',
  }]

  assert.equal(
    nextPendingPinnedAt(chats, [], [], {
      now: Date.parse('2026-09-12T12:00:00Z'),
    }),
    '2031-01-01T00:00:01.000Z',
  )
})

test('rapid pending pins receive distinct append ranks', () => {
  const first = nextPendingPinnedAt([], [], [], {
    now: Date.parse('2026-09-12T12:00:00Z'),
  })
  const second = nextPendingPinnedAt([], [], [], {
    now: Date.parse('2026-09-12T12:00:00Z'),
    previous: first,
  })

  assert.equal(first, '2026-09-12T12:00:00.000Z')
  assert.equal(second, '2026-09-12T12:00:00.001Z')
})

test('archived chats leave Pinned and Recents for Archived, newest archive first', () => {
  const active = { id: 'active', has_messages: true, activity_at: '2026-09-29T09:00:00' }
  const olderArchive = {
    id: 'older', has_messages: true, activity_at: '2026-09-29T10:00:00',
    archived_at: '2026-09-20T08:00:00',
  }
  const newerArchive = {
    id: 'newer', has_messages: true, activity_at: '2026-09-01T10:00:00',
    archived_at: '2026-09-28T08:00:00Z',
  }
  const staleArchivedPin = {
    id: 'stale-pin', has_messages: true, pinned_at: '2026-09-02T08:00:00',
    archived_at: '2026-09-10T08:00:00',
  }

  const result = buildDrawerSections(
    [active, olderArchive, newerArchive, staleArchivedPin], [], [],
  )

  assert.deepEqual(result.pinned, [])
  assert.deepEqual(result.recents.map(row => row.item.id), ['active'])
  assert.deepEqual(result.archived.map(row => row.item.id), ['newer', 'older', 'stale-pin'])
})

test('project chats stay out of Recents but keep an explicit pin', () => {
  const project = { id: 'p1', name: 'Thesis' }
  const plain = { id: 'plain', has_messages: true, activity_at: '2026-11-05T09:00:00' }
  const inProject = {
    id: 'in-project', has_messages: true, activity_at: '2026-11-05T10:00:00', project,
  }
  const pinnedInProject = {
    id: 'pinned-in-project', has_messages: true, project,
    pinned_at: '2026-11-05T08:00:00',
  }

  const result = buildDrawerSections([plain, inProject, pinnedInProject], [], [])

  assert.deepEqual(result.recents.map(row => row.item.id), ['plain'])
  assert.deepEqual(result.pinned.map(row => row.item.id), ['pinned-in-project'])
})

test('an empty archive is an empty Archived section', () => {
  const result = buildDrawerSections([{ id: 'a', has_messages: true }], [], [])
  assert.deepEqual(result.archived, [])
})

// An Apps-row icon carries one marker in one corner; the state that asks the
// most of the owner wins.
test('an Apps-row icon shows its single most important status marker', () => {
  assert.equal(appTileMarker(), null)
  assert.equal(appTileMarker({ fresh: true }), 'new')
  assert.equal(appTileMarker({ building: true, fresh: true }), 'building')
  assert.equal(appTileMarker({ needsYou: true, building: true, fresh: true }), 'needs')
})

// Screen readers hear the status the Apps-row marker shows, plus building.
test('an Apps-row icon is announced with the status its dot shows', () => {
  assert.equal(appTileLabel('Notes'), 'Notes')
  assert.equal(appTileLabel('Notes', { needsYou: true, fresh: true }), 'Notes, needs you')
  assert.equal(appTileLabel('Notes', { fresh: true }), 'Notes, new')
  assert.equal(appTileLabel('Notes', { needsYou: true, building: true }), 'Notes, needs you, building')
  assert.equal(appTileLabel(''), 'App')
})

// The collapsed row only hides tiles behind its faded edge when it actually
// overflows. A row whose tiles all fit has no fade, so every tile is visible
// and opening the last one never reorders an icon that was in plain view.
test('every tile that fits counts as visible, so a fitting row never reorders', () => {
  // Five 48px tiles, four 8px gaps and 4px on each side need 280px.
  assert.equal(visibleStripCount({ width: 280, tile: 48, gap: 8, padding: 4, fade: 40, total: 5 }), 5)
  // A 1px overflow consumes only the trailing padding, not the fifth tile.
  assert.equal(visibleStripCount({ width: 279, tile: 48, gap: 8, padding: 4, fade: 40, total: 5 }), 5)
  // Far wider than the apps need: all of them are visible, no phantom fade.
  assert.equal(visibleStripCount({ width: 600, tile: 48, gap: 8, fade: 40, total: 3 }), 3)
  const ids = ['a', 'b', 'c', 'd', 'e']
  assert.deepEqual(reconcileStripOrder(ids, ids, 'e', 5), ids)
})

test('abandoning a vertical mouse gesture retires its outside-release watch', () => {
  const drag = { id: 7, moving: false }
  const dragRef = { current: drag }
  let detached = 0
  const detachRelease = () => { detached += 1 }

  // The vertical-move path calls this same session end before pointerup.
  assert.equal(endRowDragSession(dragRef, detachRelease, 7), drag)
  assert.equal(dragRef.current, null)
  assert.equal(detached, 1)
  assert.equal(endRowDragSession(dragRef, detachRelease, 7), null,
    'a later outside pointerup cannot leave or reattach a listener')
  assert.equal(detached, 1)
})

test('Apps-row mouse pan and workspace lift keep their first owner through a turn', () => {
  const pending = { id: 7, moving: false }
  assert.equal(mouseRowMoveIntent(pending, 0, 5), 'pending')
  assert.equal(mouseRowMoveIntent(pending, 0, 8), 'workspace')
  const dragRef = { current: pending }
  let detached = 0
  endRowDragSession(dragRef, () => { detached += 1 }, 7)
  assert.equal(dragRef.current, null)
  assert.equal(detached, 1, 'a later sideways move cannot capture the row')

  const pan = { id: 8, moving: false }
  assert.equal(mouseRowMoveIntent(pan, 8, 0), 'yield')
  pan.moving = true
  assert.equal(mouseRowMoveIntent(pan, 8, 22), 'yield',
    'a later vertical turn cannot lift a row-owned pan')
})

test('a tile captured by the shell outside the row cannot be recaptured on its return', () => {
  const source = { hasPointerCapture: id => id === 4 }
  const pending = { id: 4, moving: false, source }
  assert.equal(workspaceOwnsMouseRowGesture(pending, 4), true)
  assert.equal(workspaceOwnsMouseRowGesture(pending, 5), false)
  assert.equal(workspaceOwnsMouseRowGesture({ ...pending, moving: true }, 4), false)
  assert.equal(workspaceOwnsMouseRowGesture({ id: 4, moving: false }, 4), false)
  // The retargeted move could be sideways, but the capture owner's decision
  // precedes the fresh direction check and retires this still-pending row.
  const dragRef = { current: pending }
  endRowDragSession(dragRef, () => {}, 4)
  assert.equal(dragRef.current, null)
})

test('an outside mouse release ends only its own pending gesture without turning a click into a pan', () => {
  const drag = { id: 9, moving: false }
  const dragRef = { current: drag }
  let detached = 0
  const detachRelease = () => { detached += 1 }

  assert.equal(endRowDragSession(dragRef, detachRelease, 10), null,
    'another pointer must not end the active mouse press')
  assert.equal(dragRef.current, drag)
  assert.equal(detached, 0)
  assert.equal(endRowDragSession(dragRef, detachRelease, 9), drag)
  assert.equal(drag.moving, false, 'a plain press/release remains a click')
  assert.equal(dragRef.current, null)
  assert.equal(detached, 1)
})

// When the row genuinely overflows, the faded edge hides the tiles it covers,
// so only the ones clear of the fade count as visible.
test('an overflowing row hides the tiles under its faded edge', () => {
  // Six tiles need 328px but only 280px is available: it overflows. Clear of
  // the 40px fade, floor((280-40+8)/56)=4 tiles are visible.
  assert.equal(visibleStripCount({ width: 280, tile: 48, gap: 8, fade: 40, total: 6 }), 4)
  // Even a tight overflow keeps at least one tile visible.
  assert.equal(visibleStripCount({ width: 50, tile: 48, gap: 8, fade: 40, total: 3 }), 1)
  // The visible count never exceeds the number of apps present.
  assert.equal(visibleStripCount({ width: 280, tile: 48, gap: 8, fade: 40, total: 0 }), 0)
})

test('the fade tracks actual overflow, including the row padding and the tile boundary', () => {
  const geometry = { tile: 48, gap: 8, padding: 4, fade: 40, total: 6 }
  // Chromium: six tiles need 336px including padding; at 318px the 18px
  // overflow fades from 300px. The fifth ends at 276px and stays in place.
  assert.equal(visibleStripCount({ ...geometry, width: 318, overflow: 18 }), 5)
  assert.equal(visibleStripCount({ ...geometry, width: 318 }), 5)
  const ids = ['a', 'b', 'c', 'd', 'e', 'f']
  assert.deepEqual(reconcileStripOrder(ids, ids, 'e', 5), ids)
  assert.deepEqual(reconcileStripOrder(ids, ids, 'f', 5), ['f', 'a', 'b', 'c', 'd', 'e'])
  // Exactly at the fifth tile's end is visible; one pixel shy is not.
  assert.equal(visibleStripCount({ ...geometry, width: 306 }), 5)
  assert.equal(visibleStripCount({ ...geometry, width: 305 }), 4)
  // The actual scroll extent, not the nominal size, governs the fade.
  assert.equal(visibleStripCount({ ...geometry, width: 306, overflow: 40 }), 4)
  // Dense shell rounds tiles to 44px, gaps to 7px, padding to 4px and
  // the maximum fade to 36px. The same boundary holds in its own pixels.
  const dense = { tile: 44, gap: 7, padding: 4, fade: 36, total: 6 }
  assert.equal(visibleStripCount({ ...dense, width: 282, overflow: 25 }), 5)
  assert.equal(visibleStripCount({ ...dense, width: 280 }), 5)
  assert.equal(visibleStripCount({ ...dense, width: 279 }), 4)
})

// A collapsed-row mouse pan captures the pointer only once it moves. If the
// button lifts off the row first, a later buttonless hover must not be read as
// a drag and scroll the row.
test('a buttonless move on a pending mouse session is stale, a held one is not', () => {
  const pending = { moving: false }
  assert.equal(mouseDragWentStale(pending, { pointerType: 'mouse', buttons: 0 }), true)
  assert.equal(mouseDragWentStale(pending, { pointerType: 'mouse', buttons: 1 }), false,
    'primary button still held: a real pan')
  assert.equal(mouseDragWentStale({ moving: true }, { pointerType: 'mouse', buttons: 0 }), false,
    'already panning (pointer captured): the real pointerup ends it')
  assert.equal(mouseDragWentStale(pending, { pointerType: 'touch', buttons: 0 }), false,
    'touch never reports buttons and uses the native path')
  assert.equal(mouseDragWentStale(null, { pointerType: 'mouse', buttons: 0 }), false,
    'no session, nothing to drop')
})

// A plain mouse wheel scrolls the collapsed Apps row sideways, but never traps
// the wheel: at either end, and for sideways or zoom input, the browser keeps it.
test('a mouse wheel scrolls the Apps row sideways until it reaches an end', () => {
  const row = { clientWidth: 200, scrollWidth: 500, scrollLeft: 100 }
  assert.equal(wheelRowScrollDelta({ deltaY: 40 }, row), 40)
  assert.equal(wheelRowScrollDelta({ deltaY: -40 }, row), -40)
  assert.equal(wheelRowScrollDelta({ deltaY: 3, deltaMode: 1 }, row), 48, 'line steps become pixels')

  assert.equal(wheelRowScrollDelta({ deltaY: -40 }, { ...row, scrollLeft: 0 }), 0, 'start: the sidebar scrolls')
  assert.equal(wheelRowScrollDelta({ deltaY: 40 }, { ...row, scrollLeft: 300 }), 0, 'end: the sidebar scrolls')
  assert.equal(wheelRowScrollDelta({ deltaY: 40 }, { ...row, scrollWidth: 200 }), 0, 'nothing to scroll')
  assert.equal(wheelRowScrollDelta({ deltaX: 30, deltaY: 10 }, row), 0, 'trackpad sideways stays native')
  assert.equal(wheelRowScrollDelta({ deltaY: 40, shiftKey: true }, row), 0, 'Shift+wheel stays native')
  assert.equal(wheelRowScrollDelta({ deltaY: 40, ctrlKey: true }, row), 0, 'pinch zoom stays native')
})
