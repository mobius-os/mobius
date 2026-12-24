/* The offer to paste a photo that was just copied. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { clipboardReadingBlocked, createCopiedPhoto, readCopiedPhotos } from '../copiedPhoto.js'

class Clipboard extends EventTarget {
  onclipboardchange = null
  copy(...types) { this.dispatchEvent(Object.assign(new Event('clipboardchange'), { types })) }
  read() { throw new Error('reading needs the owner’s tap') }
}
const watched = lifetime => {
  const clipboard = new Clipboard()
  const photo = createCopiedPhoto(clipboard, lifetime)
  let changes = 0
  const stop = photo.subscribe(() => { changes += 1 })
  return { clipboard, photo, stop, changes: () => changes }
}

test('a copied photo is offered from its kind alone, and each copy is a new offer', () => {
  const { clipboard, photo } = watched()
  assert.equal(photo.current(), null)
  clipboard.copy('image/png')
  const first = photo.current()
  assert.notEqual(first, null)
  clipboard.copy('text/html', 'image/png')
  assert.notEqual(photo.current(), first)
  photo.forget()
})

test('copying anything else, using it or dismissing it withdraws the offer', () => {
  const { clipboard, photo, changes } = watched()
  clipboard.copy('text/plain')
  assert.equal(changes(), 0, 'copied text never shows anything')
  clipboard.copy('image/png')
  clipboard.copy('text/plain')
  assert.equal(photo.current(), null)
  clipboard.copy('image/png')
  photo.forget()
  assert.equal(photo.current(), null)
})

test('an unused offer ends by itself', async () => {
  const { clipboard, photo } = watched(20)
  clipboard.copy('image/png')
  await new Promise(resolve => setTimeout(resolve, 60))
  assert.equal(photo.current(), null)
})

test('a photo copied while no chat is open is offered once one opens', () => {
  const { clipboard, photo, stop } = watched()
  stop()
  clipboard.copy('image/png')
  assert.notEqual(photo.current(), null)
  photo.forget()
})

test('a browser without the signal never offers', () => {
  for (const clipboard of [undefined, new EventTarget()]) {
    const photo = createCopiedPhoto(clipboard)
    photo.subscribe(() => {})()
    clipboard?.dispatchEvent(Object.assign(new Event('clipboardchange'), { types: ['image/png'] }))
    assert.equal(photo.current(), null)
  }
})

test('reading takes the photo and leaves other copied data', async () => {
  const item = (...types) => ({ types, getType: async type => new Blob([type], { type }) })
  const files = await readCopiedPhotos({ read: async () => [item('text/html', 'image/png'), item('text/plain')] })
  assert.deepEqual(files.map(file => [file.name, file.type]), [['image.png', 'image/png']])
  assert.equal(await files[0].text(), 'image/png')
})

test('only a refusal in the browser settings counts as blocked', async () => {
  const answering = state => ({ query: async () => ({ state }) })
  assert.equal(await clipboardReadingBlocked(answering('denied')), true)
  assert.equal(await clipboardReadingBlocked(answering('prompt')), false)
  assert.equal(await clipboardReadingBlocked({ query: async () => { throw new TypeError('unknown') } }), false)
})
