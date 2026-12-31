// The place the text on screen keeps (scroll contract R1): the least any piece
// still shown asks for, so only what left below the lowest one leaves room.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readPlaceFromScroll, readPlaceTop } from '../scroll/geometry.js'

const VIEW = 800
const SCROLLED = 1000

/** Pieces from the top down, `[offset, height]` on screen, as the place of a
 * settled view; `now` is where each is after the change (`null`: it left). */
const topAfter = (pieces, now) => {
  const els = pieces.map(([offset, height]) => ({ offsetTop: SCROLLED + offset, offsetHeight: height, isConnected: true }))
  const place = pieces.map(([offset, height], i) => ({ el: els[i], offset, end: offset + height })).reverse()
  now.forEach((piece, i) => {
    if (piece) Object.assign(els[i], { offsetTop: SCROLLED + piece[0], offsetHeight: piece[1] })
    else els[i].isConnected = false
  })
  return readPlaceTop({ clientHeight: VIEW }, place)
}

const upper = [40, 100]
const lower = [600, 80]

test('nothing between or in the texts changed: the place is where it was', () => {
  assert.equal(topAfter([upper, lower], [upper, lower]), SCROLLED)
})

test('what appears between two texts uses the room up instead of adding to it', () => {
  assert.equal(topAfter([upper, lower], [upper, [612, 80]]), SCROLLED)
})

test('steps folding between two texts leave no room: the lower one keeps its place', () => {
  assert.equal(topAfter([upper, lower], [upper, [200, 80]]), SCROLLED - 400)
})

test('the lowest text leaving does not move the one above it', () => {
  assert.equal(topAfter([upper, lower], [upper, null]), SCROLLED)
})

test('text that got shorter is held while it reaches the middle of the view', () => {
  assert.equal(topAfter([[-1700, 2400]], [[-1700, 2300]]), SCROLLED)
  assert.equal(topAfter([[-1700, 2400]], [[-1700, 1760]]), SCROLLED - (VIEW / 2 - 60))
})

test('text that ended above the middle is held as far as it reached', () => {
  assert.equal(topAfter([[40, 300]], [[40, 100]]), SCROLLED - 200)
})

test('with none of it left there is no place', () => {
  assert.equal(topAfter([upper], [null]), null)
  assert.equal(readPlaceTop({ clientHeight: VIEW }, null), null)
})

/** Rows from the top down, each `[pieces, asks]` with pieces `[offset, height]`
 * on screen; the place read from them, as where each remembered piece is. */
const placeOf = rows => {
  const els = rows.map(([pieces, asks]) => {
    const parts = pieces.map(([offset, height]) => ({ offsetTop: SCROLLED + offset, offsetHeight: height }))
    const [first, last] = [pieces[0], pieces.at(-1)]
    return { offsetTop: SCROLLED + first[0], offsetHeight: last[0] + last[1] - first[0],
      hasAttribute: () => !!asks, querySelectorAll: () => parts }
  })
  els.forEach((el, i) => { el.previousElementSibling = els[i - 1] || null })
  const scrollEl = { clientHeight: VIEW, scrollTop: SCROLLED, getBoundingClientRect: () => ({ top: 0, height: VIEW, width: 400 }) }
  return readPlaceFromScroll(scrollEl, { lastElementChild: els.at(-1) })?.map(({ offset }) => offset) ?? null
}
const questions = Array.from({ length: 9 }, (_, i) => [160 + 60 * i, 50])

test('text above many open questions is the place, not the questions', () => {
  assert.deepEqual(placeOf([[[upper]], [questions, true]]), [40])
})

test('open questions are the place while they are all there is in view', () => {
  assert.deepEqual(placeOf([[[[-300, 200]]], [questions.slice(0, 2), true]]), [220, 160])
  assert.equal(placeOf([[[[-300, 200]]]]), null)
})
