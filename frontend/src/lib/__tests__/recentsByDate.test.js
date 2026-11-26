import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  readGroupRecentsByDate,
  recentsDateGroup,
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
