/* The project file editor's text belongs to exactly one file at every step:
   leaving, showing, moving and copying files never leaves typing without its
   file, or puts it under another's. */
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  dropParked, forget, isUnsaved, leaveShown, moveBuffers, noBuffers, park, patchShown, settleCopy, settlingAt, show, unpark, unsavedText,
} from '../fileBuffers.js'

const typed = (path, content, extra) => ({ path, content, baseline: 'old', revision: 'r1', editing: true, ...extra })
const at = (path, content, extra) => show(noBuffers('project'), typed(path, content, extra))
const contents = state => Object.fromEntries(Object.entries(unsavedText(state)).map(([path, draft]) => [path, draft.content]))

test('typing is unsaved under its own file from the edit until it saves, whichever file is selected or shown', () => {
  let state = at('a', 'mine')
  assert.deepEqual(contents(state), { a: 'mine' })
  state = leaveShown(state)
  assert.deepEqual(contents(state), { a: 'mine' })
  state = show(state, { path: 'b', content: 'b', baseline: 'b' })
  assert.deepEqual(contents(state), { a: 'mine' })
  state = unpark(state, 'a')
  assert.deepEqual(contents(state), { a: 'mine' })
  assert.equal(state.shown.path, 'a')
  assert.deepEqual(state.parked, {})
  assert.deepEqual(contents(patchShown(state, { baseline: 'mine' })), {})
})

test('showing another file parks the typing it replaces, even if nobody left that file first', () => {
  assert.deepEqual(contents(show(at('a', 'mine'), typed('b', 'theirs'))), { a: 'mine', b: 'theirs' })
  const swapped = unpark(show(at('a', 'mine'), typed('b', 'theirs')), 'a')
  assert.deepEqual(contents(swapped), { a: 'mine', b: 'theirs' })
})

test('text left on screen while the next file loads is nobody\u2019s: it is never unsaved again under any name', () => {
  const left = leaveShown(at('a', 'mine'))
  assert.equal(left.shown.content, 'mine')
  assert.equal(left.shown.path, null)
  assert.equal(isUnsaved(patchShown(left, { editing: true, content: 'more' }).shown), false)
})

test('a choice goes with its typing to another file and back; without one, typing comes back without', () => {
  const card = { content: 'newer', revision: 'r2' }
  const back = unpark(leaveShown(at('a', 'mine', { card, waits: true })), 'a')
  assert.deepEqual([back.shown.card, back.shown.waits], [card, true])
  // A card that does not hold saves back is only news of the file.
  const plain = unpark(leaveShown(at('a', 'mine', { card })), 'a')
  assert.deepEqual([plain.shown.card, plain.shown.waits], [null, false])
})

test('a closed tab, a discard or a deletion forgets that typing and no other', () => {
  const both = park(at('dir/a', 'mine'), 'b', { content: 'theirs', baseline: '', revision: null, waiting: null })
  assert.deepEqual(contents(leaveShown(both, { keep: false })), { b: 'theirs' })
  assert.deepEqual(contents(forget(both, path => path.startsWith('dir/'))), { b: 'theirs' })
  assert.deepEqual(contents(forget(both, path => path === 'b')), { 'dir/a': 'mine' })
  assert.equal(dropParked(both, () => false), both)
})

test('a renamed file or folder takes its typing, shown and parked; a shown file without any is read again', () => {
  const both = park(at('dir/a', 'mine'), 'dir/b', { content: 'theirs', baseline: '', revision: null, waiting: null })
  const moved = moveBuffers(both, 'dir', 'new')
  assert.deepEqual(contents(moved), { 'new/a': 'mine', 'new/b': 'theirs' })
  assert.equal(moved.shown.path, 'new/a')
  assert.equal(moveBuffers(show(noBuffers('project'), { path: 'dir/a', content: 'x', baseline: 'x' }), 'dir', 'new').shown.path, null)
})

test('a copy owns exactly the text it saved, where that file is by now, and typing added since keeps its choice', () => {
  const card = { deleted: true }
  let shown = settleCopy(at('a', 'mine', { card, waits: true }), 'a', 'mine', card)
  assert.deepEqual(contents(shown), {})
  shown = patchShown(shown, { content: 'mine, and more', card: null, waits: false })
  assert.deepEqual(contents(shown), { a: 'mine, and more' })
  assert.deepEqual(leaveShown(shown).parked.a.waiting, card)

  // Another file took its place while the copy was saving.
  const other = show(at('a', 'mine', { card, waits: true }), typed('b', 'theirs'))
  assert.deepEqual(contents(settleCopy(other, 'a', 'mine', card)), { b: 'theirs' })
  assert.deepEqual(contents(settleCopy(other, 'a', 'earlier text', card)), { a: 'mine', b: 'theirs' })
  assert.equal(settleCopy(other, 'a', 'mine', card).shown.copied, null)
})

test('what was said of a file without text goes when it is left', () => {
  const image = patchShown(show(noBuffers('p'), { path: null }), { card: { deleted: true } })
  assert.equal(leaveShown(image).shown.card, null)
})

test('co-edited typing is unsaved until confirmed, on the confirmed text, and its session finds it wherever its file went', () => {
  const live = show(noBuffers('project'), typed('dir/a', 'mine', { baseline: 'mine' }))
  assert.deepEqual(contents(live), {})
  const sending = patchShown(live, { unconfirmed: 'old' })
  assert.deepEqual(unsavedText(sending)['dir/a'], { content: 'mine', baseline: 'old', revision: null, settling: 'dir/a' })
  assert.deepEqual(contents(patchShown(sending, { unconfirmed: 'mine' })), {})
  const moved = moveBuffers(sending, 'dir', 'new')
  assert.equal(moved.shown.path, null)
  assert.deepEqual(contents(moved), { 'new/a': 'mine' })
  assert.equal(settlingAt(moved, 'dir/a'), 'new/a')
  assert.equal(settlingAt(live, 'dir/a'), null)
  assert.deepEqual(contents(forget(sending, path => path === 'dir/a')), {})
})
