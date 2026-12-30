/* Behavioral coverage for the ChatView scroll controller's React lifecycle. */

import test from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import { PIN_OFFSET } from '../../components/ChatView/chatContract.js'
import useScrollMode from '../../components/ChatView/useScrollMode.js'
import { readingPositionFor } from '../../components/ChatView/scroll/readingPositions.js'

function fakeElement(fields = {}) {
  const listeners = new Map()
  return {
    clientHeight: 500,
    scrollHeight: 900,
    scrollTop: 400,
    offsetHeight: 0,
    offsetTop: 0,
    dataset: {},
    parentElement: null,
    style: { setProperty() {} },
    ownerDocument: { documentElement: {} },
    querySelector() { return null },
    querySelectorAll() { return [] },
    getBoundingClientRect() { return { top: 0, bottom: 0, height: 0 } },
    addEventListener(type, handler) { listeners.set(type, handler) },
    removeEventListener(type, handler) {
      if (listeners.get(type) === handler) listeners.delete(type)
    },
    ...fields,
  }
}

/** Clamp scrollTop writes to the scroll range, as a browser does. Follow asks
 *  for the browser's own end rather than a computed integer target, so tests
 *  that assert where it lands need this part of the browser. */
function clampScrollWrites(scroll) {
  let top = scroll.scrollTop
  Object.defineProperty(scroll, 'scrollTop', {
    configurable: true,
    enumerable: true,
    get: () => top,
    set: value => {
      top = Math.max(0, Math.min(value, scroll.scrollHeight - scroll.clientHeight))
    },
  })
  return scroll
}

function installBrowserEnvironment({ observers = [], frames = null } = {}) {
  const previous = {
    window: globalThis.window,
    document: globalThis.document,
    ResizeObserver: globalThis.ResizeObserver,
    MutationObserver: globalThis.MutationObserver,
    localStorage: globalThis.localStorage,
    requestAnimationFrame: globalThis.requestAnimationFrame,
    cancelAnimationFrame: globalThis.cancelAnimationFrame,
    getComputedStyle: globalThis.getComputedStyle,
  }
  const stored = new Map()
  globalThis.localStorage = {
    getItem(key) { return stored.has(key) ? stored.get(key) : null },
    setItem(key, value) { stored.set(key, String(value)) },
    removeItem(key) { stored.delete(key) },
    clear() { stored.clear() },
  }
  globalThis.window = {
    addEventListener() {},
    removeEventListener() {},
    visualViewport: null,
  }
  globalThis.document = {
    activeElement: null,
    visibilityState: 'visible',
    addEventListener() {},
    removeEventListener() {},
  }
  globalThis.ResizeObserver = class {
    constructor(callback) {
      this.callback = callback
      this.disconnected = false
      this.observed = new Set()
      observers.push(this)
    }
    observe(target) { this.observed.add(target) }
    unobserve(target) { this.observed.delete(target) }
    disconnect() { this.disconnected = true }
  }
  globalThis.MutationObserver = class {
    observe() {}
    disconnect() {}
  }
  globalThis.requestAnimationFrame = frames
    ? callback => {
        frames.push(callback)
        return frames.length
      }
    : () => 1
  globalThis.cancelAnimationFrame = () => {}
  globalThis.getComputedStyle = () => ({ paddingBottom: '0px', scrollPaddingTop: 'auto' })
  return () => Object.assign(globalThis, previous)
}

function mountTailController(chatId, overrides = {}) {
  const listeners = new Map()
  const listenerOptions = new Map()
  const lastUser = fakeElement({
    dataset: { cid: 'user-1', key: 'user-1' },
    offsetTop: 0,
    offsetHeight: 40,
  })
  const assistant = fakeElement({
    dataset: { key: 'assistant-tail' },
    offsetTop: 100,
    offsetHeight: 300,
  })
  const list = fakeElement({ offsetHeight: 400 })
  const scroll = fakeElement({
    scrollTop: 400,
    scrollHeight: 900,
    clientHeight: 500,
    addEventListener(type, listener, options) {
      listeners.set(type, listener)
      listenerOptions.set(type, options)
    },
    removeEventListener(type, listener) {
      if (listeners.get(type) === listener) listeners.delete(type)
    },
    contains(node) {
      for (let current = node; current; current = current.parentElement) {
        if (current === this) return true
      }
      return false
    },
    querySelector(selector) {
      if (selector === '.chat__list') return list
      if (selector.includes('data-key="assistant-tail"')) return assistant
      if (selector.includes('data-cid="user-1"')) return lastUser
      return null
    },
    querySelectorAll(selector) {
      if (selector === '.chat__msg[data-key]') return [assistant]
      if (selector === '.chat__msg--user[data-cid]') return [lastUser]
      return []
    },
  })
  scroll.parentElement = fakeElement()
  const messages = [
    { role: 'user', cid: 'user-1', content: 'Question' },
    { role: 'assistant', cid: 'assistant-tail', content: 'Answer' },
  ]
  const args = {
    chatId,
    scrollRef: { current: scroll },
    spacerRef: { current: fakeElement() },
    lastUserMsgRef: { current: lastUser },
    chatRef: { current: fakeElement() },
    footRef: { current: fakeElement({ offsetHeight: 80 }) },
    messages,
    messagesRef: { current: messages },
    initialEntryPhase: 'ready',
    ownsReadingPosition: true,
    ...overrides,
  }
  const hook = renderHook(useScrollMode, args)
  return { hook, listeners, listenerOptions, scroll, list, assistant, args }
}


test('transcript changes keep one scroll owner after the first row mounts', () => {
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers })

  const lastUser = fakeElement({ offsetTop: 120, offsetHeight: 40 })
  const list = fakeElement({ offsetHeight: 720 })
  const scroll = fakeElement({
    querySelector(selector) {
      return selector === '.chat__list' ? list : null
    },
    querySelectorAll(selector) {
      return selector === '.chat__msg--user[data-cid]' ? [lastUser] : []
    },
  })
  scroll.parentElement = fakeElement()
  const spacer = fakeElement()
  const chat = fakeElement()
  const foot = fakeElement({ offsetHeight: 80 })
  const base = {
    chatId: 'stream-lifecycle',
    scrollRef: { current: scroll },
    spacerRef: { current: spacer },
    lastUserMsgRef: { current: lastUser },
    chatRef: { current: chat },
    footRef: { current: foot },
    messagesRef: { current: [] },
    pendingMessagesLength: 0,
    initialEntryPhase: 'history',
    ownsReadingPosition: true,
  }

  try {
    const messages = [{ role: 'user', cid: 'u1', content: 'Question' }]
    base.messagesRef.current = messages
    const hook = renderHook(useScrollMode, { ...base, messages })
    assert.equal(observers.length, 1)

    const streamed = [{ ...messages[0], content: 'Question, still streaming' }]
    base.messagesRef.current = streamed
    hook.rerender({ ...base, messages: streamed })
    assert.equal(observers.length, 1,
      'content changes stay on the existing ResizeObserver and gesture owner')
    assert.equal(observers[0].disconnected, false)

    const nextRow = [...streamed, { role: 'assistant', content: 'Answer' }]
    base.messagesRef.current = nextRow
    hook.rerender({ ...base, messages: nextRow })
    assert.equal(observers.length, 2,
      'adding a transcript row may reinstall the DOM lifecycle')
    assert.equal(observers[0].disconnected, true)
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a pin landed before the transcript mounts is published on the mounted scroller', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, scroll, args } = mountTailController('empty-chat-first-send', {
      scrollRef: { current: null },
      messages: [],
      messagesRef: { current: [] },
    })
    // The empty chat renders no scroller: the first send lands its pin first.
    const intent = hook.result.current.captureSendIntent({ isFirstUserMsg: true })
    const pin = hook.result.current.commitSendIntent({ cid: 'user-1', intent })
    assert.equal(pin.kind, 'PIN_USER_MSG')
    assert.equal(scroll.dataset.scrollMode, undefined)

    // The same commit then mounts the transcript with its first row.
    const messages = [{ role: 'user', cid: 'user-1', content: 'Question' }]
    args.scrollRef.current = scroll
    args.messagesRef.current = messages
    hook.rerender({ ...args, messages })
    assert.equal(scroll.dataset.scrollMode, 'PIN_USER_MSG',
      'no later send commit is needed to publish the mode the chat already owns')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('nested controls own their input until native edge handoff reaches the transcript', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, listenerOptions, scroll } = mountTailController('nested-input-owner')
    assert.equal(listenerOptions.get('wheel').passive, true,
      'intent observation must not delay or cancel native scrolling')
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')

    const editor = {
      parentElement: scroll,
      closest(selector) { return selector.startsWith('textarea,') ? this : null },
    }
    listeners.get('keydown')({
      type: 'keydown', key: 'End', shiftKey: false, target: editor,
    })
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'End moves the inline caret, not the outer conversation')

    const nested = {
      parentElement: scroll,
      scrollTop: 10,
      scrollHeight: 180,
      clientHeight: 60,
      closest(selector) {
        return selector === '[data-chat-scroll-region], .chat__scroll' ? this : null
      },
    }
    const outerTop = scroll.scrollTop
    const preventDefault = () => assert.fail('wheel movement must stay browser-native')
    listeners.get('wheel')({
      type: 'wheel', deltaY: 80, shiftKey: false, target: nested, timeStamp: 1000,
      preventDefault,
    })
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'a nested vertical surface keeps the wheel while it can move')
    assert.equal(nested.scrollTop, 10, 'the controller never writes the nested position')
    assert.equal(scroll.scrollTop, outerTop, 'the controller leaves outer movement to the browser')

    nested.scrollTop = 120
    listeners.get('wheel')({
      type: 'wheel', deltaY: 80, shiftKey: false, target: nested, timeStamp: 1050,
      preventDefault,
    })
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM',
      'an edge input can reach the transcript without a custom quiet-time gate')
    assert.equal(nested.scrollTop, 120)
    assert.equal(scroll.scrollTop, outerTop, 'native handoff does not manually forward wheel deltas')
    assert.equal(listeners.has('touchmove'), false,
      'no cancelable touch handoff substitutes manual movement for native panning')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a history prepend preserves the latest coordinate while touch still owns scrolling', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant } = mountTailController(
      'pagination-touch-compensation',
    )
    assistant.getBoundingClientRect = () => ({
      top: assistant.offsetTop - scroll.scrollTop,
      bottom: assistant.offsetTop - scroll.scrollTop + assistant.offsetHeight,
      height: assistant.offsetHeight,
    })
    listeners.get('pointerdown')({
      pointerType: 'touch', clientY: 100, target: scroll,
    })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    const request = hook.result.current.capturePaginationRequest()
    const snapshot = hook.result.current.preparePaginationPrepend(request)
    const before = scroll.scrollTop

    assistant.offsetTop += 600
    scroll.scrollHeight += 600
    assert.equal(hook.result.current.restorePaginationPrepend(snapshot), true)
    assert.equal(scroll.scrollTop, before + 600,
      'the same content remains under the finger after rows are inserted above it')

    const versionAfterRestore = hook.result.current
      .capturePaginationRequest().readerIntentVersion
    listeners.get('scroll')()
    assert.equal(
      hook.result.current.capturePaginationRequest().readerIntentVersion,
      versionAfterRestore,
      'the exact compensation scroll event is not mistaken for reader movement',
    )
    listeners.get('scroll')()
    assert.equal(
      hook.result.current.capturePaginationRequest().readerIntentVersion,
      versionAfterRestore,
      'coalescing differences cannot turn a second matching compensation event into intent',
    )

    const stale = snapshot
    listeners.get('touchend')({ touches: [] })
    listeners.get('keydown')({ type: 'keydown', key: 'PageUp', target: scroll })
    scroll.scrollTop -= 100
    listeners.get('scroll')()
    const newerReaderTop = scroll.scrollTop
    assistant.offsetTop += 300
    scroll.scrollHeight += 300
    assert.equal(hook.result.current.restorePaginationPrepend(stale), false)
    assert.equal(scroll.scrollTop, newerReaderTop,
      'an older response cannot overwrite newer reader intent')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a newer follow action keeps ownership when an older page response arrives', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, scroll } = mountTailController('pagination-newer-follow')
    clampScrollWrites(scroll)
    const request = hook.result.current.capturePaginationRequest()

    hook.result.current.followLatest()
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')
    const snapshot = hook.result.current.preparePaginationPrepend(request)
    assert.equal(snapshot.mode.kind, 'FOLLOW_BOTTOM',
      'the older request cannot demote a newer Jump to latest action')

    scroll.scrollHeight += 600
    assert.equal(hook.result.current.restorePaginationPrepend(snapshot), true)
    assert.equal(scroll.scrollTop, scroll.scrollHeight - scroll.clientHeight,
      'the compensated prepend retains live-tail geometry and semantic follow')
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('an in-flight escape from follow captures the moving reader, not stale follow', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant } = mountTailController(
      'pagination-reader-escapes-follow',
    )
    assistant.getBoundingClientRect = () => ({
      top: assistant.offsetTop - scroll.scrollTop,
      bottom: assistant.offsetTop - scroll.scrollTop + assistant.offsetHeight,
      height: assistant.offsetHeight,
    })
    hook.result.current.followLatest()
    const request = hook.result.current.capturePaginationRequest()
    listeners.get('pointerdown')({
      pointerType: 'touch', clientY: 100, target: scroll,
    })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    scroll.scrollTop -= 80
    listeners.get('scroll')()

    const snapshot = hook.result.current.preparePaginationPrepend(request)
    assert.equal(snapshot.mode.kind, 'ANCHOR_AT',
      'physical reader movement wins before its quiet-edge mode transition')
    const before = scroll.scrollTop
    assistant.offsetTop += 600
    scroll.scrollHeight += 600
    assert.equal(hook.result.current.restorePaginationPrepend(snapshot), true)
    assert.equal(scroll.scrollTop, before + 600,
      'the prepend preserves the escaping reader instead of returning to the tail')
    listeners.get('touchend')({ touches: [] })
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('an assistive disclosure click freezes follow before the body expands', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant } = mountTailController(
      'assistive-disclosure-click',
    )
    hook.result.current.followLatest()
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')

    const disclosure = fakeElement({
      dataset: { scrollAnchorKey: 'tool-header' },
      offsetHeight: 32,
      parentElement: assistant,
      getAttribute(name) { return name === 'aria-expanded' ? 'false' : null },
      getBoundingClientRect() {
        return { top: 300, bottom: 332, height: 32 }
      },
      closest(selector) {
        if (selector.startsWith('button.chat__')) return this
        if (selector === '.chat__msg[data-key]') return assistant
        return null
      },
    })
    assistant.children = [disclosure]
    const before = scroll.scrollTop

    listeners.get('click')({ type: 'click', detail: 0, target: disclosure })

    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'a zero-detail click latches the chosen header like touch and keyboard')
    assert.equal(scroll.scrollTop, before,
      'preparing the expansion never moves the viewport')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('an assistive click on a plain control gives the scroll back on the next frame', () => {
  const observers = []
  const frames = []
  const restoreBrowser = installBrowserEnvironment({ observers, frames })
  try {
    const { hook, listeners, scroll, list, assistant } = mountTailController('assistive-plain-click')
    clampScrollWrites(scroll)
    hook.result.current.followLatest()
    const option = fakeElement({ parentElement: assistant, closest: () => null })

    listeners.get('click')({ type: 'click', detail: 0, target: option })
    while (frames.length) frames.shift()()
    list.offsetHeight += 200
    scroll.scrollHeight += 200
    observers.at(-1).callback([{ target: list }])

    assert.equal(scroll.scrollTop, 600, 'the growing reply is followed at once')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a live-tail disclosure keeps following as its current response grows', async () => {
  const observers = []
  const frames = []
  const restoreBrowser = installBrowserEnvironment({ observers, frames })
  try {
    const { hook, listeners, scroll, list, assistant } = mountTailController(
      'live-tail-disclosure-follow',
    )
    clampScrollWrites(scroll)
    assistant.dataset.activeAssistant = 'true'
    const disclosure = fakeElement({
      parentElement: assistant,
      getAttribute(name) { return name === 'aria-expanded' ? 'false' : null },
      closest(selector) {
        if (selector.startsWith('button.chat__')) return this
        if (selector === '[data-current-response="true"]') return assistant
        if (selector === '.chat__msg[data-key]') return assistant
        return null
      },
    })
    hook.result.current.followLatest()

    listeners.get('pointerdown')({
      type: 'pointerdown', pointerType: 'mouse', button: 0, target: disclosure,
    })
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')

    assistant.offsetHeight += 300
    list.offsetHeight += 300
    scroll.scrollHeight += 300
    observers[0].callback([{ target: list }])
    assert.equal(scroll.scrollTop, 400,
      'layout remains deferred while the disclosure press owns the viewport')

    listeners.get('pointerup')({ pointerType: 'mouse' })
    frames.splice(0).forEach(callback => callback())
    await new Promise(resolve => setTimeout(resolve, 5))
    assert.equal(scroll.scrollTop, scroll.scrollHeight - scroll.clientHeight,
      'releasing the disclosure follows the expanded current-response tail')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('physical movement after a newer follow action remains the latest authority', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant } = mountTailController(
      'pagination-follow-then-reader-escape',
    )
    assistant.getBoundingClientRect = () => ({
      top: assistant.offsetTop - scroll.scrollTop,
      bottom: assistant.offsetTop - scroll.scrollTop + assistant.offsetHeight,
      height: assistant.offsetHeight,
    })
    const request = hook.result.current.capturePaginationRequest()
    hook.result.current.followLatest()
    listeners.get('pointerdown')({
      pointerType: 'touch', clientY: 100, target: scroll,
    })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    scroll.scrollTop -= 80
    listeners.get('scroll')()

    const snapshot = hook.result.current.preparePaginationPrepend(request)
    assert.equal(snapshot.mode.kind, 'ANCHOR_AT',
      'Jump cannot outrank physical movement that happened after it')
    const before = scroll.scrollTop
    assistant.offsetTop += 600
    scroll.scrollHeight += 600
    assert.equal(hook.result.current.restorePaginationPrepend(snapshot), true)
    assert.equal(scroll.scrollTop, before + 600,
      'the response preserves the reader who moved away from the tail')
    listeners.get('touchend')({ touches: [] })
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a follow action after physical movement remains the latest authority', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll } = mountTailController(
      'pagination-reader-then-follow',
    )
    const request = hook.result.current.capturePaginationRequest()
    listeners.get('pointerdown')({
      pointerType: 'touch', clientY: 100, target: scroll,
    })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    scroll.scrollTop -= 80
    listeners.get('scroll')()
    listeners.get('touchend')({ touches: [] })
    hook.result.current.followLatest()

    const snapshot = hook.result.current.preparePaginationPrepend(request)
    assert.equal(snapshot.mode.kind, 'FOLLOW_BOTTOM',
      'the later explicit follow action supersedes the earlier movement')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('reader movement before the queued pagination event remains authoritative', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant } = mountTailController(
      'pagination-reader-before-programmatic-event',
    )
    assistant.getBoundingClientRect = () => ({
      top: assistant.offsetTop - scroll.scrollTop,
      bottom: assistant.offsetTop - scroll.scrollTop + assistant.offsetHeight,
      height: assistant.offsetHeight,
    })
    listeners.get('pointerdown')({
      pointerType: 'touch', clientY: 100, target: scroll,
    })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    const request = hook.result.current.capturePaginationRequest()
    const snapshot = hook.result.current.preparePaginationPrepend(request)
    assistant.offsetTop += 600
    scroll.scrollHeight += 600
    assert.equal(hook.result.current.restorePaginationPrepend(snapshot), true)
    const versionAfterRestore = hook.result.current
      .capturePaginationRequest().readerIntentVersion

    scroll.scrollTop -= 80
    listeners.get('scroll')()
    assert.ok(
      hook.result.current.capturePaginationRequest().readerIntentVersion
        > versionAfterRestore,
      'a different coordinate is genuine reader movement, not compensation',
    )
    const readerTop = scroll.scrollTop
    assert.equal(hook.result.current.restorePaginationPrepend(snapshot), false)
    assert.equal(scroll.scrollTop, readerTop,
      'the stale prepend cannot overwrite movement that beat its queued event')
    listeners.get('touchend')({ touches: [] })
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a prepend commit cannot settle momentum before viewport compensation', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant, args } = mountTailController(
      'pagination-momentum-commit',
    )
    assistant.getBoundingClientRect = () => ({
      top: assistant.offsetTop - scroll.scrollTop,
      bottom: assistant.offsetTop - scroll.scrollTop + assistant.offsetHeight,
      height: assistant.offsetHeight,
    })
    listeners.get('pointerdown')({
      pointerType: 'touch', clientY: 100, target: scroll,
    })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    scroll.scrollTop -= 60
    listeners.get('scroll')()
    listeners.get('touchend')({ touches: [] })

    const request = hook.result.current.capturePaginationRequest()
    const snapshot = hook.result.current.preparePaginationPrepend(request)
    const before = scroll.scrollTop
    assistant.offsetTop += 600
    scroll.scrollHeight += 600
    const nextMessages = [
      { role: 'assistant', cid: 'older-row', content: 'Older answer' },
      ...args.messages,
    ]
    args.messagesRef.current = nextMessages
    hook.rerender({ ...args, messages: nextMessages })

    assert.equal(hook.result.current.restorePaginationPrepend(snapshot), true,
      'the message-count effect reinstall must not replace the captured mode')
    assert.equal(scroll.scrollTop, before + 600,
      'the same content remains under momentum after the prepend commit')
    listeners.get('scroll')()
    scroll.scrollTop -= 10
    listeners.get('scroll')()
    listeners.get('scrollend')()
    assert.equal(hook.result.current.capturePaginationRequest().mode.kind, 'ANCHOR_AT',
      'upward momentum remains upward after its scrollTop coordinate is translated')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a newer same-generation send pin keeps ownership over an older page response', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook } = mountTailController('pagination-newer-send-pin')
    const request = hook.result.current.capturePaginationRequest()
    const intent = hook.result.current.captureSendIntent({ isFirstUserMsg: false })
    const pin = hook.result.current.commitSendIntent({
      cid: 'newer-user-message',
      intent,
    })
    assert.equal(pin.kind, 'PIN_USER_MSG')
    assert.equal(
      hook.result.current.capturePaginationRequest().readerIntentVersion,
      request.readerIntentVersion,
      'Send is newer semantic intent even when no physical scroll occurred',
    )

    const snapshot = hook.result.current.preparePaginationPrepend(request)
    assert.equal(snapshot.mode, pin,
      'the late page response cannot demote the newer send pin to an anchor')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a newer same-generation question hold keeps ownership over an older page response', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook } = mountTailController('pagination-newer-question-hold')
    const request = hook.result.current.capturePaginationRequest()
    const submission = hook.result.current.freezeQuestionSubmission()
    assert.equal(
      hook.result.current.capturePaginationRequest().readerIntentVersion,
      request.readerIntentVersion,
      'question submission can supersede pagination without a physical scroll',
    )

    const snapshot = hook.result.current.preparePaginationPrepend(request)
    assert.equal(snapshot.mode, submission.mode,
      'the late page response cannot replace the submitted-question hold')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})
// R1: the reservation is a pure function of tail geometry. Growth wholly above
// the latest user row moves the row and the list together, so the same room
// remains on every pass. A one-pass "retire" left the next layout pass to
// restore the room, which read as blank space appearing below the chat.
for (const [label, enter, expectedMode] of [
  ['follow mode', hook => hook.result.current.followLatest(), 'FOLLOW_BOTTOM'],
  ['a held anchor', hook => hook.result.current.revealAnchor('assistant-tail', 0), 'ANCHOR_AT'],
]) {
  test(`growth above the latest user row keeps the same reservation in ${label}`, () => {
    const observers = []
    const restoreBrowser = installBrowserEnvironment({ observers })
    try {
      const { hook, scroll, list, args } = mountTailController(
        `disclosure-reservation-${expectedMode}`,
      )
      enter(hook)
      assert.equal(scroll.dataset.scrollMode, expectedMode)

      list.offsetHeight = 300
      observers[0].callback([{ target: list }])
      assert.equal(args.spacerRef.current.style.height, '200px')

      // One expansion wholly above the row: row and list grow by the same 100px.
      // The row started at offsetTop 0, where the pin target clamps at 0; from
      // 100 the target is 100 - PIN_OFFSET(4), so the exact formula yields 196.
      scroll.querySelector('.chat__msg--user[data-cid="user-1"]').offsetTop = 100
      list.offsetHeight = 400
      observers[0].callback([{ target: list }])
      assert.equal(args.spacerRef.current.style.height, '196px',
        'the formula is stable across passes; no pass may retire or restore room')
      observers[0].callback([{ target: list }])
      assert.equal(args.spacerRef.current.style.height, '196px')
      hook.unmount()
    } finally {
      restoreBrowser()
    }
  })
}

test('question response resumes the exact follow intent captured at submit', () => {
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers })
  try {
    const { hook, listeners, scroll, args } = mountTailController('question-follow-owner')
    const target = { parentElement: scroll, closest: () => null }

    listeners.get('wheel')({
      type: 'wheel', deltaY: 80, shiftKey: false, target,
    })
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')

    const submission = hook.result.current.freezeQuestionSubmission()
    assert.equal(submission.mode.kind, 'ANCHOR_AT')
    assert.equal(submission.mode.questionSubmitBaseMode.kind, 'FOLLOW_BOTTOM')
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    assert.equal(args.spacerRef.current.style.height, '500px')

    scroll.clientHeight = 620
    observers[0].callback([{ target: scroll }])
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'keyboard close cannot release the submission before response activity')

    hook.result.current.resumeQuestionSubmissionOnResponse(submission)
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM',
      'the first visible continuation restores the captured follow mode')
    assert.equal(args.spacerRef.current.style.height, '220px',
      'response release consumes the question reservation before following')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('question preparation reserves through an existing touch contact', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant, args } = mountTailController(
      'question-prepared-touch-owner',
    )
    const card = fakeElement({
      offsetTop: 550,
      offsetHeight: 280,
      isConnected: true,
      dataset: { scrollAnchorKey: 'question-touch-card' },
      getBoundingClientRect: () => ({
        top: 550 - scroll.scrollTop,
        bottom: 830 - scroll.scrollTop,
        height: 280,
      }),
      closest(selector) {
        return selector === '.chat__msg[data-key]' ? assistant : null
      },
    })
    const wrapper = fakeElement({
      offsetHeight: 0,
      children: [card],
      parentElement: assistant,
    })
    card.parentElement = wrapper
    assistant.children = [wrapper]
    assistant.querySelectorAll = selector => (
      selector === '[data-scroll-anchor-key]' ? [card] : []
    )

    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    hook.result.current.prepareQuestionSubmission(card)
    assert.equal(args.spacerRef.current.style.height, '500px',
      'a resting second finger cannot defer the pre-click reservation')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('question activation preserves its prepared card anchor before the submitting paint', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, scroll, assistant, args } = mountTailController(
      'question-prepared-anchor-owner',
    )
    assistant.offsetTop = 0
    assistant.offsetHeight = 800
    assistant.getBoundingClientRect = () => ({
      top: assistant.offsetTop - scroll.scrollTop,
      bottom: assistant.offsetTop + assistant.offsetHeight - scroll.scrollTop,
      height: assistant.offsetHeight,
    })
    const card = fakeElement({
      offsetTop: 550,
      offsetHeight: 280,
      isConnected: true,
      dataset: { scrollAnchorKey: 'question-prepared-card' },
      getBoundingClientRect: () => ({
        top: 550 - scroll.scrollTop,
        bottom: 830 - scroll.scrollTop,
        height: 280,
      }),
      closest(selector) {
        return selector === '.chat__msg[data-key]' ? assistant : null
      },
    })
    const questionBlock = fakeElement({
      offsetTop: 520,
      offsetHeight: 310,
      children: [card],
    })
    const copySurface = fakeElement({
      offsetTop: 0,
      offsetHeight: 0,
      children: [questionBlock],
      parentElement: assistant,
    })
    card.parentElement = questionBlock
    questionBlock.parentElement = copySurface
    assistant.children = [copySurface]
    assistant.querySelectorAll = selector => (
      selector === '[data-scroll-anchor-key]' ? [card] : []
    )

    const preparedSubmission = hook.result.current.prepareQuestionSubmission(card)
    assert.deepEqual(preparedSubmission.mode.part, [0, 0, 0])
    assert.equal(preparedSubmission.mode.targetKey, 'question-prepared-card')
    assert.equal(preparedSubmission.mode.offset, 150)
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    assert.equal(scroll.scrollTop, 400,
      'pointerdown does not wait for click to establish the card hold')
    assert.equal(args.spacerRef.current.style.height, '500px',
      'pointerdown pre-reserves the known keyboard-close viewport')

    // Model the browser's focus/keyboard clamp between pointerdown and click.
    scroll.scrollTop = 300
    const submission = hook.result.current.freezeQuestionSubmission({
      questionCard: card,
      preparedSubmission,
    })

    assert.equal(scroll.scrollTop, 400,
      'the prepared pointerdown coordinate is restored synchronously on submit')
    assert.equal(args.spacerRef.current.style.height, '500px',
      'reservation sizing commits in the same question-freeze transaction')
    assert.equal(submission.mode.questionSubmitBaseMode.kind, 'FOLLOW_BOTTOM')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('reader movement after question preparation invalidates its stale follow base', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant } = mountTailController(
      'question-prepared-reader-override-owner',
    )
    const card = fakeElement({
      offsetTop: 550,
      offsetHeight: 280,
      isConnected: true,
      dataset: { scrollAnchorKey: 'question-reader-card' },
      getBoundingClientRect: () => ({
        top: 550 - scroll.scrollTop,
        bottom: 830 - scroll.scrollTop,
        height: 280,
      }),
      closest(selector) {
        return selector === '.chat__msg[data-key]' ? assistant : null
      },
    })
    const wrapper = fakeElement({
      offsetHeight: 0,
      children: [card],
      parentElement: assistant,
    })
    card.parentElement = wrapper
    assistant.children = [wrapper]
    assistant.querySelectorAll = selector => (
      selector === '[data-scroll-anchor-key]' ? [card] : []
    )

    const preparedSubmission = hook.result.current.prepareQuestionSubmission(card)
    listeners.get('wheel')({
      type: 'wheel', deltaY: -120, shiftKey: false, target: card,
    })
    scroll.scrollTop = 280
    listeners.get('scroll')()
    const cardTopAtClick = card.getBoundingClientRect().top

    const submission = hook.result.current.freezeQuestionSubmission({
      questionCard: card,
      preparedSubmission,
    })
    assert.equal(card.getBoundingClientRect().top, cardTopAtClick,
      'click preserves the newer reader coordinate instead of the press coordinate')
    assert.equal(submission.mode.questionSubmitBaseMode.kind, 'ANCHOR_AT')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('an abandoned question press restores its exact pre-activation mode', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, scroll, assistant, args } = mountTailController(
      'question-prepared-cancel-owner',
    )
    const card = fakeElement({
      offsetTop: 550,
      offsetHeight: 280,
      isConnected: true,
      dataset: { scrollAnchorKey: 'question-cancel-card' },
      getBoundingClientRect: () => ({
        top: 550 - scroll.scrollTop,
        bottom: 830 - scroll.scrollTop,
        height: 280,
      }),
      closest(selector) {
        return selector === '.chat__msg[data-key]' ? assistant : null
      },
    })
    const wrapper = fakeElement({
      offsetHeight: 0,
      children: [card],
      parentElement: assistant,
    })
    card.parentElement = wrapper
    assistant.children = [wrapper]
    assistant.querySelectorAll = selector => (
      selector === '[data-scroll-anchor-key]' ? [card] : []
    )

    const prepared = hook.result.current.prepareQuestionSubmission(card)
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    assert.equal(args.spacerRef.current.style.height, '500px')
    assert.equal(hook.result.current.cancelQuestionSubmission(prepared), true)
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    assert.equal(args.spacerRef.current.style.height, '100px')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('cancelling a failed-submission retry restores that failed-card hold', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant } = mountTailController(
      'question-retry-cancel-owner',
    )
    const target = { parentElement: scroll, closest: () => null }
    listeners.get('wheel')({
      type: 'wheel', deltaY: 80, shiftKey: false, target,
    })
    const failedSubmission = hook.result.current.freezeQuestionSubmission()

    const card = fakeElement({
      offsetTop: 550,
      offsetHeight: 300,
      isConnected: true,
      dataset: { scrollAnchorKey: 'question-retry-card' },
      getBoundingClientRect: () => ({
        top: 550 - scroll.scrollTop,
        bottom: 850 - scroll.scrollTop,
        height: 300,
      }),
      closest(selector) {
        return selector === '.chat__msg[data-key]' ? assistant : null
      },
    })
    const wrapper = fakeElement({
      offsetHeight: 0,
      children: [card],
      parentElement: assistant,
    })
    card.parentElement = wrapper
    assistant.children = [wrapper]
    assistant.querySelectorAll = selector => (
      selector === '[data-scroll-anchor-key]' ? [card] : []
    )

    const retry = hook.result.current.prepareQuestionSubmission(card)
    assert.notEqual(retry.mode, failedSubmission.mode)
    assert.equal(hook.result.current.cancelQuestionSubmission(retry), true)
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'retry cancellation returns to the failed card, not the original follow')
    hook.result.current.resumeQuestionSubmissionOnResponse(failedSubmission)
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM',
      'the restored failed submission keeps its original response authority')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('touch-blocked response release replays spacer and follow together', async () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, args } = mountTailController(
      'question-response-touch-owner',
    )
    const target = { parentElement: scroll, closest: () => null }
    listeners.get('wheel')({
      type: 'wheel', deltaY: 80, shiftKey: false, target,
    })
    const submission = hook.result.current.freezeQuestionSubmission()
    assert.equal(args.spacerRef.current.style.height, '500px')

    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    hook.result.current.resumeQuestionSubmissionOnResponse(submission)
    assert.equal(args.spacerRef.current.style.height, '500px',
      'the resting finger keeps the old geometry until ownership yields')
    listeners.get('touchend')({ touches: [] })
    await new Promise(resolve => setTimeout(resolve, 10))
    assert.equal(args.spacerRef.current.style.height, '100px',
      'touch release replays the deferred spacer before following')
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('question response cannot restore follow after a newer reader scroll', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll } = mountTailController(
      'question-reader-override-owner',
    )
    const target = { parentElement: scroll, closest: () => null }

    listeners.get('wheel')({
      type: 'wheel', deltaY: 80, shiftKey: false, target,
    })
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')

    listeners.get('wheel')({
      type: 'wheel', deltaY: -120, shiftKey: false, target,
    })
    scroll.scrollTop -= 120
    listeners.get('scroll')()

    const submission = hook.result.current.freezeQuestionSubmission()
    assert.equal(submission.mode.questionSubmitBaseMode.kind, 'ANCHOR_AT')

    hook.result.current.resumeQuestionSubmissionOnResponse(submission)
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'new response content cannot revive follow after the reader moved')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a no-scroll tail relatch preserves the queued send-time pin decision', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll } = mountTailController('queued-pin-owner')
    const intent = hook.result.current.captureSendIntent({ isFirstUserMsg: false })
    assert.equal(intent.willPin, true)

    listeners.get('wheel')({
      type: 'wheel', deltaY: 80, shiftKey: false,
      target: { parentElement: scroll, closest: () => null },
    })
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')

    hook.result.current.commitSendIntent({ cid: 'queued-user-2', intent })
    assert.equal(scroll.dataset.scrollMode, 'PIN_USER_MSG',
      'a clamped gesture expresses follow but is not a newer scroll generation')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a focused inline editor keeps one current owner across keyboard and growth races', () => {
  const scrollListeners = new Map()
  const frames = []
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers, frames })

  let scroll
  const row = fakeElement({
    dataset: { key: 'assistant-question' },
    offsetTop: 100,
    offsetHeight: 300,
    getBoundingClientRect() {
      return { top: this.offsetTop - scroll.scrollTop, bottom: 400 - scroll.scrollTop }
    },
  })
  const lastUser = fakeElement({
    dataset: { cid: 'user-1', key: 'user-1' },
    offsetTop: 0,
    offsetHeight: 40,
  })
  const list = fakeElement({ offsetHeight: 400 })
  scroll = fakeElement({
    scrollTop: 40,
    scrollHeight: 900,
    clientHeight: 500,
    getBoundingClientRect() { return { top: 0, bottom: 500, height: 500 } },
    addEventListener(type, listener) { scrollListeners.set(type, listener) },
    removeEventListener(type, listener) {
      if (scrollListeners.get(type) === listener) scrollListeners.delete(type)
    },
    querySelector(selector) {
      if (selector === '.chat__list') return list
      if (selector.includes('data-key="assistant-question"')) return row
      if (selector.includes('data-cid="user-1"')) return lastUser
      return null
    },
    querySelectorAll(selector) {
      if (selector === '.chat__msg[data-key]') return [row]
      if (selector === '.chat__msg--user[data-cid]') return [lastUser]
      return []
    },
    contains(node) { return node === editor },
  })
  scroll.parentElement = fakeElement()
  const scrollRef = { current: scroll }
  const messages = [
    { role: 'user', cid: 'user-1', content: 'Question' },
    { role: 'assistant', cid: 'assistant-question', content: '' },
  ]
  const hookArgs = {
    chatId: 'inline-growth-lifecycle',
    scrollRef,
    spacerRef: { current: fakeElement() },
    lastUserMsgRef: { current: lastUser },
    chatRef: { current: fakeElement() },
    footRef: { current: fakeElement({
      offsetHeight: 70,
      getBoundingClientRect() {
        return { top: scroll.clientHeight - 70, bottom: scroll.clientHeight }
      },
    }) },
    messages,
    messagesRef: { current: messages },
    initialEntryPhase: 'ready',
    hasTranscript: true,
    ownsReadingPosition: true,
  }
  let editorHeight = 38
  let editorHeightReads = 0
  const editorContentTop = 320
  const editor = {
    dataset: { chatInlineEditor: 'question-answer' },
    get offsetHeight() {
      editorHeightReads += 1
      return editorHeight
    },
    getBoundingClientRect() {
      const top = editorContentTop - scroll.scrollTop
      return { top, bottom: top + editorHeight, height: editorHeight }
    },
    closest: () => null,
  }

  const flushFrames = () => {
    while (frames.length) frames.shift()()
  }

  try {
    const hook = renderHook(useScrollMode, hookArgs)
    assert.equal(typeof scrollListeners.get('beforeinput'), 'function')
    assert.equal(typeof scrollListeners.get('input'), 'function')
    assert.equal(observers.length, 1,
      'an unfocused chat installs no editor-specific observer')

    globalThis.document.activeElement = editor
    scrollListeners.get('focusin')({ target: editor })
    assert.equal(observers.length, 1,
      'the focused editor joins the chat’s existing resize transaction')
    assert.equal(observers[0].observed.has(editor), true)
    assert.equal(editorHeightReads, 0,
      'focus does not synchronously measure the editor')
    scroll.clientHeight = 300
    scroll.scrollTop = 140 // Native keyboard caret reveal moves the transcript.
    observers[0].callback()
    assert.equal(scroll.scrollTop, 140,
      'keyboard resize adopts the focused field’s caret-visible position')

    scrollListeners.get('beforeinput')({ target: editor })
    scroll.scrollTop = 160 // A native caret nudge on the first letter.
    scrollListeners.get('input')({ target: editor })
    flushFrames()
    assert.equal(scroll.scrollTop, 140,
      'a first letter that does not grow a still-visible field keeps its pre-edit position')
    assert.equal(editor.getBoundingClientRect().bottom <= 222, true,
      'the restored position keeps the whole field above the composer')
    assert.equal(editorHeightReads, 0,
      'ordinary text input performs no synchronous field-size reads')

    const beforeGrowth = scroll.scrollTop
    scrollListeners.get('beforeinput')({ target: editor })
    editorHeight = 72
    scrollListeners.get('input')({ target: editor })
    observers[0].callback([{
      target: editor,
      borderBoxSize: [{ blockSize: editorHeight }],
    }])
    assert.equal(scroll.scrollTop > beforeGrowth, true,
      'field growth moves the answer upward instead of extending below the composer')
    assert.equal(editor.getBoundingClientRect().bottom <= 222, true,
      'the whole multiline writing surface remains in the usable viewport')
    flushFrames()

    scrollListeners.get('beforeinput')({ target: editor })
    editorHeight = 100
    scrollListeners.get('input')({ target: editor })
    scroll.clientHeight = 260
    scroll.scrollTop = 200 // A later keyboard frame selects a newer caret hold.
    observers[0].callback([{
      target: editor,
      borderBoxSize: [{ blockSize: editorHeight }],
    }])
    assert.equal(editor.getBoundingClientRect().bottom <= 182, true,
      'a combined keyboard and growth frame reveals above the resized composer edge')
    flushFrames()

    scrollListeners.get('beforeinput')({ target: editor })
    editorHeight = 120
    scrollListeners.get('input')({ target: editor })
    scrollListeners.get('pointerdown')({
      type: 'pointerdown', pointerType: 'mouse', button: 0, target: editor,
    })
    scroll.scrollTop = 90
    scrollListeners.get('scroll')()
    observers[0].callback([{
      target: editor,
      borderBoxSize: [{ blockSize: editorHeight }],
    }])
    flushFrames()
    assert.equal(scroll.scrollTop, 90,
      'a newer reader gesture owns the viewport instead of the edit correction')

    hook.unmount()
    assert.equal(scrollListeners.has('beforeinput'), false)
    assert.equal(scrollListeners.has('input'), false)
  } finally {
    restoreBrowser()
  }
})

test('a caret nudge in a lower answer holds that answer when a row above it grows', () => {
  const scrollListeners = new Map()
  const frames = []
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers, frames })

  let scroll
  let aboveHeight = 300
  const placed = (fields, layoutTop) => fakeElement({
    ...fields,
    get offsetTop() { return layoutTop() },
    getBoundingClientRect() {
      const top = layoutTop() - scroll.scrollTop
      return { top, bottom: top + this.offsetHeight, height: this.offsetHeight }
    },
  })
  const list = fakeElement({ offsetHeight: 1000 })
  // A is the topmost row in view; B below it holds the answer being typed.
  const rowA = placed({ dataset: { key: 'assistant-a' }, get offsetHeight() { return aboveHeight } }, () => 0)
  const rowB = placed({ dataset: { key: 'assistant-b' }, offsetHeight: 400 }, () => aboveHeight)
  const card = placed({
    dataset: { scrollAnchorKey: 'draft-b', questionId: 'q-b' }, offsetHeight: 200,
  }, () => aboveHeight + 100)
  const editor = placed({
    dataset: { chatInlineEditor: 'question-answer' }, offsetHeight: 38,
  }, () => aboveHeight + 150)
  for (const row of [rowA, rowB]) row.parentElement = list
  rowB.children = [card]
  card.parentElement = rowB
  card.children = [editor]
  editor.parentElement = card
  rowB.querySelectorAll = selector => (selector === '[data-scroll-anchor-key]' ? [card] : [])
  const closest = chain => selector => chain.find(([match]) => selector === match)?.[1] ?? null
  editor.closest = closest([
    ['[data-scroll-anchor-key]', card], ['[data-question-id]', card], ['.chat__msg[data-key]', rowB],
  ])
  card.closest = closest([['[data-scroll-anchor-key]', card], ['.chat__msg[data-key]', rowB]])
  const lastUser = fakeElement({ dataset: { cid: 'user-1', key: 'user-1' } })
  scroll = fakeElement({
    scrollTop: 100,
    clientHeight: 500,
    get scrollHeight() { return aboveHeight + 900 },
    getBoundingClientRect() { return { top: 0, bottom: 500, height: 500 } },
    addEventListener(type, listener) { scrollListeners.set(type, listener) },
    removeEventListener(type, listener) {
      if (scrollListeners.get(type) === listener) scrollListeners.delete(type)
    },
    querySelector(selector) {
      if (selector === '.chat__list') return list
      if (selector.includes('data-key="assistant-a"')) return rowA
      if (selector.includes('data-key="assistant-b"')) return rowB
      if (selector.includes('data-cid="user-1"')) return lastUser
      return null
    },
    querySelectorAll(selector) {
      if (selector === '.chat__msg[data-key]') return [rowA, rowB]
      if (selector === '.chat__msg--user[data-cid]') return [lastUser]
      return []
    },
    contains(node) { return [rowA, rowB, card, editor].includes(node) },
  })
  scroll.parentElement = fakeElement()
  const messages = [
    { role: 'user', cid: 'user-1', content: 'Question' },
    { role: 'assistant', cid: 'assistant-a', content: 'Earlier' },
    { role: 'assistant', cid: 'assistant-b', content: '' },
  ]
  const flushFrames = () => {
    while (frames.length) frames.shift()()
  }

  try {
    const hook = renderHook(useScrollMode, {
      chatId: 'caret-nudge-editor-hold',
      scrollRef: { current: scroll },
      spacerRef: { current: fakeElement() },
      lastUserMsgRef: { current: lastUser },
      chatRef: { current: fakeElement() },
      footRef: { current: fakeElement({
        offsetHeight: 70,
        getBoundingClientRect() { return { top: scroll.clientHeight - 70, bottom: scroll.clientHeight } },
      }) },
      messages,
      messagesRef: { current: messages },
      initialEntryPhase: 'ready',
      hasTranscript: true,
      ownsReadingPosition: true,
    })
    // The reader scrolls up from the tail so that A is the topmost row.
    scrollListeners.get('pointerdown')({
      type: 'pointerdown', pointerType: 'mouse', button: 0, target: scroll,
    })
    scroll.scrollTop = 100
    scrollListeners.get('scroll')()
    scrollListeners.get('pointerup')?.({ type: 'pointerup', pointerType: 'mouse', target: scroll })
    flushFrames()
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    assert.equal(scroll.scrollTop, 100)

    globalThis.document.activeElement = editor
    scrollListeners.get('focusin')({ target: editor })
    const editorTop = editor.getBoundingClientRect().top

    scrollListeners.get('beforeinput')({ target: editor })
    scroll.scrollTop = 120 // A native caret nudge on a keystroke.
    scrollListeners.get('input')({ target: editor })
    flushFrames()
    assert.equal(editor.getBoundingClientRect().top, editorTop,
      'the still-visible field keeps its pre-keystroke place')

    aboveHeight = 400 // Row A grows after the keystroke.
    observers[0].callback()
    assert.equal(editor.getBoundingClientRect().top, editorTop,
      'growth above the field does not push the answer being typed')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('visible FOLLOW_BOTTOM survives repeated Markdown-sized content growth', () => {
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers })
  try {
    const { hook, scroll, list, assistant } = mountTailController(
      'markdown-growth-follow',
    )
    clampScrollWrites(scroll)
    hook.result.current.followLatest()
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')

    for (const addedHeight of [64, 148, 96, 240]) {
      assistant.offsetHeight += addedHeight
      list.offsetHeight += addedHeight
      scroll.scrollHeight += addedHeight
      observers[0].callback([{ target: list }])
      assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM',
        'rendering structure cannot manufacture a reading hold')
      assert.equal(scroll.scrollTop, scroll.scrollHeight - scroll.clientHeight,
        'each visible section or reserved media frame follows the physical tail')
    }

    scroll.clientHeight = 420
    observers[0].callback([{ target: scroll }])
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM',
      'viewport geometry preserves the semantic mode')
    assert.equal(scroll.scrollTop, scroll.scrollHeight - scroll.clientHeight,
      'the existing follow intent owns the resized physical tail')

    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('off-bottom direction correction stays held while the live reply grows', () => {
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers })
  try {
    const { hook, listeners, scroll, list, assistant } = mountTailController(
      'off-bottom-stream-hold',
    )
    const target = { parentElement: scroll, closest: () => null }
    hook.result.current.followLatest()
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')

    // Move far into older content, then make the small toward-newer correction
    // that used to clear the escape latch without ever reaching the tail.
    listeners.get('wheel')({
      type: 'wheel', deltaY: -280, shiftKey: false, target,
    })
    scroll.scrollTop = 120
    listeners.get('scroll')()
    listeners.get('wheel')({
      type: 'wheel', deltaY: 20, shiftKey: false, target,
    })
    scroll.scrollTop = 140
    listeners.get('scroll')()
    listeners.get('scrollend')()

    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'settlement must hold the actual off-bottom reading position')
    const heldTop = scroll.scrollTop

    assistant.offsetHeight += 300
    list.offsetHeight += 300
    scroll.scrollHeight += 300
    observers[0].callback([{ target: list }])

    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    assert.equal(scroll.scrollTop, heldTop,
      'continued streaming must not pull the held reader to the live tail')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a transcript commit does not settle an in-flight wheel gesture or restore its old anchor', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, args } = mountTailController('wheel-commit-ownership')
    const settledCount = () => window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length
    const target = { parentElement: scroll, closest: () => null }

    listeners.get('wheel')({ type: 'wheel', deltaY: 80, shiftKey: false, target })
    scroll.scrollTop = 250
    listeners.get('scroll')()
    assert.equal(settledCount(), 0,
      'the reader owns the viewport until scrollend, not merely until its first event')

    hook.rerender({ ...args, messages: [...args.messages, { role: 'assistant', cid: 'new-row' }] })
    assert.equal(settledCount(), 0,
      'a message-count reinstall cannot prematurely restore or settle the old location')
    assert.equal(scroll.scrollTop, 250)

    scroll.scrollTop = 280
    listeners.get('scroll')()
    listeners.get('scrollend')()
    assert.equal(settledCount(), 1)
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    assert.equal(scroll.scrollTop, 280, 'the completed gesture holds its final position')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('message commits do not restart the quiet edge of one wheel gesture', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, args } = mountTailController('wheel-quiet-deadline')
    const target = { parentElement: scroll, closest: () => null }
    const settledCount = () => window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length
    listeners.get('wheel')({ type: 'wheel', deltaY: -80, target })
    scroll.scrollTop = 250
    listeners.get('scroll')()

    for (let i = 1; i <= 5; i += 1) {
      t.mock.timers.tick(100)
      hook.rerender({ ...args, messages: [...args.messages, ...Array.from({ length: i }, (_, n) => ({
        role: 'assistant', cid: `commit-${n}`,
      }))] })
      if (i === 2) assert.equal(settledCount(), 0)
      if (i >= 3) assert.equal(settledCount(), 1,
        'only real movement extends the 250ms quiet window')
    }
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a later scroll renews the quiet edge, but hiding disarms it', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, args } = mountTailController('wheel-renew-deadline')
    const target = { parentElement: scroll, closest: () => null }
    const settledCount = () => window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length
    listeners.get('wheel')({ type: 'wheel', deltaY: -80, target })
    scroll.scrollTop = 250
    listeners.get('scroll')()
    t.mock.timers.tick(100)
    scroll.scrollTop = 270
    listeners.get('scroll')()
    t.mock.timers.tick(150)
    assert.equal(settledCount(), 0)
    t.mock.timers.tick(100)
    assert.equal(settledCount(), 1)

    listeners.get('wheel')({ type: 'wheel', deltaY: -80, target })
    scroll.scrollTop = 280
    listeners.get('scroll')()
    hook.rerender({ ...args, ownsReadingPosition: false })
    assert.equal(settledCount(), 2, 'exit settles the moved coordinate once')
    t.mock.timers.tick(1000)
    assert.equal(settledCount(), 2, 'the old quiet timer cannot run on hidden DOM')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('unmount settles once and disarms the pending quiet edge', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll } = mountTailController('wheel-unmount-deadline')
    listeners.get('wheel')({ type: 'wheel', deltaY: -80,
      target: { parentElement: scroll, closest: () => null } })
    scroll.scrollTop = 250
    listeners.get('scroll')()
    hook.unmount()
    const settledCount = () => window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length
    assert.equal(settledCount(), 1)
    t.mock.timers.tick(1000)
    assert.equal(settledCount(), 1)
  } finally {
    restoreBrowser()
  }
})

for (const replacement of ['removed', 'replaced']) test(`detaching a ${replacement} scroll element retires its wheel timer without persisting old geometry`, t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const restoreBrowser = installBrowserEnvironment()
  try {
    const chatId = `detached-wheel-${replacement}`
    const { hook, listeners, scroll, args } = mountTailController(chatId)
    listeners.get('wheel')({ type: 'wheel', deltaY: -80,
      target: { parentElement: scroll, closest: () => null } })
    scroll.scrollTop = 250
    listeners.get('scroll')()
    args.scrollRef.current = replacement === 'removed' ? null : { ...scroll, scrollTop: 0 }
    hook.rerender({ ...args, messages: [...args.messages, { role: 'assistant', cid: 'new-row' }] })
    t.mock.timers.tick(1000)
    assert.equal(window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length, 0)
    assert.notEqual(readingPositionFor(chatId)?.kind, 'ANCHOR_AT',
      'the detached viewport is not a reading coordinate')
    hook.unmount()
    assert.notEqual(readingPositionFor(chatId)?.kind, 'ANCHOR_AT',
      'cleanup cannot persist the replacement element as the old gesture')
  } finally {
    restoreBrowser()
  }
})

test('replacing a touched scroll element releases the missing-lift gate', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, args } = mountTailController('detached-touch')
    const target = { parentElement: scroll, closest: () => null }
    listeners.get('pointerdown')({ pointerType: 'touch', clientY: 100, target })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    assert.equal(hook.result.current.gestureWindowUntilRef.current, Number.POSITIVE_INFINITY)
    args.scrollRef.current = { ...scroll, scrollTop: 0 }
    hook.rerender({ ...args, messages: [...args.messages, { role: 'assistant', cid: 'new-row' }] })
    assert.equal(hook.result.current.gestureWindowUntilRef.current, 0)
    const newScroll = args.scrollRef.current
    listeners.get('wheel')({ type: 'wheel', deltaY: -80,
      target: { parentElement: newScroll, closest: () => null } })
    newScroll.scrollTop = 230
    listeners.get('scroll')()
    listeners.get('scrollend')()
    assert.equal(window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length, 1,
    'the replacement element takes fresh gesture ownership')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('ownership transfer settles a dirty wheel before freezing the outgoing coordinate', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, args } = mountTailController('wheel-owner-transfer')
    const target = { parentElement: scroll, closest: () => null }
    listeners.get('wheel')({ type: 'wheel', deltaY: -80, shiftKey: false, target })
    scroll.scrollTop = 250
    listeners.get('scroll')()

    hook.rerender({ ...args, ownsReadingPosition: false })
    assert.equal(window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length, 1,
    'the outgoing surface settles before it freezes the reading coordinate')
    assert.equal(scroll.scrollTop, 250)

    hook.rerender({ ...args, ownsReadingPosition: true })
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    assert.equal(scroll.scrollTop, 250, 'the incoming surface restores that final coordinate')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('chat exit saves the dirty wheel endpoint for re-entry', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, assistant, args } = mountTailController('wheel-chat-exit')
    assistant.getBoundingClientRect = () => ({
      top: assistant.offsetTop - scroll.scrollTop,
      bottom: assistant.offsetTop + assistant.offsetHeight - scroll.scrollTop,
      height: assistant.offsetHeight,
    })
    const target = { parentElement: scroll, closest: () => null }
    listeners.get('wheel')({ type: 'wheel', deltaY: -80, shiftKey: false, target })
    scroll.scrollTop = 250
    listeners.get('scroll')()

    hook.rerender({ ...args, chatId: 'other-chat' })
    assert.equal(window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length, 1,
    'chat exit settles the outgoing wheel before persistence')
    assert.equal(readingPositionFor('wheel-chat-exit')?.kind, 'ANCHOR_AT')
    hook.rerender(args)
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    assert.equal(scroll.scrollTop, 250, 're-entry restores the last reader-chosen position')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('hiding a chat settles its touched position even when lift goes to the next surface', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, args } = mountTailController('touch-owner-exit')
    const target = { parentElement: scroll, closest: () => null }
    listeners.get('pointerdown')({ pointerType: 'touch', clientY: 100, target })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    scroll.scrollTop = 250
    listeners.get('scroll')()
    hook.rerender({ ...args, ownsReadingPosition: false })
    assert.equal(window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length, 1)
    assert.equal(readingPositionFor('touch-owner-exit')?.kind, 'ANCHOR_AT')
    hook.rerender(args)
    assert.equal(scroll.scrollTop, 250)
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('chat replacement settles touched position before the old chat persists', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll, args } = mountTailController('touch-chat-exit')
    const target = { parentElement: scroll, closest: () => null }
    listeners.get('pointerdown')({ pointerType: 'touch', clientY: 100, target })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    scroll.scrollTop = 250
    listeners.get('scroll')()
    hook.rerender({ ...args, chatId: 'other-chat' })
    assert.equal(window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length, 1)
    assert.equal(readingPositionFor('touch-chat-exit')?.kind, 'ANCHOR_AT')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

for (const boundary of ['hide', 'chat change', 'unmount']) test(`an untouched finger releases its pending input on ${boundary}`, t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const restoreBrowser = installBrowserEnvironment()
  try {
    const chatId = `no-scroll-touch-${boundary}`
    const { hook, listeners, scroll, args } = mountTailController(chatId)
    const target = { parentElement: scroll, closest: () => null }
    listeners.get('pointerdown')({ pointerType: 'touch', clientY: 100, target })
    listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    assert.equal(hook.result.current.gestureWindowUntilRef.current, Number.POSITIVE_INFINITY)
    const originalMode = scroll.dataset.scrollMode
    const gestureWindow = hook.result.current.gestureWindowUntilRef

    if (boundary === 'hide') hook.rerender({ ...args, ownsReadingPosition: false })
    else if (boundary === 'chat change') hook.rerender({ ...args, chatId: 'other-chat' })
    else hook.unmount()

    assert.equal(gestureWindow.current, 0, 'leaving the surface ends pending input immediately')
    assert.equal(window.__mobiusChatScrollTrace.events
      .filter(event => event.event === 'reader:scroll-settled').length, 0,
    'contact without movement does not fabricate a reading anchor')
    assert.equal(scroll.dataset.scrollMode, originalMode)
    t.mock.timers.tick(2000)
    assert.equal(gestureWindow.current, 0, 'an old safety-cap timer cannot revive the gesture')
    if (boundary !== 'unmount') {
      hook.rerender(args)
      assert.equal(hook.result.current.gestureWindowUntilRef.current, 0)
      hook.unmount()
    }
  } finally {
    restoreBrowser()
  }
})

test('a hidden chat performs no scroll work and returns to its saved hold', () => {
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers })
  try {
    const mounted = mountTailController('background-hold')
    const { hook, scroll, list, assistant, args } = mounted
    hook.result.current.followLatest()
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')
    const visibleTop = scroll.scrollTop

    hook.rerender({ ...args, ownsReadingPosition: false })
    assert.equal(observers[0].disconnected, true,
      'the outgoing chat removes its layout observer')
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'leaving freezes follow into an exact reading coordinate')

    assistant.offsetHeight += 300
    list.offsetHeight += 300
    scroll.scrollHeight += 300
    assert.equal(scroll.scrollTop, visibleTop,
      'content may grow while hidden without moving the retained transcript')

    hook.rerender({ ...args, ownsReadingPosition: true })
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'return restores a hold and never manufactures follow intent')
    assert.equal(scroll.scrollTop, visibleTop,
      'return preserves the pre-background visible coordinate')

    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

for (const input of ['wheel', 'touch']) test(`exiting during an unrevealed ${input} gesture cannot reveal the hidden transcript`, t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const restoreBrowser = installBrowserEnvironment()
  try {
    const chatId = `hidden-before-reveal-${input}`
    const { hook, listeners, scroll, args } = mountTailController(chatId)
    const target = { parentElement: scroll, closest: () => null }
    if (input === 'touch') {
      listeners.get('pointerdown')({ pointerType: 'touch', clientY: 100, target })
      listeners.get('touchstart')({ touches: [{ identifier: 1 }] })
    } else {
      listeners.get('wheel')({ type: 'wheel', deltaY: -80, target })
    }
    scroll.scrollTop = 250
    listeners.get('scroll')()
    assert.equal(hook.result.current.revealed, false)
    hook.rerender({ ...args, ownsReadingPosition: false })
    t.mock.timers.tick(100)
    assert.equal(hook.result.current.revealed, false,
      'outgoing settlement must persist only, not schedule a reveal on hidden DOM')
    assert.equal(readingPositionFor(chatId)?.kind, 'ANCHOR_AT')
    hook.rerender(args)
    t.mock.timers.tick(50)
    assert.equal(hook.result.current.revealed, true, 'the returning owner can reveal normally')
    assert.equal(scroll.scrollTop, 250)
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

// Model the real scroll box and row rects: a hidden prefix can clamp the
// physical viewport while the controller retains its semantic reading hold.
function mountHeldRefreshController(chatId) {
  const mounted = mountTailController(chatId)
  const { scroll, list, assistant, listeners } = mounted
  scroll.getBoundingClientRect = () => ({ top: 0, bottom: 500, height: 500 })
  assistant.getBoundingClientRect = () => ({
    top: assistant.offsetTop - scroll.scrollTop,
    bottom: assistant.offsetTop + assistant.offsetHeight - scroll.scrollTop,
    height: assistant.offsetHeight,
  })
  assistant.offsetHeight = 1000
  list.offsetHeight = 1100
  scroll.scrollHeight = 1600
  listeners.get('wheel')({ type: 'wheel', deltaY: -100, target: scroll })
  scroll.scrollTop = 500
  listeners.get('scroll')()
  listeners.get('scrollend')()
  return mounted
}

for (const phase of ['preparing', 'cache-validating']) {
  test(`a retained reading hold is repaired before refreshed ${phase} contents reveal`, (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    const observers = []
    const restoreBrowser = installBrowserEnvironment({ observers })
    let mounted
    try {
      mounted = mountHeldRefreshController(`refresh-${phase}`)
      const { hook, scroll, list, assistant, args } = mounted
      t.mock.timers.tick(50)
      assert.equal(hook.result.current.revealed, true)
      hook.rerender({ ...args, initialEntryPhase: phase })
      // The hidden replacement shrank the scroll range. Its complete commit
      // then moves the same addressed row without changing message count.
      scroll.scrollTop = 0
      assistant.offsetTop = 600
      list.offsetHeight = 1600
      scroll.scrollHeight = 2100
      hook.rerender({ ...args, initialEntryPhase: 'ready' })
      assert.equal(scroll.scrollTop, 1000,
        'ready must repair the retained hold in the layout commit, not after a visible frame')
      assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
        'refresh must preserve reading intent rather than creating follow or pin authority')
      const activeObserver = observers.filter(observer => !observer.disconnected).at(-1)
      activeObserver.callback([])
      assert.equal(scroll.scrollTop, 1000,
        'the later resize delivery must be an idempotent verification')
    } finally {
      mounted?.hook.unmount()
      restoreBrowser()
    }
  })
}

test('a temporarily missing nested refresh target does not retarget the reading hold', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers })
  let mounted
  try {
    mounted = mountHeldRefreshController('refresh-missing-part')
    const { hook, scroll, assistant, args, listeners } = mounted
    const part = fakeElement({ offsetTop: 100, offsetHeight: 1000 })
    part.getBoundingClientRect = () => ({
      top: part.offsetTop - scroll.scrollTop,
      bottom: part.offsetTop + part.offsetHeight - scroll.scrollTop,
    })
    assistant.children = [part]
    listeners.get('wheel')({ type: 'wheel', deltaY: -100, target: scroll })
    listeners.get('scroll')()
    listeners.get('scrollend')()
    t.mock.timers.tick(50)
    const saved = JSON.parse(localStorage.getItem('chat-reading-position'))['refresh-missing-part']
    assert.deepEqual(saved.part, [0])
    hook.rerender({ ...args, initialEntryPhase: 'preparing' })
    assistant.children = []
    scroll.scrollTop = 0
    hook.rerender({ ...args, initialEntryPhase: 'ready' })
    assert.equal(scroll.scrollTop, 0,
      'an absent part must not silently resolve against the enormous parent row')
    const retained = JSON.parse(localStorage.getItem('chat-reading-position'))['refresh-missing-part']
    assert.deepEqual(retained.part, [0], 'temporary absence must not destroy the saved location')
    assistant.children = [part]
    observers.filter(observer => !observer.disconnected).at(-1).callback([])
    assert.equal(scroll.scrollTop, 500, 'the same hold resumes once its part returns')
  } finally {
    mounted?.hook.unmount()
    restoreBrowser()
  }
})

test('refresh anchor repair yields to newer reader input', () => {
  const restoreBrowser = installBrowserEnvironment()
  let mounted
  try {
    mounted = mountHeldRefreshController('refresh-reader-owns')
    const { hook, scroll, assistant, args, listeners } = mounted
    listeners.get('wheel')({ type: 'wheel', deltaY: -100, target: scroll })
    assistant.offsetTop = 600
    hook.rerender({ ...args, initialEntryPhase: 'cached' })
    assert.equal(scroll.scrollTop, 500,
      'a pending wheel gesture owns the viewport even when the retained anchor moved')
  } finally {
    mounted?.hook.unmount()
    restoreBrowser()
  }
})

test('refreshing unchanged anchored geometry adds no scroll writes', () => {
  const restoreBrowser = installBrowserEnvironment()
  let mounted
  try {
    mounted = mountHeldRefreshController('refresh-no-write')
    const { hook, scroll, args } = mounted
    // Commit the gesture's new semantic mode before measuring steady refresh.
    hook.rerender({ ...args, initialEntryPhase: 'cached' })
    let top = scroll.scrollTop
    let writes = 0
    Object.defineProperty(scroll, 'scrollTop', {
      get: () => top,
      set(value) { writes += 1; top = value },
    })
    hook.rerender({ ...args, initialEntryPhase: 'cached' })
    hook.rerender({ ...args, initialEntryPhase: 'ready' })
    assert.equal(writes, 0, 'a refresh is not a second automatic scroll authority')
  } finally {
    mounted?.hook.unmount()
    restoreBrowser()
  }
})

test('an empty chat keeps its first-send pin when the transcript mounts', () => {
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers })
  try {
    const scrollRef = { current: null }
    const spacerRef = { current: null }
    const messagesRef = { current: [] }
    const args = {
      chatId: 'empty-first-send',
      scrollRef,
      spacerRef,
      lastUserMsgRef: { current: null },
      chatRef: { current: null },
      footRef: { current: null },
      messages: [],
      messagesRef,
      initialEntryPhase: 'ready',
      ownsReadingPosition: true,
    }
    const hook = renderHook(useScrollMode, args)
    const intent = hook.result.current.captureSendIntent({ isFirstUserMsg: true })
    hook.result.current.commitSendIntent({ cid: 'first-user', intent })

    const userRow = fakeElement({
      dataset: { cid: 'first-user', key: 'first-user' },
      offsetTop: 120,
      offsetHeight: 40,
    })
    const list = fakeElement({ offsetHeight: 160 })
    const scroll = fakeElement({
      scrollTop: 0,
      scrollHeight: 700,
      clientHeight: 500,
      querySelector(selector) {
        if (selector === '.chat__list') return list
        if (selector.includes('data-cid="first-user"')) return userRow
        return null
      },
      querySelectorAll(selector) {
        if (selector === '.chat__msg--user[data-cid]') return [userRow]
        return []
      },
    })
    scroll.parentElement = fakeElement()
    scrollRef.current = scroll
    spacerRef.current = fakeElement()
    args.lastUserMsgRef.current = userRow
    args.chatRef.current = fakeElement()
    args.footRef.current = fakeElement({ offsetHeight: 80 })
    const messages = [{ role: 'user', cid: 'first-user', content: 'Hello' }]
    messagesRef.current = messages
    hook.rerender({ ...args, messages })

    assert.equal(scroll.scrollTop, userRow.offsetTop - PIN_OFFSET,
      'mounting the first row must apply the already-committed send pin')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a same-turn Q&A response start restores prior follow and keeps following growth', () => {
  const observers = []
  const restoreBrowser = installBrowserEnvironment({ observers })
  try {
    const { hook, scroll, list, assistant } = mountTailController(
      'question-follow-handoff',
    )
    clampScrollWrites(scroll)
    hook.result.current.followLatest()
    const submission = hook.result.current.freezeQuestionSubmission()
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT',
      'submitting the answer holds the card through its pending reflow')

    hook.result.current.resumeQuestionSubmissionOnResponse(submission)
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM',
      'the first post-answer activity restores the follow intent that owned the card')

    assistant.offsetHeight += 180
    list.offsetHeight += 180
    scroll.scrollHeight += 180
    observers[0].callback([{ target: list }])
    assert.equal(scroll.scrollTop, scroll.scrollHeight - scroll.clientHeight,
      'resumed output remains attached to the physical tail')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('gesture-start diagnostics add no transcript measurement to the hot path', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, listeners, scroll } = mountTailController(
      'gesture-trace-cost',
    )
    let height = scroll.scrollHeight
    let heightReads = 0
    Object.defineProperty(scroll, 'scrollHeight', {
      configurable: true,
      get() {
        heightReads += 1
        return height
      },
      set(value) { height = value },
    })
    globalThis.window.__mobiusChatScrollTrace = undefined

    const target = { parentElement: scroll, closest: () => null }
    listeners.get('pointerdown')({
      type: 'pointerdown', pointerType: 'mouse', button: 0, target,
    })
    assert.equal(heightReads, 0,
      'claiming reader ownership must not synchronously lay out the transcript')

    scroll.scrollTop -= 20
    listeners.get('scroll')()
    assert.equal(heightReads, 1,
      'the first scroll reads tail geometry once, without a second trace read')
    assert.equal(
      globalThis.window.__mobiusChatScrollTrace.events.at(-1)?.geometry,
      null,
      'hot-path traces remain geometry-free',
    )

    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('stream and row churn cannot restart the absolute reveal deadline', () => {
  const restoreBrowser = installBrowserEnvironment()
  const previousSetTimeout = globalThis.setTimeout
  const previousClearTimeout = globalThis.clearTimeout
  let timerId = 0
  let revealDeadlines = 0
  globalThis.setTimeout = (_callback, delay) => {
    if (delay === 1500) revealDeadlines += 1
    timerId += 1
    return timerId
  }
  globalThis.clearTimeout = () => {}
  try {
    const mounted = mountTailController('fixed-reveal-deadline')
    const { hook, args } = mounted
    assert.equal(revealDeadlines, 1)

    const streamed = args.messages.map(message => ({
      ...message,
      content: `${message.content}\n## A streamed section`,
    }))
    args.messagesRef.current = streamed
    hook.rerender({ ...args, messages: streamed })
    assert.equal(revealDeadlines, 1,
      'content-only streaming must not move the safety cap')

    const nextRow = [
      ...streamed,
      { role: 'assistant', cid: 'assistant-next', content: 'More output' },
    ]
    args.messagesRef.current = nextRow
    hook.rerender({ ...args, messages: nextRow })
    assert.equal(revealDeadlines, 1,
      'even a structural row commit keeps the mount-scoped deadline')
    hook.unmount()
  } finally {
    globalThis.setTimeout = previousSetTimeout
    globalThis.clearTimeout = previousClearTimeout
    restoreBrowser()
  }
})

test('restored-open activity blocks quiet and safety-cap reveal, then wakes on its readiness marker', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const restoreBrowser = installBrowserEnvironment()
  const mutations = []
  globalThis.MutationObserver = class {
    constructor(callback) { this.callback = callback; mutations.push(this) }
    observe(target, options) { this.options = options }
    disconnect() { this.disconnected = true }
  }
  try {
    let pending = true
    // Hold data loading so the pending layout can exist before first restore.
    const { hook, scroll, args } = mountTailController('restore-expanded-ready', {
      initialEntryPhase: 'preparing',
    })
    const query = scroll.querySelector.bind(scroll)
    scroll.querySelector = selector => selector === '[data-reading-layout-pending="true"]'
      ? (pending ? {} : null) : query(selector)
    hook.rerender({ ...args, initialEntryPhase: 'ready' })
    t.mock.timers.tick(2000)
    assert.equal(hook.result.current.revealed, false, 'deadline cannot expose incomplete reading layout')
    assert.equal(scroll.dataset.scrollMode, 'INITIAL')
    const observer = mutations.filter(o => !o.disconnected).at(-1)
    assert.deepEqual(observer.options.attributeFilter, ['data-reading-layout-pending'])
    pending = false
    observer.callback([{ type: 'attributes', attributeName: 'data-reading-layout-pending' }])
    t.mock.timers.tick(50)
    assert.equal(hook.result.current.revealed, true, 'settled or failed detail releases the existing gate')
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    hook.unmount()
  } finally { restoreBrowser() }
})

test('late peer projection repairs the same reading coordinate before an observer can reveal its shift', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, scroll, assistant, list } = mountHeldRefreshController('peer-projection-hold')
    t.mock.timers.tick(50)
    const before = scroll.scrollTop
    assistant.offsetTop += 32
    list.offsetHeight += 32
    scroll.scrollHeight += 32
    hook.result.current.reapplyActiveMode()
    assert.equal(scroll.scrollTop, before + 32)
    assert.equal(scroll.dataset.scrollMode, 'ANCHOR_AT')
    let writes = 0
    let top = scroll.scrollTop
    Object.defineProperty(scroll, 'scrollTop', {
      configurable: true, get: () => top, set: value => { writes++; top = value },
    })
    hook.result.current.reapplyActiveMode()
    assert.equal(writes, 0, 'unchanged projection does not write during ordinary render churn')
    hook.unmount()
  } finally { restoreBrowser() }
})

function mountWithUnreadableSavedRow(chatId) {
  globalThis.localStorage.setItem('chat-reading-position', JSON.stringify({
    [chatId]: { kind: 'ANCHOR_AT', key: 'old-row', offset: 96, at: 1 },
  }))
  const mounted = mountTailController(chatId)
  const oldRow = fakeElement({ dataset: { key: 'old-row' }, offsetTop: 60, offsetHeight: 40 })
  const tailQuery = mounted.scroll.querySelector.bind(mounted.scroll)
  let oldRowCommitted = false
  mounted.scroll.querySelector = selector => (
    oldRowCommitted && selector.includes('data-key="old-row"') ? oldRow : tailQuery(selector)
  )
  const commitOldRow = () => {
    oldRowCommitted = true
    const messages = [{ role: 'user', cid: 'old-row', content: 'Older' }, ...mounted.args.messages]
    mounted.args.messagesRef.current = messages
    mounted.hook.rerender({ ...mounted.args, messages })
  }
  return { ...mounted, commitOldRow }
}

const savedPosition = chatId => JSON.parse(
  globalThis.localStorage.getItem('chat-reading-position') || '{}',
)[chatId]

test('after an offline frame showed the latest messages, the next read restores the saved row', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, commitOldRow } = mountWithUnreadableSavedRow('offline-restart')
    const offline = hook.result.current.capturePaginationRequest().mode
    assert.notEqual(offline.key, 'old-row', 'offline, the latest cached messages show')
    assert.equal(savedPosition('offline-restart')?.key, 'old-row',
      'showing the latest offline keeps the saved position')

    // ChatView commits the server window and this request together.
    commitOldRow()
    hook.result.current.reenterSavedLocation()
    const restored = hook.result.current.capturePaginationRequest().mode
    assert.equal(restored.kind, 'ANCHOR_AT')
    assert.equal(restored.key, 'old-row', 'the server window restores the saved row')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('a reader who moved while offline keeps their place when the server returns', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const { hook, commitOldRow } = mountWithUnreadableSavedRow('offline-moved')
    hook.result.current.followLatest()
    commitOldRow()
    hook.result.current.reenterSavedLocation()
    assert.notEqual(hook.result.current.capturePaginationRequest().mode.key, 'old-row',
      'an explicit reader choice made offline is never overridden')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})

test('the bottom of a window detached from the latest message never becomes follow', () => {
  const restoreBrowser = installBrowserEnvironment()
  try {
    const tailDetachedRef = { current: true }
    const { hook, scroll } = mountTailController('detached-window-bottom', { tailDetachedRef })

    hook.result.current.followLatest()
    assert.notEqual(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM',
      'following a detached bottom would glue the reader to every appended newer page')
    assert.equal(hook.result.current.following, false)

    // Reaching the latest message makes the physical bottom the real tail.
    tailDetachedRef.current = false
    hook.result.current.followLatest()
    assert.equal(scroll.dataset.scrollMode, 'FOLLOW_BOTTOM')
    hook.unmount()
  } finally {
    restoreBrowser()
  }
})
