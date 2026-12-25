import test, { beforeEach } from 'node:test'
import assert from 'node:assert/strict'

function memoryStorage() {
  const values = new Map()
  return {
    room: Infinity,
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem(key, value) {
      if (value.length > this.room) throw new Error('QuotaExceededError')
      values.set(key, value)
    },
    removeItem: key => values.delete(key),
  }
}
globalThis.window = new EventTarget()
globalThis.localStorage = memoryStorage()
const {
  typingCopies, leftTyping, forgetLeftTyping, onLeftTyping, guestTyping, guestTypingScope,
} = await import('../typingCopies.js')
const { clearOwnerDraftStorage } = await import('../ownerDraftStorage.js')

beforeEach(() => {
  globalThis.localStorage = memoryStorage()
  localStorage.setItem('token', 'owner-token')
})
const left = (scope = 'p1') => leftTyping(scope).map(copy => copy.text).sort()

test('an editor’s copies are offered once it goes, for its own project only', () => {
  const copies = typingCopies('p1')
  copies.note('a.txt', 'one')
  copies.flush()
  assert.deepEqual(left(), [])
  copies.note('a.txt', 'one two')
  copies.close()
  assert.deepEqual(left(), ['one two'])
  assert.deepEqual(left('p2'), [])
})

test('a save drops the copy only while it is of exactly that text', async () => {
  const copies = typingCopies('p1')
  copies.note('a.txt', 'one')
  let land
  copies.saving('a.txt', 'one', new Promise(resolve => { land = resolve }))
  copies.note('a.txt', 'one two')
  copies.close()
  assert.deepEqual(left(), [], 'not offered while a save is on its way')
  land()
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(left(), ['one two'])
})

test('two editors of one file keep a copy each, and neither removes the other’s', () => {
  const first = typingCopies('p1')
  const second = typingCopies('p1')
  first.note('a.txt', 'first')
  second.note('a.txt', 'second')
  first.flush()
  second.flush()
  second.drop('a.txt')
  first.close()
  second.close()
  assert.deepEqual(left(), ['first'])
})

test('without room for a newer copy the earlier one stays', () => {
  const copies = typingCopies('p1')
  copies.note('a.txt', 'one')
  copies.flush()
  localStorage.room = 10
  copies.note('a.txt', 'one two')
  copies.close()
  assert.deepEqual(left(), ['one'])
})

test('signing out clears copies, and an editor from before writes none after', () => {
  const copies = typingCopies('p1')
  copies.note('a.txt', 'one')
  copies.flush()
  clearOwnerDraftStorage([localStorage])
  localStorage.setItem('token', 'someone-else')
  copies.note('a.txt', 'one two')
  copies.close()
  assert.deepEqual(left(), [])
})

test('a renamed folder takes its copies along; a discarded one lets them go', () => {
  const copies = typingCopies('p1')
  copies.note('d/a.txt', 'one')
  copies.note('b.txt', 'two')
  copies.moved('d', 'e')
  copies.drop('b.txt')
  copies.close()
  assert.deepEqual(leftTyping('p1').map(({ path, text }) => [path, text]), [['e/a.txt', 'one']])
})

test('a renamed file’s copy the browser has no room to write again stays as it was', () => {
  const copies = typingCopies('p1')
  copies.note('a.txt', 'one')
  copies.flush()
  copies.note('a.txt', 'one two')
  const { setItem } = localStorage
  localStorage.setItem = () => { throw new Error('QuotaExceededError') }
  copies.moved('a.txt', 'a-longer-name.txt')
  copies.close()
  localStorage.setItem = setItem
  assert.deepEqual(leftTyping('p1').map(({ path, text }) => [path, text]), [['a.txt', 'one']])
})

test('forgetting what was offered spares newer text under the same key, and tells listeners', () => {
  const copies = typingCopies('p1')
  copies.note('a.txt', 'one')
  copies.close()
  const [copy] = leftTyping('p1')
  let heard = 0
  const stop = onLeftTyping(() => { heard += 1 })
  forgetLeftTyping({ ...copy, text: 'older' })
  assert.deepEqual(left(), ['one'])
  forgetLeftTyping(copy)
  assert.deepEqual(left(), [])
  window.dispatchEvent(Object.assign(new Event('storage'), { key: copy.key }))
  stop()
  assert.equal(heard, 3)
})

// Last: a page that begins a guest's session never goes back to the owner's.
test('a link guest’s typing is kept for their own membership, through a renewed pass and the page going', async () => {
  const { beginEphemeralAuth, setEphemeralAuthSession } = await import('../../api/client.js')
  const { memberFileSource } = await import('../projectMembership.js')
  assert.equal(memberFileSource('p1', 'maintainer', 'kim').typingScope, undefined, 'a member in their own Möbius keeps the project’s')
  beginEphemeralAuth()
  setEphemeralAuthSession('kims-pass', null)
  const scope = memberFileSource('p1', 'maintainer', 'kim').typingScope
  assert.equal(scope, guestTypingScope('p1', 'kim'))
  const copies = typingCopies(scope)
  copies.note('a.txt', 'one')
  setEphemeralAuthSession('kims-renewed-pass', null)
  copies.note('a.txt', 'one two')
  assert.deepEqual(guestTyping('p1', 'kim').map(({ path, text }) => [path, text]), [['a.txt', 'one two']])
  copies.close()
  assert.deepEqual(left(scope), ['one two'])
  assert.deepEqual(left('p1'), [], 'never offered to the owner in the same browser')
  assert.deepEqual(guestTyping('p1', 'sam'), [])
  assert.deepEqual(guestTyping('p2'), [])
  assert.deepEqual(guestTyping('p1').map(copy => copy.text), ['one two'])
})

test('before a guest’s membership is known, nothing is kept', () => {
  const copies = typingCopies(guestTypingScope('p1', ''))
  copies.note('a.txt', 'one')
  copies.close()
  assert.equal(localStorage.length, 1) // the token
})
