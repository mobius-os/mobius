import assert from 'node:assert/strict'
import test from 'node:test'
import { renderHook } from './react-hook-shim.mjs'
import useVisibleQuestionSubmit, { isFinalQuestionSubmitVisible } from '../useVisibleQuestionSubmit.js'

function node({ classes = [], rect = {}, connected = true } = {}) {
  const el = {
    isConnected: connected,
    parentElement: null,
    nextElementSibling: null,
    children: [],
    getBoundingClientRect: () => ({ top: 0, bottom: 500, width: 100, height: 40, ...rect }),
    matches: selector => selector.split(',').some(part => classes.includes(part.trim().slice(1))),
    querySelector(selector) {
      for (const child of this.children) {
        if (selector.includes('.qcard__submit') && child.matches('.qcard__submit')) return child
        const found = child.querySelector(selector)
        if (found) return found
      }
      return null
    },
    closest(selector) {
      for (let cur = this; cur; cur = cur.parentElement) if (cur.matches(selector)) return cur
      return null
    },
    contains(other) {
      for (let cur = other; cur; cur = cur.parentElement) if (cur === this) return true
      return false
    },
  }
  return el
}
function append(parent, child) {
  const last = parent.children.at(-1)
  if (last) last.nextElementSibling = child
  child.parentElement = parent
  parent.children.push(child)
  return child
}
function panelFixture({ submitBottom = 470, footTop = 500, connected = true, newer = false, sameRowNewer = false } = {}) {
  const scroll = node({ rect: { top: 0, bottom: 500 } })
  const list = append(scroll, node())
  const row = append(list, node({ classes: ['chat__msg'] }))
  const panel = append(row, node({ classes: ['owner-requests'] }))
  const foot = append(panel, node({ classes: ['owner-requests__foot'] }))
  append(foot, node({ classes: ['qcard__submit'], rect: { top: 430, bottom: submitBottom }, connected }))
  if (sameRowNewer) append(row, node())
  if (newer) append(list, node({ classes: ['chat__msg'] }))
  return [scroll, node({ rect: { top: footTop } }), sameRowNewer ? panel : row]
}

test('standing owner-input panel hides phone arrow only with its final Submit fully above composer', () => {
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture()), true)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ footTop: 450 })), false)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ submitBottom: 510 })), false)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ connected: false })), false)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ newer: true })), false)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ sameRowNewer: true })), false)
})

test('scroll, resize and transcript mutations measure the Submit at most once per animation frame', () => {
  const frames = new Map()
  let nextFrame = 1
  const observers = []
  class FakeObserver {
    constructor(callback) { this.callback = callback; this.disconnected = false; observers.push(this) }
    observe() {}
    disconnect() { this.disconnected = true }
  }
  const saved = {
    requestAnimationFrame: globalThis.requestAnimationFrame,
    cancelAnimationFrame: globalThis.cancelAnimationFrame,
    ResizeObserver: globalThis.ResizeObserver,
    MutationObserver: globalThis.MutationObserver,
  }
  Object.assign(globalThis, {
    requestAnimationFrame: callback => { frames.set(nextFrame, callback); return nextFrame++ },
    cancelAnimationFrame: id => { frames.delete(id) },
    ResizeObserver: FakeObserver,
    MutationObserver: FakeObserver,
  })
  try {
    const [scroll, foot, question] = panelFixture()
    const listeners = new Set()
    scroll.addEventListener = (type, listener) => { if (type === 'scroll') listeners.add(listener) }
    scroll.removeEventListener = (type, listener) => { if (type === 'scroll') listeners.delete(listener) }
    const submit = question.querySelector('.qcard__submit')
    const readSubmit = submit.getBoundingClientRect
    let reads = 0
    submit.getBoundingClientRect = () => { reads++; return readSubmit() }

    const { result, unmount } = renderHook(useVisibleQuestionSubmit,
      { current: scroll }, { current: foot }, true, question)
    assert.equal(result.current, true)
    assert.equal(reads, 1, 'mounting measures once, synchronously')

    for (let i = 0; i < 5; i++) listeners.forEach(listener => listener())
    observers.forEach(observer => observer.callback([]))
    assert.equal(frames.size, 1, 'a burst of signals schedules one frame')
    assert.equal(reads, 1, 'no layout is read before that frame')
    const [[id, measure]] = frames
    frames.delete(id)
    measure()
    assert.equal(reads, 2)

    listeners.forEach(listener => listener())
    assert.equal(frames.size, 1)
    unmount()
    assert.equal(frames.size, 0, 'unmounting cancels the pending frame')
    assert.equal(listeners.size, 0)
    assert.ok(observers.every(observer => observer.disconnected))
  } finally {
    Object.assign(globalThis, saved)
  }
})
