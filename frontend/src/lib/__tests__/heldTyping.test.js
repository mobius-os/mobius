import { test } from 'node:test'
import assert from 'node:assert/strict'

import { heldTyping } from '../heldTyping.js'

const refusedAsHeld = error => error.code === 'held'
const STORAGE_LOW = { type: 'held', code: 'storage_low', message: 'No room.' }

test('typing on top of held co-edited typing is not saved until the session says it is written', () => {
  const held = heldTyping()
  held.hold('notes.md', 'No room.')
  assert.throws(() => held.check('notes.md'), error => refusedAsHeld(error) && error.message === 'No room.')
  assert.doesNotThrow(() => held.check('other.md'))
  // A read while the session still holds it, whatever version the file is at.
  let started = held.readStarts('notes.md')
  assert.equal(held.settle('notes.md', STORAGE_LOW, started), 'held')
  assert.throws(() => held.check('notes.md'), refusedAsHeld)
  // The session holds nothing any more (its typing landed, combined or not).
  started = held.readStarts('notes.md')
  assert.equal(held.settle('notes.md', null, started), 'released')
  assert.doesNotThrow(() => held.check('notes.md'))
  assert.equal(held.settle('notes.md', null, held.readStarts('notes.md')), null)
})

test('a read that started before the hold cannot release it', () => {
  const held = heldTyping()
  const started = held.readStarts('notes.md')
  // The session is held while that read is under way (a late joiner is told
  // before its text; the read answered from before).
  held.hold('notes.md', 'No room.')
  assert.equal(held.settle('notes.md', null, started), 'held')
  assert.throws(() => held.check('notes.md'), refusedAsHeld)
  assert.equal(held.settle('notes.md', null, held.readStarts('notes.md')), 'released')
})

test('a read that answers after a newer one ended the hold is out of date', () => {
  const held = heldTyping()
  held.hold('notes.md', 'No room.')
  const older = held.readStarts('notes.md')
  const newer = held.readStarts('notes.md')
  // The newer read answers first: the hold has ended.
  assert.equal(held.settle('notes.md', null, newer), 'released')
  // The older one still says held, from before; it must not be taken in.
  assert.equal(held.settle('notes.md', STORAGE_LOW, older), 'outdated')
  assert.equal(held.settle('notes.md', null, older), 'outdated')
  assert.doesNotThrow(() => held.check('notes.md'))
})

test('an answer that says nothing of the session is out of date once the hold it started under has ended', () => {
  const held = heldTyping()
  assert.equal(held.endedSince('notes.md', held.readStarts('notes.md')), false, 'nothing was held')
  held.hold('notes.md', 'No room.')
  const older = held.readStarts('notes.md')
  assert.equal(held.endedSince('notes.md', older), false, 'still the same hold')
  held.settle('notes.md', null, held.readStarts('notes.md'))
  assert.equal(held.endedSince('notes.md', older), true, 'ended by a newer answer')
  held.hold('notes.md', 'No room.')
  assert.equal(held.endedSince('notes.md', older), true, 'a new hold is not the one it started under')
})

test('overlapping reads: one refreshing the hold\'s message leaves the other free to release it', () => {
  const held = heldTyping()
  held.hold('notes.md', 'No room.')
  // A change event and the change check both read the file at once.
  const first = held.readStarts('notes.md')
  const second = held.readStarts('notes.md')
  // The first answers from before the typing landed; the second from after.
  assert.equal(held.settle('notes.md', { type: 'held', code: 'unwritten' }, first), 'held')
  assert.equal(held.settle('notes.md', null, second), 'released')
  assert.doesNotThrow(() => held.check('notes.md'))
})

test('a new hold while a read is under way still outlasts that read', () => {
  const held = heldTyping()
  held.hold('notes.md', 'No room.')
  const started = held.readStarts('notes.md')
  assert.equal(held.settle('notes.md', STORAGE_LOW, held.readStarts('notes.md')), 'held')
  // The session holds anew (a new handoff) before the read answers.
  held.hold('notes.md', 'Still no room.')
  assert.equal(held.settle('notes.md', null, started), 'held')
  assert.throws(() => held.check('notes.md'), error => error.message === 'Still no room.')
})

test('the session\'s own message replaces the one the hold began with', () => {
  const held = heldTyping()
  held.hold('notes.md', 'No room.')
  held.settle('notes.md', { type: 'held', code: 'unwritten' }, held.readStarts('notes.md'))
  assert.throws(() => held.check('notes.md'), error => error.message === 'No room.')
  held.settle('notes.md', { type: 'held', code: 'storage_low', message: 'Still no room.' }, held.readStarts('notes.md'))
  assert.throws(() => held.check('notes.md'), error => error.message === 'Still no room.')
})

test('co-editing coming up again releases the hold', () => {
  const held = heldTyping()
  held.hold('notes.md', 'No room.')
  held.release('notes.md')
  assert.doesNotThrow(() => held.check('notes.md'))
})

test('a held file moved, or in a moved folder, stays held at its new path', () => {
  const held = heldTyping()
  held.hold('docs/notes.md', 'No room.')
  held.moved('docs', 'archive')
  assert.doesNotThrow(() => held.check('docs/notes.md'))
  assert.throws(() => held.check('archive/notes.md'), refusedAsHeld)
})

test('a removed file or folder drops its holds', () => {
  const held = heldTyping()
  held.hold('docs/notes.md', 'No room.')
  held.hold('docsets.md', 'No room.')
  held.removed('docs')
  assert.equal(held.of('docs/notes.md'), null)
  assert.throws(() => held.check('docsets.md'), refusedAsHeld)
})
