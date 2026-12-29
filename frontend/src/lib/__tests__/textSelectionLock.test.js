/* A press or drag must not select text, and must not restyle the page to say so. */
import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { lockTextSelection } from '../textSelectionLock.js'

const originals = { document: globalThis.document, CSS: globalThis.CSS }
afterEach(() => {
  for (const [key, value] of Object.entries(originals)) {
    if (value === undefined) delete globalThis[key]
    else globalThis[key] = value
  }
})

function page({ ios = false } = {}) {
  globalThis.document = Object.assign(new EventTarget(), { body: { style: { userSelect: '' } } })
  globalThis.CSS = { supports: property => ios && property === '-webkit-touch-callout' }
  return () => {
    const event = new Event('selectstart', { cancelable: true })
    document.dispatchEvent(event)
    return !event.defaultPrevented
  }
}

test('a selection is refused until released, with nothing written to the body', () => {
  const canSelect = page()
  assert.equal(canSelect(), true)
  const release = lockTextSelection()
  assert.equal(canSelect(), false)
  assert.equal(document.body.style.userSelect, '', 'a style there is inherited by every open chat')
  release()
  assert.equal(canSelect(), true)
})

test('overlapping gestures each end only their own lock', () => {
  const canSelect = page()
  const releasePress = lockTextSelection()
  const releaseDrag = lockTextSelection()
  releasePress()
  assert.equal(canSelect(), false, 'the drag still holds')
  releaseDrag()
  assert.equal(canSelect(), true)
})

test('iOS keeps the style, since it does not report a long press selection', () => {
  page({ ios: true })
  Object.assign(document.body.style, { userSelect: 'text', webkitUserSelect: '' })
  const releaseFirst = lockTextSelection()
  const releaseSecond = lockTextSelection()
  assert.equal(document.body.style.userSelect, 'none')
  releaseFirst()
  assert.equal(document.body.style.userSelect, 'none', 'the second finger still holds')
  releaseSecond()
  assert.deepEqual(document.body.style, { userSelect: 'text', webkitUserSelect: '' })
})
