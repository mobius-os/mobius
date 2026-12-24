import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  COLLAPSED_RECENTS_GROUPS_STORAGE_KEY,
  readCollapsedRecentsGroups,
  readGroupRecentsByDate,
  recentsDateGroup,
  msUntilNextLocalDay,
  recentsDateGroupContaining,
  setRecentsGroupCollapsed,
  startOfLocalDay,
  useLocalDayStart,
  useRecentsByDate,
  withRecentsDateHeadings,
} from '../../components/Drawer/recentsByDate.js'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'

function memoryStore(initial = {}) {
  const data = { ...initial }
  return { getItem: k => (k in data ? data[k] : null), setItem: (k, v) => { data[k] = String(v) } }
}

const now = new Date(2026, 10, 26, 11, 0).getTime() // Thu 26 Nov 2026, local
const at = (d, h = 9) => new Date(2026, 10, d, h, 0).toISOString()

test('recents group by the viewer\'s local day: Today, Yesterday, This week, Earlier', () => {
  assert.equal(recentsDateGroup(at(26, 0), now), 'today')
  assert.equal(recentsDateGroup(at(25, 23), now), 'yesterday')
  assert.equal(recentsDateGroup(at(20), now), 'week')
  assert.equal(recentsDateGroup(at(19), now), 'earlier')
  assert.equal(recentsDateGroup('', now), 'earlier')
  // Server stamps without a zone are UTC.
  assert.equal(recentsDateGroup(at(26).replace('Z', ''), now), recentsDateGroup(at(26), now))
})

test('a heading precedes the first row of each non-empty group; rows keep their order', () => {
  const rows = [at(26), at(26, 8), at(24), at(10)].map((stamp, i) => ({ kind: 'chat', item: { id: i, stamp } }))
  const out = withRecentsDateHeadings(rows, e => e.item.stamp, now)
  assert.deepEqual(out.map(e => (e.kind === 'heading' ? e.item.label : e.item.id)),
    ['Today', 0, 1, 'This week', 2, 'Earlier', 3])
})

test('grouping is on unless this device turned it off', () => {
  assert.equal(readGroupRecentsByDate(memoryStore()), true)
  assert.equal(readGroupRecentsByDate(memoryStore({ 'mobius:drawer:group-recents-by-date:v1': 'off' })), false)
  assert.equal(readGroupRecentsByDate(memoryStore({ 'mobius:drawer:group-recents-by-date:v1': 'on' })), true)
})

const sampleRows = () => [at(26), at(26, 8), at(24), at(10)]
  .map((stamp, i) => ({ kind: 'chat', item: { id: i, stamp } }))
const shape = out => out.map(e => (e.kind === 'heading' ? e.item.label : e.item.id))

test('a collapsed group keeps its heading and takes no rows, so the list has no gap', () => {
  const out = withRecentsDateHeadings(sampleRows(), e => e.item.stamp, now, new Set(['today']))
  assert.deepEqual(shape(out), ['Today', 'This week', 2, 'Earlier', 3])
  assert.equal(out.length, 5)
})

test('each heading says whether its group is collapsed', () => {
  const out = withRecentsDateHeadings(sampleRows(), e => e.item.stamp, now, new Set(['week']))
  const headings = out.filter(e => e.kind === 'heading')
  assert.deepEqual(headings.map(e => [e.item.id, e.item.collapsed]),
    [['today', false], ['week', true], ['earlier', false]])
})

test('every group can be collapsed at once, leaving only headings', () => {
  const all = new Set(['today', 'yesterday', 'week', 'earlier'])
  const out = withRecentsDateHeadings(sampleRows(), e => e.item.stamp, now, all)
  assert.deepEqual(shape(out), ['Today', 'This week', 'Earlier'])
})

test('collapsed groups are remembered per group on this device', () => {
  const store = memoryStore()
  assert.deepEqual([...readCollapsedRecentsGroups(store)], [])
  setRecentsGroupCollapsed('earlier', true, store)
  setRecentsGroupCollapsed('today', true, store)
  assert.deepEqual([...readCollapsedRecentsGroups(store)], ['today', 'earlier'])
  setRecentsGroupCollapsed('today', false, store)
  assert.deepEqual([...readCollapsedRecentsGroups(store)], ['earlier'])
  // Collapsing an already collapsed group changes nothing.
  setRecentsGroupCollapsed('earlier', true, store)
  assert.deepEqual([...readCollapsedRecentsGroups(store)], ['earlier'])
})

test('unknown stored group names are ignored', () => {
  const store = memoryStore({ [COLLAPSED_RECENTS_GROUPS_STORAGE_KEY]: 'week,someday,' })
  assert.deepEqual([...readCollapsedRecentsGroups(store)], ['week'])
})

test('a list with its own key remembers its collapsed groups apart from the sidebar\'s', () => {
  const store = memoryStore()
  setRecentsGroupCollapsed('earlier', true, store)
  setRecentsGroupCollapsed('week', true, store, 'projects')
  assert.deepEqual([...readCollapsedRecentsGroups(store)], ['earlier'])
  assert.deepEqual([...readCollapsedRecentsGroups(store, 'projects')], ['week'])
})

test('the group holding a given chat is found so it can be opened for the active chat', () => {
  const rows = sampleRows()
  assert.equal(recentsDateGroupContaining(rows, e => e.item.stamp, e => e.item.id === 2, now), 'week')
  assert.equal(recentsDateGroupContaining(rows, e => e.item.stamp, e => e.item.id === 3, now), 'earlier')
  assert.equal(recentsDateGroupContaining(rows, e => e.item.stamp, e => e.item.id === 99, now), null)
})

test('the next local day starts at midnight, also across a daylight-saving change', () => {
  const evening = new Date(2026, 10, 26, 23, 59, 30).getTime()
  assert.equal(msUntilNextLocalDay(evening), 30 * 1000)
  assert.equal(new Date(evening + msUntilNextLocalDay(evening)).getHours(), 0)
  // The day the clocks go back is 25 hours long; the next start is still a midnight.
  const autumn = new Date(2026, 9, 25, 1, 0).getTime()
  const next = new Date(autumn + msUntilNextLocalDay(autumn))
  assert.deepEqual([next.getDate(), next.getHours(), next.getMinutes()], [26, 0, 0])
})

test('the same chats move from Today to Yesterday when the local day rolls over', () => {
  const rows = [{ kind: 'chat', item: { id: 1, stamp: at(26, 10) } }]
  const today = startOfLocalDay(now)
  const tomorrow = startOfLocalDay(today + msUntilNextLocalDay(today + 1) + 1)
  assert.equal(withRecentsDateHeadings(rows, e => e.item.stamp, today)[0].item.label, 'Today')
  assert.equal(withRecentsDateHeadings(rows, e => e.item.stamp, tomorrow)[0].item.label, 'Yesterday')
})

test('the local day value rolls over at midnight and when the page is shown again', t => {
  const start = new Date(2026, 10, 26, 23, 59, 0).getTime()
  let clock = start
  t.mock.method(Date, 'now', () => clock)
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const page = new EventTarget()
  const previous = globalThis.document
  globalThis.document = page
  const view = renderHook(() => useLocalDayStart())
  t.after(() => {
    view.unmount()
    globalThis.document = previous
  })
  assert.equal(view.result.current, startOfLocalDay(start))

  // No chat changes: the midnight timer alone moves the day forward.
  clock = start + 60 * 1000 + 50
  t.mock.timers.tick(60 * 1000 + 50)
  view.rerender()
  const nextDay = new Date(2026, 10, 27).getTime()
  assert.equal(view.result.current, nextDay)

  // A timer held back while the device slept is caught up when the page shows.
  clock = new Date(2026, 10, 28, 9, 0).getTime()
  page.dispatchEvent(new Event('visibilitychange'))
  view.rerender()
  assert.equal(view.result.current, new Date(2026, 10, 28).getTime())
})

test('coming back to a chat opens its collapsed group again; collapsing it while the chat stays open is kept', t => {
  const saved = { document: globalThis.document, localStorage: Object.getOwnPropertyDescriptor(globalThis, 'localStorage') }
  globalThis.document = new EventTarget()
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: memoryStore() })
  let view
  t.after(() => {
    view?.unmount()
    globalThis.document = saved.document
    if (saved.localStorage) Object.defineProperty(globalThis, 'localStorage', saved.localStorage)
    else delete globalThis.localStorage
  })
  const entries = [{ kind: 'chat', item: { id: 'old', activity_at: '2020-01-01T00:00:00Z' } }]
  const shown = () => view.result.current.items.map(entry => entry.item.id)
  view = renderHook(active => useRecentsByDate(entries, active), 'old')
  assert.deepEqual(shown(), ['earlier', 'old'])
  view.result.current.toggle(view.result.current.items[0].item)
  view.rerender('old')
  assert.deepEqual(shown(), ['earlier'], 'the owner collapsed it')
  // Another tab in front, then the same chat again.
  view.rerender(null)
  assert.deepEqual(shown(), ['earlier'])
  view.rerender('old')
  view.rerender('old')
  assert.deepEqual(shown(), ['earlier', 'old'])
})
