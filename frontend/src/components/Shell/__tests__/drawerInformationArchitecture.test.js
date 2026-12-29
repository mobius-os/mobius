import { test } from 'node:test'
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { abandonStaleMouseRowDrag, endRowDragSession, mouseRowMoveIntent, rowReleaseVelocity, workspaceOwnsMouseRowGesture } from '../../ui/useIconStripScroll.js'

import {
  appTileLabel,
  appTileMarker,
  buildDrawerSections,
  findDrawerMenuItem,
  isPrimaryChordClick,
  mouseDragWentStale,
  nextPendingPinnedAt,
  projectPendingDrawerPins,
  reconcileStripOrder,
  shouldSuppressReleaseClick,
  visibleStripCount,
  wheelRowScrollDelta,
} from '../../Drawer/drawerInformationArchitecture.js'

test('only a mouse primary click while another button stays held is barred from app launch', () => {
  assert.equal(isPrimaryChordClick({ detail: 1, button: 0, buttons: 2 }), true)
  assert.equal(isPrimaryChordClick({ detail: 1, button: 0, buttons: 4 }), true)
  assert.equal(isPrimaryChordClick({ detail: 1, button: 0, buttons: 0 }), false, 'ordinary click')
  assert.equal(isPrimaryChordClick({ detail: 0, button: 0, buttons: 2 }), false, 'keyboard click')
  assert.equal(isPrimaryChordClick({ detail: 1, button: 2, buttons: 2 }), false, 'context menu')
  assert.equal(isPrimaryChordClick({ detail: 1, button: 0, buttons: 3 }), false, 'primary still held')
})

test('shared drawer release guard swallows mouse and touch pan clicks, never keyboard or another input', () => {
  assert.equal(shouldSuppressReleaseClick('mouse', { detail: 1, pointerType: 'mouse' }), true)
  assert.equal(shouldSuppressReleaseClick('mouse', { detail: 0 }), false, 'keyboard click')
  assert.equal(shouldSuppressReleaseClick('mouse', { detail: 1, pointerType: 'touch' }), false)
  assert.equal(shouldSuppressReleaseClick('mouse', { detail: 1, sourceCapabilities: { firesTouchEvents: true } }), false)
  assert.equal(shouldSuppressReleaseClick('touch', { detail: 1, sourceCapabilities: { firesTouchEvents: true } }), true)
  assert.equal(shouldSuppressReleaseClick('touch', { detail: 1, sourceCapabilities: { firesTouchEvents: false } }), false)
  assert.equal(shouldSuppressReleaseClick(null, { detail: 1 }), false)
})

test('mounted Apps tile admits ordinary and keyboard clicks but not a chord release', async t => {
  const shimPath = fileURLToPath(new URL('../../ChatView/hooks/__tests__/react-hook-shim.mjs', import.meta.url))
  const vite = await createSsrRenderServer({ plugins: [{
    name: 'apps-tile-click-hooks', enforce: 'pre',
    transform(code, id) {
      if (id.endsWith('/DrawerAppsStrip.jsx')) {
        return code.replace("from 'react'", `from ${JSON.stringify(shimPath)}`)
          + '\nexport { DrawerAppTile }\n'
      }
      if (/\/(useItemMenuGestures|heldTouchPan)\.js$/.test(id)) return code.replace("from 'react'", `from ${JSON.stringify(shimPath)}`)
    },
  }] })
  t.after(() => vite.close())
  const { renderHook } = await vite.ssrLoadModule(shimPath)
  const { DrawerAppTile } = await vite.ssrLoadModule('/src/components/Drawer/DrawerAppsStrip.jsx')
  const opened = []
  const hook = renderHook(() => DrawerAppTile({ app: { id: 3, name: 'Three' },
    onOpen: app => opened.push(app.id), hideTip() {} }))
  t.after(() => hook.unmount())
  const click = (detail, button, buttons) => {
    let prevented = false
    hook.result.current.props.onClick({ detail, button, buttons,
      preventDefault() { prevented = true } })
    return prevented
  }
  assert.equal(click(1, 0, 2), true, 'the native chord-release signature is rejected')
  assert.deepEqual(opened, [])
  assert.equal(click(1, 0, 0), false)
  assert.equal(click(0, 0, 0), false)
  assert.deepEqual(opened, [3, 3])
})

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

test('an archived chat waiting on the owner stays in Archived, not Recents', () => {
  const archivedRow = {
    id: 'update-resolver', has_messages: true, activity_at: '2026-09-29T10:00:00',
    archived_at: '2026-09-20T08:00:00', pinned_at: '2026-09-02T08:00:00',
  }
  const active = { id: 'active', has_messages: true, activity_at: '2026-09-29T09:00:00' }

  for (const waiting of [
    { owner_input_kind: 'question' },
    { owner_input_kind: 'secure_input' },
    { pending_question_id: 'q-legacy-shape' },
  ]) {
    const result = buildDrawerSections([active, { ...archivedRow, ...waiting }], [], [])
    assert.deepEqual(result.recents.map(row => row.item.id), ['active'])
    assert.deepEqual(result.pinned, [], 'a stale archived pin never resurfaces in Pinned')
    assert.deepEqual(result.archived.map(row => row.item.id), ['update-resolver'])
  }
})

test('a waiting archived project chat stays in Archived, never out of sight', () => {
  const row = {
    id: 'project-chat', has_messages: true, archived_at: '2026-09-20T08:00:00',
    project: { id: 'p1', name: 'Project' }, owner_input_kind: 'question',
  }

  const result = buildDrawerSections([row], [], [])

  assert.deepEqual(result.recents, [])
  assert.deepEqual(result.pinned, [])
  assert.deepEqual(result.archived.map(entry => entry.item.id), ['project-chat'])
})

test('an ordinary waiting chat keeps its usual Pinned or Recents place', () => {
  const pinned = {
    id: 'pinned', has_messages: true, pinned_at: '2026-09-02T08:00:00',
    owner_input_kind: 'question',
  }
  const recent = { id: 'recent', has_messages: true, owner_input_kind: 'question' }

  const result = buildDrawerSections([pinned, recent], [], [])

  assert.deepEqual(result.pinned.map(row => row.item.id), ['pinned'])
  assert.deepEqual(result.recents.map(row => row.item.id), ['recent'])
})

test('a shared chat lists under Shared instead of Chats, newest activity first', () => {
  const plain = { id: 'plain', has_messages: true, activity_at: '2026-12-20T09:00:00' }
  const olderShared = { id: 'older-shared', has_messages: true, shared: true, activity_at: '2026-12-19T09:00:00' }
  const newerShared = { id: 'newer-shared', has_messages: true, shared: true, activity_at: '2026-12-21T09:00:00' }

  const result = buildDrawerSections([plain, olderShared, newerShared], [], [])

  assert.deepEqual(result.recents.map(row => row.item.id), ['plain'])
  assert.deepEqual(result.shared.map(row => row.item.id), ['newer-shared', 'older-shared'])
})

test('archiving wins over sharing and a pinned shared chat stays pinned', () => {
  const archivedShared = {
    id: 'archived-shared', has_messages: true, shared: true, archived_at: '2026-12-20T08:00:00',
  }
  const pinnedShared = {
    id: 'pinned-shared', has_messages: true, shared: true, pinned_at: '2026-12-01T08:00:00',
  }

  const result = buildDrawerSections([archivedShared, pinnedShared], [], [])

  assert.deepEqual(result.shared, [])
  assert.deepEqual(result.recents, [])
  assert.deepEqual(result.archived.map(row => row.item.id), ['archived-shared'])
  assert.deepEqual(result.pinned.map(row => row.item.id), ['pinned-shared'])
})

test('a chat whose sharing stopped returns to Chats', () => {
  const row = { id: 'was-shared', has_messages: true, shared: false }
  const result = buildDrawerSections([row], [], [])
  assert.deepEqual(result.recents.map(entry => entry.item.id), ['was-shared'])
  assert.deepEqual(result.shared, [])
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
  assert.equal(appTileLabel(''), 'Unnamed app')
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

test('a rested row release does not revive stale mouse inertia', () => {
  const drag = { lastT: 100, velocity: -2 }
  assert.equal(rowReleaseVelocity(drag, 180, 'mouse'), 32)
  assert.equal(rowReleaseVelocity(drag, 181, 'mouse'), 0)
  assert.equal(rowReleaseVelocity(drag, 181, 'touch'), 32, 'touch glide retains prior behavior')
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
test('a move without primary ends pending and captured mouse pans, but not touch or pen', () => {
  const pending = { moving: false }
  assert.equal(mouseDragWentStale(pending, { pointerType: 'mouse', buttons: 0 }), true)
  assert.equal(mouseDragWentStale(pending, { pointerType: 'mouse', buttons: 1 }), false,
    'primary button still held: a real pan')
  assert.equal(mouseDragWentStale({ moving: true }, { pointerType: 'mouse', buttons: 2 }), true,
    'secondary remaining held cannot keep the captured pan alive')
  assert.equal(mouseDragWentStale({ moving: true }, { pointerType: 'mouse', buttons: 3 }), false)
  assert.equal(mouseDragWentStale(pending, { pointerType: 'touch', buttons: 0 }), false,
    'touch never reports buttons and uses the native path')
  assert.equal(mouseDragWentStale(pending, { pointerType: 'pen', buttons: 2 }), false)
  assert.equal(mouseDragWentStale(null, { pointerType: 'mouse', buttons: 0 }), false,
    'no session, nothing to drop')
})

test('stale captured mouse pan releases capture and watch, suppresses click, then permits a new press', () => {
  const dragRef = { current: { id: 8, moving: true } }
  let releaseKind = null
  const suppressReleaseClick = type => { releaseKind = type }
  let detached = 0
  const released = []
  const row = { releasePointerCapture: id => released.push(id) }
  abandonStaleMouseRowDrag(dragRef, () => { detached++ }, row, 8, suppressReleaseClick)
  assert.equal(dragRef.current, null)
  assert.equal(detached, 1)
  assert.deepEqual(released, [8])
  assert.equal(releaseKind, 'mouse')
  abandonStaleMouseRowDrag(dragRef, () => { detached++ }, row, 8, suppressReleaseClick)
  assert.equal(detached, 1, 'continued movement cannot revive the old session')
  assert.deepEqual(released, [8])

  // The next primary pointerdown clears the one-shot click guard and owns a
  // fresh session; its ordinary pointerup must remain the normal click path.
  releaseKind = null
  dragRef.current = { id: 9, moving: false }
  assert.equal(endRowDragSession(dragRef, () => { detached++ }, 9).moving, false)
  assert.equal(releaseKind, null)
  assert.equal(detached, 2)
})

test('mounted Apps row owns a cancelled non-pannable drag until release, but not the next click', async t => {
  const shimPath = fileURLToPath(new URL('../../ChatView/hooks/__tests__/react-hook-shim.mjs', import.meta.url))
  const vite = await createSsrRenderServer({ plugins: [{
    name: 'apps-row-cancel-hooks', enforce: 'pre',
    transform(code, id) {
      if (id.endsWith('/DrawerAppsStrip.jsx') || id.endsWith('/ui/IconStrip.jsx') || id.endsWith('/ui/useIconStripScroll.js')) {
        return code.replace("from 'react'", `from ${JSON.stringify(shimPath)}`)
      }
    },
  }] })
  t.after(() => vite.close())
  const { renderHook } = await vite.ssrLoadModule(shimPath)
  const { default: DrawerAppsStrip } = await vite.ssrLoadModule('/src/components/Drawer/DrawerAppsStrip.jsx')
  const listeners = new Map()
  let hook
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', { configurable: true, value: {
    addEventListener(type, cb) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(cb) },
    removeEventListener(type, cb) { listeners.get(type)?.delete(cb) },
  } })
  t.after(() => {
    hook?.unmount()
    if (originalWindow) Object.defineProperty(globalThis, 'window', originalWindow)
    else delete globalThis.window
  })
  const originalCancelRaf = Object.getOwnPropertyDescriptor(globalThis, 'cancelAnimationFrame')
  const originalRaf = Object.getOwnPropertyDescriptor(globalThis, 'requestAnimationFrame')
  globalThis.cancelAnimationFrame = () => {}
  globalThis.requestAnimationFrame = () => 1
  t.after(() => {
    if (originalCancelRaf) Object.defineProperty(globalThis, 'cancelAnimationFrame', originalCancelRaf)
    else delete globalThis.cancelAnimationFrame
    if (originalRaf) Object.defineProperty(globalThis, 'requestAnimationFrame', originalRaf)
    else delete globalThis.requestAnimationFrame
  })
  let releaseKind = null
  hook = renderHook(() => DrawerAppsStrip({
    apps: [{ id: 1, name: 'One' }], ownerInputSet: new Set(), streamingSet: new Set(), newAppSet: new Set(),
    onApp() {}, suppressReleaseClick(type) { releaseKind = type },
  }))
  const rowElement = hook.result.current.props.children.find(child => child?.type === 'ul')
  const row = { scrollLeft: 0, scrollWidth: 200, clientWidth: 200,
    setPointerCapture() {}, contains(target) { return !target.outside } }
  rowElement.props.ref.current = row
  const event = (type, x, id = 4) => ({
    type, pointerType: 'mouse', pointerId: id, button: 0, buttons: type === 'pointerup' ? 0 : 1,
    clientX: x, clientY: 0, target: { closest: () => null },
  })
  // Native routing without pointer capture: the first move is outside the
  // row, so only window sees it; the return move and click target the tile.
  rowElement.props.onPointerDown(event('pointerdown', 100, 11))
  const outsideMove = event('pointermove', 92, 11)
  outsideMove.target.outside = true
  for (const cb of [...listeners.get('pointermove') || []]) cb(outsideMove)
  rowElement.props.onPointerMove(event('pointermove', 100, 11))
  rowElement.props.onPointerUp(event('pointerup', 100, 11))
  assert.equal(releaseKind, 'mouse', 'out-and-back edge drag suppresses release click')
  assert.equal(listeners.get('pointermove')?.size, 0, 'outside move observer retires at release')
  releaseKind = null // drawer consumes the previous one-shot guard
  rowElement.props.onPointerDown(event('pointerdown', 100, 12))
  rowElement.props.onPointerUp(event('pointerup', 100, 12))
  assert.equal(releaseKind, null, 'the following ordinary click remains live')
  for (const [width, left, x] of [[200, 0, 88], [400, 200, 88]]) {
    row.scrollWidth = width
    row.scrollLeft = left
    releaseKind = null
    rowElement.props.onPointerDown(event('pointerdown', 100))
    rowElement.props.onPointerMove(event('pointermove', x))
    assert.equal(row.scrollLeft, left, 'non-pannable drag does not scroll')
    assert.equal(listeners.get('pointerup')?.size, 1, 'release watch stays owned')
    assert.equal(releaseKind, null, 'guard arms only at release')
    rowElement.props.onPointerUp(event('pointerup', x))
    assert.equal(releaseKind, 'mouse', 'the drag release click is suppressed')
    assert.equal(listeners.get('pointerup')?.size, 0)
    releaseKind = null // drawer clears the guard on the next pointerdown
    rowElement.props.onPointerDown(event('pointerdown', 100, 5))
    rowElement.props.onPointerUp(event('pointerup', 100, 5))
    assert.equal(releaseKind, null, 'next ordinary click is not suppressed')
  }
  row.scrollWidth = 400
  row.scrollLeft = 0
  rowElement.props.onPointerDown(event('pointerdown', 100, 8))
  rowElement.props.onPointerMove(event('pointermove', 88, 8))
  assert.equal(row.scrollLeft, 12, 'at the left edge, an inward drag still pans')
  rowElement.props.onPointerUp(event('pointerup', 88, 8))
  // An outside pointerup has no tile click and must not arm a guard.
  releaseKind = null
  row.scrollWidth = 200
  rowElement.props.onPointerDown(event('pointerdown', 100, 6))
  rowElement.props.onPointerMove(event('pointermove', 88, 6))
  const outsideUp = event('pointerup', 88, 6)
  outsideUp.target.outside = true
  for (const cb of [...listeners.get('pointerup')]) cb(outsideUp)
  assert.equal(releaseKind, null, 'outside release leaves no stale click guard')
  assert.equal(listeners.get('pointermove')?.size, 0, 'outside release removes move watch')
  releaseKind = null
  rowElement.props.onPointerDown(event('pointerdown', 100, 7))
  rowElement.props.onPointerUp(event('pointerup', 100, 7))
  assert.equal(releaseKind, null)
})

test('mounted Apps row ignores continued secondary-only motion and accepts the next mouse interaction', async t => {
  const shimPath = fileURLToPath(new URL('../../ChatView/hooks/__tests__/react-hook-shim.mjs', import.meta.url))
  const vite = await createSsrRenderServer({ plugins: [{
    name: 'apps-strip-test-hooks', enforce: 'pre',
    transform(code, id) {
      // The strip's shared tooltip hook lives in ui/IconStrip.jsx.
      if (id.endsWith('/DrawerAppsStrip.jsx') || id.endsWith('/ui/IconStrip.jsx') || id.endsWith('/ui/useIconStripScroll.js')) {
        return code.replace("from 'react'", `from ${JSON.stringify(shimPath)}`)
      }
    },
  }] })
  t.after(() => vite.close())
  const { renderHook } = await vite.ssrLoadModule(shimPath)
  const { default: DrawerAppsStrip } = await vite.ssrLoadModule('/src/components/Drawer/DrawerAppsStrip.jsx')
  const listeners = new Map()
  const window = {
    addEventListener(type, cb) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(cb) },
    removeEventListener(type, cb) { listeners.get(type)?.delete(cb) },
    matchMedia: () => ({ matches: false }),
  }
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', { configurable: true, value: window })
  t.after(() => {
    if (originalWindow) Object.defineProperty(globalThis, 'window', originalWindow)
    else delete globalThis.window
  })
  let frames = 0
  const originalRaf = Object.getOwnPropertyDescriptor(globalThis, 'requestAnimationFrame')
  const originalCancelRaf = Object.getOwnPropertyDescriptor(globalThis, 'cancelAnimationFrame')
  globalThis.requestAnimationFrame = () => ++frames
  globalThis.cancelAnimationFrame = () => {}
  t.after(() => {
    if (originalRaf) Object.defineProperty(globalThis, 'requestAnimationFrame', originalRaf)
    else delete globalThis.requestAnimationFrame
    if (originalCancelRaf) Object.defineProperty(globalThis, 'cancelAnimationFrame', originalCancelRaf)
    else delete globalThis.cancelAnimationFrame
  })
  let releaseKind = null
  const props = {
    apps: [{ id: 1, name: 'One' }], ownerInputSet: new Set(), streamingSet: new Set(),
    newAppSet: new Set(), onApp() {}, suppressReleaseClick(type) { releaseKind = type },
  }
  const hook = renderHook(() => DrawerAppsStrip(props))
  const rowElement = hook.result.current.props.children.find(child => child?.type === 'ul')
  const released = []
  const row = {
    scrollLeft: 100, scrollWidth: 500, clientWidth: 200,
    style: { values: new Map(), setProperty(name, value) { this.values.set(name, value) } },
    setPointerCapture() {}, releasePointerCapture: id => released.push(id),
  }
  rowElement.props.ref.current = row
  rowElement.props.onScroll()
  assert.equal(row.style.values.get('--fade-start'), '40px')
  assert.equal(row.style.values.get('--fade-end'), '40px')
  const event = (x, buttons, pointerId = 4) => ({
    pointerType: 'mouse', pointerId, button: 0, buttons, clientX: x, clientY: 0,
    target: { closest: () => null },
  })
  rowElement.props.onPointerDown(event(100, 1))
  rowElement.props.onPointerMove(event(80, 1))
  const afterPan = row.scrollLeft
  assert.notEqual(afterPan, 100)
  rowElement.props.onPointerMove(event(60, 2))
  assert.deepEqual(released, [4])
  assert.equal(listeners.get('pointerup')?.size, 0)
  rowElement.props.onPointerMove(event(40, 2))
  assert.equal(row.scrollLeft, afterPan)
  assert.equal(frames, 0, 'abandoned pan has no inertia')
  assert.equal(releaseKind, 'mouse', 'stale pan arms the drawer guard')
  assert.equal(shouldSuppressReleaseClick(releaseKind, { detail: 1, pointerType: 'mouse' }), true)
  // Drawer pointerdown capture clears the one-shot claim before a new press.
  releaseKind = null
  rowElement.props.onPointerDown(event(100, 1, 5))
  rowElement.props.onPointerUp({ ...event(100, 0, 5), type: 'pointerup' })
  assert.equal(releaseKind, null, 'plain next press/release does not suppress click')
  row.scrollLeft = 0
  rowElement.props.onScroll()
  assert.equal(row.style.values.get('--fade-start'), '0px')
  assert.equal(row.style.values.get('--fade-end'), '40px')
  rowElement.props.onPointerDown(event(100, 1, 6))
  rowElement.props.onPointerMove(event(120, 1, 6))
  assert.equal(row.scrollLeft, 0, 'rightward move at start belongs to workspace, not row')
  assert.equal(listeners.get('pointerup')?.size, 0, 'workspace handoff retires row release watch')
  row.scrollLeft = 300
  rowElement.props.onPointerDown(event(100, 1, 7))
  rowElement.props.onPointerMove(event(80, 1, 7))
  assert.equal(row.scrollLeft, 300, 'leftward move at end cannot pan')
  row.scrollLeft = 100
  rowElement.props.onPointerDown(event(100, 1, 8))
  rowElement.props.onPointerMove(event(80, 1, 8))
  const rested = row.scrollLeft
  await new Promise(resolve => setTimeout(resolve, 90))
  rowElement.props.onPointerUp({ ...event(80, 0, 8), type: 'pointerup' })
  assert.equal(row.scrollLeft, rested)
  assert.equal(frames, 0, 'rested release does not schedule stale inertia')
  assert.equal(releaseKind, 'mouse', 'owned pan still arms drawer release guard')
  assert.equal(shouldSuppressReleaseClick(releaseKind, { detail: 1, pointerType: 'mouse' }), true)
  hook.unmount()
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

test('mounted Apps wheel handler reverses pending travel at either edge and hands off native input', async t => {
  const shimPath = fileURLToPath(new URL('../../ChatView/hooks/__tests__/react-hook-shim.mjs', import.meta.url))
  const vite = await createSsrRenderServer({ plugins: [{
    name: 'apps-wheel-hooks', enforce: 'pre',
    transform(code, id) {
      // The strip's shared tooltip hook lives in ui/IconStrip.jsx.
      if (id.endsWith('/DrawerAppsStrip.jsx') || id.endsWith('/ui/IconStrip.jsx') || id.endsWith('/ui/useIconStripScroll.js')) {
        return code.replace("from 'react'", `from ${JSON.stringify(shimPath)}`)
      }
    },
  }] })
  t.after(() => vite.close())
  const { renderHook } = await vite.ssrLoadModule(shimPath)
  const { default: DrawerAppsStrip } = await vite.ssrLoadModule('/src/components/Drawer/DrawerAppsStrip.jsx')
  const originals = ['window', 'requestAnimationFrame', 'cancelAnimationFrame']
    .map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)])
  t.after(() => {
    for (const [key, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor)
      else delete globalThis[key]
    }
  })
  const windowListeners = new Map()
  globalThis.window = {
    matchMedia: () => ({ matches: false }),
    addEventListener(type, handler) { windowListeners.set(type, handler) },
    removeEventListener(type, handler) {
      if (windowListeners.get(type) === handler) windowListeners.delete(type)
    },
  }
  const frames = new Map()
  let nextFrame = 0
  globalThis.requestAnimationFrame = callback => { frames.set(++nextFrame, callback); return nextFrame }
  globalThis.cancelAnimationFrame = id => frames.delete(id)
  const rowListeners = new Map()
  const row = {
    clientWidth: 200, scrollWidth: 500, scrollLeft: 100,
    style: { setProperty() {} },
    setPointerCapture() {}, releasePointerCapture() {},
    addEventListener(type, handler) { rowListeners.set(type, handler) },
    removeEventListener(type, handler) {
      if (rowListeners.get(type) === handler) rowListeners.delete(type)
    },
  }
  const props = { apps: Array.from({ length: 7 }, (_, id) => ({ id, name: `App ${id}` })),
    ownerInputSet: new Set(), streamingSet: new Set(), newAppSet: new Set() }
  const hook = renderHook(() => DrawerAppsStrip(props))
  t.after(() => hook.unmount())
  const children = () => hook.result.current.props.children
  children().find(child => child?.type === 'ul').props.ref.current = row
  // Re-enter collapsed mode after the ref is attached so the real effect
  // installs its native wheel handler (the hook shim does not mount DOM refs).
  const toggle = () => children().find(child => child?.props?.className === 'icon-strip__header')
    .props.children.find(child => typeof child?.props?.onToggle === 'function')
  const isExpanded = () => toggle().props.expanded
  row.scrollLeft = 0
  toggle().props.onToggle()
  assert.equal(isExpanded(), true, 'a row already at its start expands at once')
  toggle().props.onToggle()
  assert.equal(typeof rowListeners.get('wheel'), 'function')
  const wheel = (deltaY, extra = {}) => {
    let prevented = false
    rowListeners.get('wheel')({ deltaY, preventDefault() { prevented = true }, ...extra })
    return prevented
  }
  const flush = now => {
    const pending = [...frames.values()]
    frames.clear()
    pending.forEach(callback => callback(now))
  }
  // Expanding a scrolled row rolls it back first, so nothing jumps.
  row.scrollLeft = 200
  toggle().props.onToggle()
  assert.equal(isExpanded(), false, 'a scrolled row does not expand in place')
  flush(performance.now() + 100)
  assert.ok(row.scrollLeft > 0 && row.scrollLeft < 200, 'it rolls back over several frames')
  assert.equal(wheel(120), true, 'leftover wheel momentum cannot strand the roll')
  assert.equal(isExpanded(), false)
  flush(performance.now() + 1000)
  assert.equal(row.scrollLeft, 0)
  assert.equal(isExpanded(), true, 'it expands once the first icon is back')
  assert.equal(frames.size, 0)
  toggle().props.onToggle()
  assert.equal(isExpanded(), false)

  row.scrollLeft = 0
  assert.equal(wheel(-120), false, 'at the start, outward wheel without pending travel is native')
  assert.equal(wheel(120), true, 'inward notch at the start is owned')
  assert.equal(wheel(-120), true, 'reversal cancels pending inward travel, not the sidebar')
  assert.equal(row.scrollLeft, 0, 'exact reversal leaves the row at the start')
  assert.equal(frames.size, 0, 'exact reversal retires the idle glide')
  flush(performance.now() + 60)
  assert.equal(row.scrollLeft, 0, 'no late frame moves a reversed row')

  row.scrollLeft = 300
  assert.equal(wheel(120), false, 'at the end, outward wheel without pending travel is native')
  assert.equal(wheel(-120), true, 'inward notch at the end is owned')
  assert.equal(wheel(120), true, 'reversal cancels pending inward travel, not the sidebar')
  assert.equal(row.scrollLeft, 300, 'exact reversal leaves the row at the end')
  assert.equal(frames.size, 0, 'exact reversal retires the idle glide')
  flush(performance.now() + 60)
  assert.equal(row.scrollLeft, 300, 'no late frame moves a reversed row')

  row.scrollLeft = 100
  assert.equal(wheel(120), true, 'vertical notch is owned by the row')
  assert.equal(frames.size, 1, 'notch has a pending animation frame')
  assert.equal(wheel(10, { deltaX: 40 }), false, 'horizontal input stays native')
  assert.equal(frames.size, 0, 'horizontal handoff cancels that frame')
  row.scrollLeft = 145 // browser applies its native scroll after the wheel event
  flush(performance.now() + 60)
  assert.equal(row.scrollLeft, 145, 'old glide cannot overwrite native scroll')

  assert.equal(wheel(120), true)
  assert.equal(frames.size, 1)
  assert.equal(wheel(40, { shiftKey: true }), false, 'Shift+wheel stays native')
  assert.equal(frames.size, 0)
  row.scrollLeft = 175
  flush(performance.now() + 60)
  assert.equal(row.scrollLeft, 175)

  assert.equal(wheel(120), true, 'vertical wheel still starts a fresh glide')
  flush(performance.now() + 60)
  assert.ok(row.scrollLeft > 175, 'vertical glide still advances')
  assert.equal(wheel(12), true, 'continuous vertical input remains owned')
  assert.ok(row.scrollLeft > 175, 'continuous input applies immediately')
  assert.equal(frames.size, 1)

  // A row-owned mouse pan excludes wheel input even if its frame would paint
  // before release; neither a wheel glide nor native sideways scroll may
  // displace the pointer's position between two moves.
  wheel(0, { shiftKey: true })
  row.scrollLeft = 100
  const rowHandlers = children().find(child => child?.type === 'ul').props
  const pointer = (x, buttons) => ({
    pointerType: 'mouse', pointerId: 7, button: 0, buttons,
    clientX: x, clientY: 0, target: { closest: () => null },
  })
  rowHandlers.onPointerDown(pointer(100, 1))
  assert.equal(wheel(120), true, 'a pending press still allows ordinary wheel ownership')
  assert.equal(frames.size, 1)
  rowHandlers.onPointerMove(pointer(80, 1))
  assert.equal(frames.size, 0, 'winning the pan retires a wheel started during the pending press')
  assert.equal(row.scrollLeft, 120)
  assert.equal(wheel(-120), true, 'vertical wheel is blocked during row-owned pan')
  assert.equal(frames.size, 0, 'wheel schedules no competing frame')
  flush(performance.now() + 60)
  assert.equal(row.scrollLeft, 120, 'a wheel frame cannot displace the live pan before release')
  assert.equal(wheel(10, { deltaX: 40 }), true, 'native horizontal scroll is blocked too')
  rowHandlers.onPointerMove(pointer(60, 1))
  assert.equal(row.scrollLeft, 140, 'the next move still follows the pointer')
  rowHandlers.onPointerUp({ ...pointer(60, 0), type: 'pointerup' })
  assert.equal(frames.size, 1, 'release still starts pointer inertia')
  assert.equal(windowListeners.has('pointerup'), false, 'release detaches its global watcher')
  assert.equal(wheel(120), true, 'a later wheel replaces pointer inertia')
  assert.equal(frames.size, 1)
  assert.equal(wheel(10, { deltaX: 40 }), false, 'native handoff cancels the mixed-input frame')
  assert.equal(frames.size, 0)
  const afterHandoff = row.scrollLeft
  flush(performance.now() + 60)
  assert.equal(row.scrollLeft, afterHandoff, 'no late frame overwrites native handoff')

  // Unlike an unpainted wheel, a painted frame has changed the actual row
  // position since pointerdown. The first pan must keep that travel as well
  // as the entire pointer delta, including when a wheel opens an edge.
  for (const [edge, delta, x, direction] of [[0, 120, 120, -1], [300, -120, 80, 1]]) {
    row.scrollLeft = edge
    rowHandlers.onPointerDown(pointer(100, 1))
    assert.equal(wheel(delta), true, 'pending press still admits a wheel notch')
    flush(performance.now() + 60)
    const painted = row.scrollLeft
    assert.notEqual(painted, edge, 'wheel frame paints before pan ownership')
    assert.equal(wheel(20, { ctrlKey: true }), false, 'pinch zoom stays native during pending press')
    rowHandlers.onPointerMove(pointer(x, 1))
    assert.equal(row.scrollLeft, painted + direction * 20, 'first move follows the actual edge and full pointer delta')
    assert.equal(frames.size, 0, 'winning the pan retires remaining wheel travel')
    assert.equal(wheel(20, { ctrlKey: true }), false, 'pinch zoom stays native during owned pan')
    assert.equal(row.scrollLeft, painted + direction * 20, 'zoom does not synthesize row scrolling')
    rowHandlers.onPointerMove(pointer(100 - direction * 40, 1))
    assert.equal(row.scrollLeft, painted + direction * 40, 'subsequent moves keep the same anchor')
    rowHandlers.onPointerUp({ ...pointer(100 - direction * 40, 0), type: 'pointerup' })
    assert.equal(windowListeners.has('pointerup'), false, 'release ends painted-wheel pan ownership')
    wheel(0, { shiftKey: true }) // retire pointer inertia before next scenario
  }
  assert.equal(wheel(120), true)
  assert.equal(frames.size, 1, 'cleanup starts with a pending frame')
  hook.unmount()
  assert.equal(rowListeners.has('wheel'), false, 'cleanup removes the listener')
  assert.equal(frames.size, 0, 'cleanup cancels the pending frame')
})
