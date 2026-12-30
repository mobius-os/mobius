import assert from 'node:assert/strict'
import test from 'node:test'

import { noteChatOpening, receiveChatOpenNotes } from '../chatOpenNotes.js'

test('notes wait for the timer with their own moment, then reach it as they are made', () => {
  const before = performance.now()
  noteChatOpening('pageRestored', ['a'])
  noteChatOpening('viewChanged', 'a', 'waiting', false)
  const live = []
  const waiting = receiveChatOpenNotes(note => live.push(note))
  assert.deepEqual(waiting.map(({ step, args }) => [step, args]), [
    ['pageRestored', [['a']]],
    ['viewChanged', ['a', 'waiting', false]],
  ])
  assert.ok(waiting.every(note => note.at >= before && note.at <= performance.now()))
  assert.deepEqual(live, [])

  noteChatOpening('visibilityChanged')
  assert.deepEqual(live.map(({ step, args }) => [step, args]), [['visibilityChanged', []]])

  // Once the timer could not load, main.jsx drops every note: none pile up.
  receiveChatOpenNotes(() => {})
  noteChatOpening('visibilityChanged')
  assert.deepEqual(receiveChatOpenNotes(() => {}), [])
  assert.equal(live.length, 1)
})
