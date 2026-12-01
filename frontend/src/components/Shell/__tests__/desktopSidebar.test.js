import test from 'node:test'
import assert from 'node:assert/strict'
import {
  clampDesktopSidebarWidth,
  desktopContentWidthAfterSidebarToggle,
  DESKTOP_RAIL_WIDTH,
  DESKTOP_SIDEBAR_DEFAULT_WIDTH,
  DESKTOP_SIDEBAR_MAX_WIDTH,
  DESKTOP_SIDEBAR_MIN_WIDTH,
  DESKTOP_SIDEBAR_STORAGE_KEY,
  DESKTOP_SIDEBAR_WIDTH_STORAGE_KEY,
  readDesktopSidebarOpen,
  readDesktopSidebarWidth,
  writeDesktopSidebarOpen,
  writeDesktopSidebarWidth,
} from '../useDesktopSidebar.js'

test('desktop sidebar defaults open and restores an explicit preference', () => {
  assert.equal(readDesktopSidebarOpen({ getItem: () => null }), true)
  assert.equal(readDesktopSidebarOpen({ getItem: () => 'true' }), true)
  assert.equal(readDesktopSidebarOpen({ getItem: () => 'false' }), false)
})

test('desktop sidebar storage is versioned, minimal, and failure-safe', () => {
  const writes = []
  writeDesktopSidebarOpen({
    setItem: (key, value) => writes.push([key, value]),
  }, false)
  assert.deepEqual(writes, [[DESKTOP_SIDEBAR_STORAGE_KEY, 'false']])

  assert.doesNotThrow(() => writeDesktopSidebarOpen({
    setItem: () => { throw new Error('blocked') },
  }, true))
  assert.equal(readDesktopSidebarOpen({
    getItem: () => { throw new Error('blocked') },
  }), true)
})

test('desktop sidebar width is clamped, persisted, and failure-safe', () => {
  assert.equal(DESKTOP_SIDEBAR_DEFAULT_WIDTH, 320, 'a 1280px window keeps 960px of content for the wide pane tier')
  assert.equal(clampDesktopSidebarWidth('412.4'), 412)
  assert.equal(clampDesktopSidebarWidth(100), DESKTOP_SIDEBAR_MIN_WIDTH)
  assert.equal(clampDesktopSidebarWidth(1000), DESKTOP_SIDEBAR_MAX_WIDTH)
  assert.equal(clampDesktopSidebarWidth('bad'), DESKTOP_SIDEBAR_DEFAULT_WIDTH)
  assert.equal(readDesktopSidebarWidth({ getItem: () => null }), DESKTOP_SIDEBAR_DEFAULT_WIDTH)
  assert.equal(readDesktopSidebarWidth({ getItem: () => '448' }), 448)

  const writes = []
  writeDesktopSidebarWidth({
    setItem: (key, value) => writes.push([key, value]),
  }, 448)
  assert.deepEqual(writes, [[DESKTOP_SIDEBAR_WIDTH_STORAGE_KEY, '448']])

  assert.doesNotThrow(() => writeDesktopSidebarWidth({
    setItem: () => { throw new Error('blocked') },
  }, 400))
  assert.equal(readDesktopSidebarWidth({
    getItem: () => { throw new Error('blocked') },
  }), DESKTOP_SIDEBAR_DEFAULT_WIDTH)
})

test('desktop content width projects drawer open and close from live geometry', () => {
  assert.equal(desktopContentWidthAfterSidebarToggle(1360, {
    currentReserved: true,
    nextReserved: false,
    sidebarWidth: 320,
  }), 1680 - DESKTOP_RAIL_WIDTH)
  assert.equal(desktopContentWidthAfterSidebarToggle(1680 - DESKTOP_RAIL_WIDTH, {
    currentReserved: false,
    nextReserved: true,
    sidebarWidth: 320,
  }), 1360)
})

test('a sidebar width saved under the old 0.9 desktop zoom keeps its on-screen size once', async () => {
  const { readDesktopSidebarWidth, DESKTOP_SIDEBAR_WIDTH_STORAGE_KEY } = await import('../useDesktopSidebar.js')
  const items = new Map([['mobius:desktop-sidebar-width:v1', '400']])
  const storage = {
    getItem: (key) => items.get(key) ?? null,
    setItem: (key, value) => items.set(key, String(value)),
    removeItem: (key) => items.delete(key),
  }
  assert.equal(readDesktopSidebarWidth(storage), 360, '400 zoomed px painted 360 px')
  assert.equal(items.get(DESKTOP_SIDEBAR_WIDTH_STORAGE_KEY), '360')
  assert.equal(items.has('mobius:desktop-sidebar-width:v1'), false)
  assert.equal(readDesktopSidebarWidth(storage), 360, 'converted once, then read as is')
})

test('a converted old width is clamped and an unreadable one is ignored', async () => {
  const { readDesktopSidebarWidth, DESKTOP_SIDEBAR_MIN_WIDTH, DESKTOP_SIDEBAR_DEFAULT_WIDTH } = await import('../useDesktopSidebar.js')
  const store = (value) => {
    const items = new Map([['mobius:desktop-sidebar-width:v1', value]])
    return { getItem: (k) => items.get(k) ?? null, setItem: (k, v) => items.set(k, String(v)), removeItem: (k) => items.delete(k) }
  }
  assert.equal(readDesktopSidebarWidth(store('250')), DESKTOP_SIDEBAR_MIN_WIDTH, '250 x 0.9 = 225 clamps to the minimum')
  assert.equal(readDesktopSidebarWidth(store('nonsense')), DESKTOP_SIDEBAR_DEFAULT_WIDTH)
})
