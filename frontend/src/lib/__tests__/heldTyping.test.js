import { test } from 'node:test'
import assert from 'node:assert/strict'

import { heldTyping } from '../heldTyping.js'

const refusedAsHeld = error => error.code === 'held'

test('typing on top of held co-edited typing is not saved until the file holds that typing', () => {
  const held = heldTyping()
  held.hold('notes.md', 'rev-held', 'No room.')
  assert.throws(() => held.check('notes.md'), error => refusedAsHeld(error) && error.message === 'No room.')
  assert.doesNotThrow(() => held.check('other.md'))
  // Another version of the file may or may not hold it: still held.
  assert.equal(held.fileAt('notes.md', 'rev-other'), 'changed')
  assert.throws(() => held.check('notes.md'), refusedAsHeld)
  // The file at the held text: it landed, and typing on top saves.
  assert.equal(held.fileAt('notes.md', 'rev-held'), 'landed')
  assert.doesNotThrow(() => held.check('notes.md'))
  assert.equal(held.fileAt('notes.md', 'rev-held'), null)
})

test('a hold not yet given its revision never counts as landed', () => {
  const held = heldTyping()
  held.hold('notes.md', null, 'No room.')
  assert.equal(held.fileAt('notes.md', 'rev-any'), 'changed')
  assert.throws(() => held.check('notes.md'), refusedAsHeld)
})

test('co-editing coming up again releases the hold', () => {
  const held = heldTyping()
  held.hold('notes.md', 'rev-held', 'No room.')
  held.release('notes.md')
  assert.doesNotThrow(() => held.check('notes.md'))
})

test('a held file moved, or in a moved folder, stays held at its new path', () => {
  const held = heldTyping()
  held.hold('docs/notes.md', 'rev-held', 'No room.')
  held.moved('docs', 'archive')
  assert.doesNotThrow(() => held.check('docs/notes.md'))
  assert.throws(() => held.check('archive/notes.md'), refusedAsHeld)
})

test('a removed file or folder drops its holds', () => {
  const held = heldTyping()
  held.hold('docs/notes.md', 'rev-held', 'No room.')
  held.hold('docsets.md', 'rev-held', 'No room.')
  held.removed('docs')
  assert.equal(held.of('docs/notes.md'), null)
  assert.throws(() => held.check('docsets.md'), refusedAsHeld)
})
