import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  COLLAPSED_RECENTS_GROUPS_STORAGE_KEY,
  readCollapsedRecentsGroups,
  readGroupRecentsByDate,
  recentsDateGroup,
  recentsDateGroupContaining,
  setRecentsGroupCollapsed,
  withRecentsDateHeadings,
} from '../../components/Drawer/recentsByDate.js'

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

test('the group holding a given chat is found so it can be opened for the active chat', () => {
  const rows = sampleRows()
  assert.equal(recentsDateGroupContaining(rows, e => e.item.stamp, e => e.item.id === 2, now), 'week')
  assert.equal(recentsDateGroupContaining(rows, e => e.item.stamp, e => e.item.id === 3, now), 'earlier')
  assert.equal(recentsDateGroupContaining(rows, e => e.item.stamp, e => e.item.id === 99, now), null)
})
