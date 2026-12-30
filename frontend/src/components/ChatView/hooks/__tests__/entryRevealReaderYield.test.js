// The hidden entry reveal yields to reader ownership, but never drops it.
// A reader action that owns the viewport when the quiet-edge reveal (or the
// one-shot cap) comes due used to cancel that reveal outright. A settled
// transcript produces no later resize or mutation, so the chat stayed
// visibility:hidden for good, including after Settings and back.
import { test, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from './react-hook-shim.mjs'
import useScrollMode from '../../useScrollMode.js'

const QUIET_REVEAL_MS = 50
const REVEAL_CAP_MS = 1500
const PENDING_GESTURE_CAP_MS = 2000

const globals = ['window', 'document', 'localStorage', 'getComputedStyle', 'ResizeObserver', 'MutationObserver', 'requestAnimationFrame', 'cancelAnimationFrame', 'setTimeout', 'clearTimeout']
const original = Object.fromEntries(globals.map(key => [key, globalThis[key]]))
let hook

afterEach(() => {
  hook?.unmount()
  hook = null
  for (const [key, value] of Object.entries(original)) {
    if (value === undefined) delete globalThis[key]
    else globalThis[key] = value
  }
})

function mountHiddenEntry() {
  const timers = new Map()
  let timerId = 0
  globalThis.setTimeout = (callback, delay) => { timers.set(++timerId, { callback, delay }); return timerId }
  globalThis.clearTimeout = id => timers.delete(id)
  globalThis.requestAnimationFrame = () => ++timerId
  globalThis.cancelAnimationFrame = () => {}
  globalThis.window = new EventTarget()
  globalThis.document = Object.assign(new EventTarget(), { activeElement: null, visibilityState: 'visible' })
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  globalThis.getComputedStyle = () => ({ paddingTop: '8px', paddingBottom: '96px', zoom: '1' })
  globalThis.ResizeObserver = class { observe() {} disconnect() {} }
  globalThis.MutationObserver = class { observe() {} disconnect() {} }
  const spacer = { style: { height: '0px' }, get offsetHeight() { return parseFloat(this.style.height) } }
  const user = { offsetTop: 40, offsetHeight: 40, dataset: { key: 'u', cid: 'user' }, children: [] }
  const answer = { offsetTop: 104, offsetHeight: 200, dataset: { key: 'a' }, children: [] }
  const list = { get offsetHeight() { return answer.offsetTop + answer.offsetHeight + 96 } }
  const chat = Object.assign(new EventTarget(), { style: { setProperty() {} } })
  const scroll = Object.assign(new EventTarget(), {
    scrollTop: 0, clientHeight: 700, clientWidth: 1000, offsetWidth: 1000,
    offsetHeight: 700, currentCSSZoom: 1, dataset: {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000, height: 700 }),
    querySelector(selector) {
      if (selector === '.chat__list') return list
      if (selector === '.spacer-dynamic') return spacer
      if (selector === '[data-key="u"]' || selector.includes('data-cid="user"')) return user
      if (selector === '[data-key="a"]') return answer
      return null
    },
    querySelectorAll(selector) {
      if (selector === '.chat__msg[data-key]') return [user, answer]
      if (selector === '.chat__msg--user[data-cid]') return [user]
      return []
    },
  })
  Object.defineProperty(scroll, 'scrollHeight', { get: () => list.offsetHeight + spacer.offsetHeight })
  const messages = [{ role: 'user', cid: 'user', content: 'Prompt' }, { role: 'assistant', id: 'a', content: 'Answer' }]
  hook = renderHook(value => useScrollMode(value), {
    chatId: 'entry-reveal', scrollRef: { current: scroll }, spacerRef: { current: spacer },
    lastUserMsgRef: { current: user }, chatRef: { current: chat }, footRef: { current: { offsetHeight: 80, querySelectorAll: () => [] } },
    messages, messagesRef: { current: messages }, initialEntryPhase: 'ready', ownsReadingPosition: true,
  })
  // Fires every currently scheduled timer with this delay, as the browser
  // would once that much time has passed.
  const elapse = (delay) => {
    const due = [...timers].filter(([, timer]) => timer.delay === delay)
    for (const [id, timer] of due) {
      timers.delete(id)
      timer.callback()
    }
    return due.length
  }
  const pressWithoutScroll = () => scroll.dispatchEvent(
    Object.assign(new Event('pointerdown'), { button: 0, pointerType: 'mouse' }),
  )
  return { elapse, pressWithoutScroll }
}

test('a quiet-edge reveal held back by an open gesture lands when the reader yields', () => {
  const { elapse, pressWithoutScroll } = mountHiddenEntry()
  assert.equal(hook.result.current.revealed, false)
  pressWithoutScroll()
  assert.equal(elapse(QUIET_REVEAL_MS), 1, 'entry armed its quiet reveal')
  assert.equal(hook.result.current.revealed, false, 'a live gesture keeps the entry hidden')

  // The press produced no scroll; its bounded release hands layout back.
  assert.equal(elapse(PENDING_GESTURE_CAP_MS), 1)
  elapse(QUIET_REVEAL_MS)
  assert.equal(hook.result.current.revealed, true)
})

test('a cap reveal held back by an open gesture lands when the reader yields', () => {
  const { elapse, pressWithoutScroll } = mountHiddenEntry()
  pressWithoutScroll()
  elapse(QUIET_REVEAL_MS)
  assert.equal(elapse(REVEAL_CAP_MS), 1, 'the absolute reveal cap fired once')
  assert.equal(hook.result.current.revealed, false, 'the cap also yields to the reader')

  // Nothing resizes or mutates a settled transcript; only the reader yielding
  // remains to bring it back.
  elapse(PENDING_GESTURE_CAP_MS)
  elapse(QUIET_REVEAL_MS)
  assert.equal(hook.result.current.revealed, true)
})

test('jump-to-latest that closes a gesture holding back the cap still reveals', () => {
  const { elapse, pressWithoutScroll } = mountHiddenEntry()
  pressWithoutScroll()
  elapse(QUIET_REVEAL_MS)
  assert.equal(elapse(REVEAL_CAP_MS), 1)
  assert.equal(hook.result.current.revealed, false)

  // Jump-to-latest closes the open gesture itself, so that gesture's bounded
  // release later finds nothing to release.
  hook.result.current.followLatest()
  elapse(PENDING_GESTURE_CAP_MS)
  elapse(QUIET_REVEAL_MS)
  assert.equal(hook.result.current.revealed, true)
})

test('a newer settled reader intent re-arms the reveal under its own authority', () => {
  const { elapse } = mountHiddenEntry()
  // Jump-to-latest is visible above the composer while the transcript is
  // still hidden. It advances reader intent and settles at once.
  hook.result.current.followLatest()
  elapse(QUIET_REVEAL_MS)
  elapse(QUIET_REVEAL_MS)
  assert.equal(hook.result.current.revealed, true)
})
