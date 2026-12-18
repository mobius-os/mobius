/* A Customization sidebar choice, saved or only previewed, changes what the
   desktop sidebar shows, never the open/closed state the owner left it in:
   Hidden (or Icons, or Auto) then Cancel brings the docked sidebar back
   without a reopen or a reload (Review Bot, PR #2683). */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'
import useDesktopSidebar, { DESKTOP_SIDEBAR_STORAGE_KEY } from '../useDesktopSidebar.js'

// A desktop-width window for the hook's media query.
const hadWindow = 'window' in globalThis
if (!hadWindow) {
  globalThis.window = { matchMedia: () => ({ matches: true, addEventListener() {}, removeEventListener() {} }) }
  after(() => { delete globalThis.window })
}

function memoryStorage(initial = {}) {
  const data = new Map(Object.entries(initial))
  const writes = []
  return {
    writes,
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => { writes.push([key, value]); data.set(key, String(value)) },
    removeItem: (key) => data.delete(key),
  }
}

for (const pref of ['hidden', 'icons', 'auto']) {
  test(`previewing ${pref} folds the sidebar and Cancel brings it back, with nothing saved`, () => {
    const storage = memoryStorage({ [DESKTOP_SIDEBAR_STORAGE_KEY]: 'true' })
    const { result } = renderHook(() => useDesktopSidebar(storage))
    assert.equal(result.current.open, true)
    result.current.followPref(pref)
    assert.equal(result.current.open, false)
    result.current.followPref('shown')
    assert.equal(result.current.open, true)
    assert.deepEqual(storage.writes, [])
    assert.equal(storage.getItem(DESKTOP_SIDEBAR_STORAGE_KEY), 'true')
  })
}

test('a sidebar the owner closed stays closed when "shown" comes back', () => {
  const storage = memoryStorage({ [DESKTOP_SIDEBAR_STORAGE_KEY]: 'false' })
  const { result } = renderHook(() => useDesktopSidebar(storage))
  result.current.followPref('hidden')
  result.current.followPref('shown')
  assert.equal(result.current.open, false)
  assert.deepEqual(storage.writes, [])
})

test('the owner opening or closing it is still remembered', () => {
  const storage = memoryStorage({ [DESKTOP_SIDEBAR_STORAGE_KEY]: 'true' })
  const { result } = renderHook(() => useDesktopSidebar(storage))
  result.current.setOpen(false)
  assert.deepEqual(storage.writes, [[DESKTOP_SIDEBAR_STORAGE_KEY, 'false']])
  result.current.followPref('shown')
  assert.equal(result.current.open, false)
})
