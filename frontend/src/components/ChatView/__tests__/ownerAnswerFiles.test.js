import assert from 'node:assert/strict'
import { test } from 'node:test'
import { renderHook, useOwnerAnswerFiles, CLOSED_AT_ONCE_MS } from './ownerCardHarness.js'

// The question block's paperclip is the label of the chat's file input
// (ownerAnswerFiles.jsx): a click opens the chooser by the browser's own
// activation, not a scripted `.click()`, which the owner's desktop Chrome on
// a Mac seemed to refuse while every other control in the block worked.

const target = { requestId: 'r-tone', revision: 3 }
const pdf = name => new File(['pdf'], name, { type: 'application/pdf' })

test('the paperclip is a label for the chat input, which stays rendered: a click opens the chooser with no scripted click', () => {
  const hook = renderHook(useOwnerAnswerFiles, { onUnplaced: () => {} })
  try {
    const { input, inputId } = hook.result.current
    let clicks = 0
    input.ref({ click: () => { clicks += 1 }, addEventListener() {}, removeEventListener() {} })
    const control = hook.result.current.attachControl(target)
    assert.equal(control.htmlFor, inputId)
    assert.equal(input.props.id, inputId)
    assert.equal(control.role, 'button')
    assert.equal(control.tabIndex, 0, 'a stop for the keyboard, as the button was')
    // Out of sight, but rendered, so the label still activates it.
    assert.notEqual(input.props.style.display, 'none')
    assert.notEqual(input.props.style.visibility, 'hidden')
    assert.equal(input.props.style.opacity, 0)
    assert.equal(input.props.tabIndex, -1, 'the paperclip is the stop, not the input')
    let prevented = false
    control.onPointerDown({ pointerType: 'mouse', preventDefault() { prevented = true } })
    control.onClick({ detail: 1, currentTarget: { isConnected: true, focus() {} }, preventDefault() { prevented = true } })
    assert.equal(clicks, 0, 'the label opens it, natively')
    assert.equal(prevented, false, 'the label keeps its default')
    assert.equal(hook.result.current.picking, true, 'the open chooser keeps the owner in the block')
    // The file lands on the entry the click was for.
    const delivered = []
    hook.result.current.attachRef.current = (to, files) => { delivered.push([to, files.map(file => file.name)]); return true }
    hook.result.current.input.props.onChange({ target: { files: [pdf('a.pdf')], value: 'x' } })
    assert.deepEqual(delivered, [[target, ['a.pdf']]])
    assert.equal(hook.result.current.picking, false)
  } finally { hook.unmount() }
})

test('the entry is recorded on the press, before the chooser can open', () => {
  const hook = renderHook(useOwnerAnswerFiles, { onUnplaced: () => {} })
  try {
    hook.result.current.attachControl(target).onPointerDown({ pointerType: 'mouse', preventDefault() {} })
    const delivered = []
    hook.result.current.attachRef.current = (to, files) => { delivered.push([to, files.map(file => file.name)]); return true }
    hook.result.current.input.props.onChange({ target: { files: [pdf('early.pdf')], value: 'x' } })
    assert.deepEqual(delivered, [[target, ['early.pdf']]])
  } finally { hook.unmount() }
})

test('focus the label hands the input during its activation goes back to the paperclip, so the owner is still in the block', async () => {
  const hook = renderHook(useOwnerAnswerFiles, { onUnplaced: () => {} })
  try {
    const focused = []
    const clip = { isConnected: true, focus: options => focused.push(options) }
    hook.result.current.attachControl(target).onClick({ detail: 1, currentTarget: clip, preventDefault() {} })
    hook.result.current.input.props.onFocus()
    assert.deepEqual(focused, [{ preventScroll: true }])
    await new Promise(resolve => setTimeout(resolve, 0))
    hook.result.current.input.props.onFocus()
    assert.equal(focused.length, 1, 'only during that activation')
  } finally { hook.unmount() }
})

test('Enter or Space on the focused paperclip opens the chooser for its entry', () => {
  const hook = renderHook(useOwnerAnswerFiles, { onUnplaced: () => {} })
  try {
    let clicks = 0
    hook.result.current.input.ref({ click: () => { clicks += 1 }, addEventListener() {}, removeEventListener() {} })
    const control = hook.result.current.attachControl(target)
    const key = (name, extra = {}) => {
      let prevented = false
      control.onKeyDown({ key: name, currentTarget: {}, preventDefault() { prevented = true }, ...extra })
      return prevented
    }
    assert.equal(key('Enter'), true)
    assert.equal(clicks, 1)
    assert.equal(key(' '), true, 'Space does not scroll the transcript')
    assert.equal(clicks, 2)
    assert.equal(key(' ', { repeat: true }), true)
    assert.equal(clicks, 2, 'a held key opens it once')
    assert.equal(key('a'), false)
    assert.equal(clicks, 2)
    assert.equal(hook.result.current.picking, true)
    const delivered = []
    hook.result.current.attachRef.current = (to, files) => { delivered.push([to, files.map(file => file.name)]); return true }
    hook.result.current.input.props.onChange({ target: { files: [pdf('k.pdf')], value: 'x' } })
    assert.deepEqual(delivered, [[target, ['k.pdf']]])
  } finally { hook.unmount() }
})

test('an inert paperclip is a label for nothing and no keyboard stop', () => {
  const hook = renderHook(useOwnerAnswerFiles, { onUnplaced: () => {} })
  try {
    assert.deepEqual(hook.result.current.attachControl(target, { disabled: true }), { 'aria-disabled': 'true' })
  } finally { hook.unmount() }
})

// A chooser the browser closes by itself at once (a file dialog already
// pending for the window, out of sight): the entry it was opened for is
// named, so the block can say what happened. A person's own cancel is
// slower, or follows the dialog taking focus, and is not.
function withWindow(run) {
  const added = { window: [], document: [] }
  const on = where => (type, fn) => { added[where].push([type, fn]) }
  const off = where => (type, fn) => { added[where] = added[where].filter(item => item[0] !== type || item[1] !== fn) }
  const fire = (where, type) => { for (const [name, fn] of [...added[where]]) if (name === type) fn() }
  const saved = { window: globalThis.window, document: globalThis.document, now: Date.now }
  let now = 1000
  globalThis.window = { addEventListener: on('window'), removeEventListener: off('window') }
  globalThis.document = { visibilityState: 'visible', addEventListener: on('document'), removeEventListener: off('document') }
  Date.now = () => now
  try {
    return run({ fire, advance: ms => { now += ms } })
  } finally {
    globalThis.window = saved.window
    globalThis.document = saved.document
    Date.now = saved.now
  }
}
function chooserHook() {
  const hook = renderHook(useOwnerAnswerFiles, { onUnplaced: () => {} })
  const node = { listeners: {}, click() {}, addEventListener(type, fn) { this.listeners[type] = fn }, removeEventListener(type) { delete this.listeners[type] } }
  hook.result.current.input.ref(node)
  const press = to => {
    const control = hook.result.current.attachControl(to)
    control.onPointerDown({ pointerType: 'mouse', preventDefault() {} })
    control.onClick({ detail: 1, currentTarget: { isConnected: true, focus() {} }, preventDefault() {} })
  }
  return { hook, cancel: () => node.listeners.cancel(), press }
}

test('a chooser cancelled at once, the window never losing focus, names its entry until a file is chosen', () => withWindow(({ advance }) => {
  const { hook, cancel, press } = chooserHook()
  try {
    assert.equal(hook.result.current.closedAtOnce, null)
    press(target)
    advance(6)
    cancel()
    assert.deepEqual(hook.result.current.closedAtOnce, target)
    assert.equal(hook.result.current.picking, false)
    // A later ordinary cancel leaves the note; a chosen file clears it.
    press(target)
    advance(4000)
    cancel()
    assert.deepEqual(hook.result.current.closedAtOnce, target)
    press(target)
    hook.result.current.attachRef.current = () => true
    hook.result.current.input.props.onChange({ target: { files: [], value: '' } })
    assert.deepEqual(hook.result.current.closedAtOnce, target, 'nothing chosen is not a pick')
    press(target)
    hook.result.current.input.props.onChange({ target: { files: [pdf('ok.pdf')], value: 'x' } })
    assert.equal(hook.result.current.closedAtOnce, null)
  } finally { hook.unmount() }
}))

test('an ordinary cancel names nothing: one after the threshold, or after the window lost focus or was hidden', () => withWindow(({ fire, advance }) => {
  const { hook, cancel, press } = chooserHook()
  try {
    press(target)
    advance(CLOSED_AT_ONCE_MS)
    cancel()
    assert.equal(hook.result.current.closedAtOnce, null, 'a person dismissing the dialog')
    press(target)
    fire('window', 'blur')
    advance(5)
    cancel()
    assert.equal(hook.result.current.closedAtOnce, null, 'the dialog took focus')
    press(target)
    globalThis.document.visibilityState = 'hidden'
    fire('document', 'visibilitychange')
    globalThis.document.visibilityState = 'visible'
    advance(5)
    cancel()
    assert.equal(hook.result.current.closedAtOnce, null, 'a phone chooser hid the page')
    // A blur with no chooser asked for does not spoil the next one.
    fire('window', 'blur')
    press(target)
    advance(5)
    cancel()
    assert.deepEqual(hook.result.current.closedAtOnce, target)
  } finally { hook.unmount() }
}))
