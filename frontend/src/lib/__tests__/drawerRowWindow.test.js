import test from 'node:test'
import assert from 'node:assert/strict'
import {
  DRAWER_INITIAL_WINDOW_ROWS,
  DRAWER_LOAD_AHEAD_ROWS,
  DRAWER_ROW_HEIGHT,
  DRAWER_ROW_OVERSCAN,
  clampDrawerRowWindow,
  drawerListMinHeight,
  drawerRowSpacerHeights,
  drawerRowWindow,
  drawerRowWindowContaining,
  drawerRowWindowForIndex,
  drawerRowWindowNearsEnd,
  initialDrawerRowWindow,
} from '../../components/Drawer/drawerRowWindow.js'

test('drawer keeps one bounded DOM window at the beginning of a long history', () => {
  assert.deepEqual(initialDrawerRowWindow(0), { start: 0, end: 0 })
  assert.deepEqual(initialDrawerRowWindow(12), { start: 0, end: 12 })
  assert.deepEqual(initialDrawerRowWindow(795), {
    start: 0,
    end: DRAWER_INITIAL_WINDOW_ROWS,
  })
})

test('scrolling to the middle slides the window instead of accumulating rows', () => {
  const window = drawerRowWindow({
    total: 795,
    scrollTop: 400 * DRAWER_ROW_HEIGHT,
    viewportHeight: 860,
    sectionTop: 0,
  })
  assert.ok(window.start >= 400 - DRAWER_ROW_OVERSCAN)
  assert.ok(
    window.end <= 400 + Math.ceil(860 / DRAWER_ROW_HEIGHT) + 2 * DRAWER_ROW_OVERSCAN,
  )
  assert.ok(window.end - window.start < DRAWER_INITIAL_WINDOW_ROWS,
    'the mounted row count stays viewport-sized after an arbitrarily long scroll')

  const spacers = drawerRowSpacerHeights(window, 795)
  assert.equal(spacers.before, window.start * DRAWER_ROW_HEIGHT)
  assert.equal(spacers.after, (795 - window.end) * DRAWER_ROW_HEIGHT)
  assert.equal(
    spacers.before
      + (window.end - window.start) * DRAWER_ROW_HEIGHT
      + spacers.after,
    795 * DRAWER_ROW_HEIGHT,
    'windowing preserves the exact scroll extent',
  )
})

test('small scroll steps reuse one mounted drawer window', () => {
  const atBucketStart = drawerRowWindow({
    total: 795,
    scrollTop: 400 * DRAWER_ROW_HEIGHT,
    viewportHeight: 860,
    sectionTop: 0,
  })

  for (let row = 401; row < 400 + DRAWER_ROW_OVERSCAN; row += 1) {
    assert.deepEqual(
      drawerRowWindow({
        total: 795,
        scrollTop: row * DRAWER_ROW_HEIGHT,
        viewportHeight: 860,
        sectionTop: 0,
      }),
      atBucketStart,
      'native momentum must not swap React rows at every 40px boundary',
    )
  }

  assert.notDeepEqual(
    drawerRowWindow({
      total: 795,
      scrollTop: (400 + DRAWER_ROW_OVERSCAN) * DRAWER_ROW_HEIGHT,
      viewportHeight: 860,
      sectionTop: 0,
    }),
    atBucketStart,
    'the window still advances before the viewport can reach its overscan edge',
  )
})

test('drawer windows clamp after deletion without growing the working set', () => {
  assert.deepEqual(
    clampDrawerRowWindow({ start: 760, end: 795 }, 80),
    { start: 45, end: 80 },
  )
})

test('desktop active-chat reveal mounts a far row in one bounded window', () => {
  const window = drawerRowWindowContaining(795, 620)
  assert.ok(window.start <= 620 && window.end > 620)
  assert.equal(window.end - window.start, DRAWER_INITIAL_WINDOW_ROWS)
})

test('desktop active-chat reveal moves the window only for an unmounted Recent row', () => {
  const current = { start: 120, end: 168 }

  assert.equal(
    drawerRowWindowForIndex(current, 795, -1),
    current,
    'a pinned chat is absent from Recents and must not schedule a state update',
  )
  assert.equal(
    drawerRowWindowForIndex(current, 795, 140),
    current,
    'an already-mounted row must preserve object identity',
  )

  const moved = drawerRowWindowForIndex(current, 795, 620)
  assert.notEqual(moved, current)
  assert.ok(moved.start <= 620 && moved.end > 620)
  assert.equal(moved.end - moved.start, DRAWER_INITIAL_WINDOW_ROWS)
})

test('a list switch floors the section at the height that keeps the viewport bottom reachable', () => {
  // 2000px of lists with 500px still below the viewport.
  assert.equal(drawerListMinHeight(2000, 500), 1500)
  assert.equal(drawerListMinHeight(1800.2, 500), 1301)
})

test('the list floor shrinks as content moves below the viewport and releases at zero', () => {
  assert.equal(drawerListMinHeight(1500, 400), 1100)
  assert.equal(drawerListMinHeight(1100, 1100), 0)
  assert.equal(drawerListMinHeight(1100, 1500), 0)
})

test('the list floor tolerates missing or non-finite metrics', () => {
  assert.equal(drawerListMinHeight(NaN, 10), 0)
  assert.equal(drawerListMinHeight(500, undefined), 500)
})

test('the paged chat list asks for more before the rendered window reaches its end', () => {
  const total = 200
  assert.equal(drawerRowWindowNearsEnd(initialDrawerRowWindow(total), total), false)
  assert.equal(drawerRowWindowNearsEnd({ start: 150, end: total - DRAWER_LOAD_AHEAD_ROWS }, total), true)
  assert.equal(drawerRowWindowNearsEnd({ start: 0, end: 0 }, 0), true, 'an empty list asks too')
})

test('an empty drawer list checks a failed read before paging or loading', async () => {
  const { readFile } = await import('node:fs/promises')
  const drawer = await readFile(new URL('../../components/Drawer/Drawer.jsx', import.meta.url), 'utf8')
  const error = drawer.indexOf("chatsStatus === 'error' || appsStatus === 'error' ?")
  const loading = drawer.indexOf("listPaging?.exhausted !== true ?")
  assert.ok(error > 0 && loading > 0)
  assert.ok(error < loading, 'a cold start offline must reach "unavailable" and Retry')
})
