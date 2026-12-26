/* What a drawing over a new chat is told as the owner writes. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import useNewChatScene from '../../components/AppExtras/useNewChatScene.js'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'

test('once the first message is sent, a drawing hears nothing of the next one', t => {
  const box = { left: 0, top: 0, right: 400, width: 400, height: 800 }
  const caretNode = {}
  const pill = { getBoundingClientRect: () => ({ ...box, top: 700 }), contains: node => node === caretNode }
  const parentElement = { getBoundingClientRect: () => box, querySelector: name => (name === '.chat__pill' ? pill : null), addEventListener() {}, removeEventListener() {} }
  const frames = []
  const fake = {
    window: { getSelection: () => ({ rangeCount: 1, focusNode: caretNode, focusOffset: 0 }) },
    document: { createRange: () => ({ setStart() {}, getBoundingClientRect: () => ({ left: 40, top: 720, height: 20 }) }) },
    ResizeObserver: class { observe() {} disconnect() {} },
    requestAnimationFrame: run => frames.push(run),
    cancelAnimationFrame() {},
  }
  const before = Object.fromEntries(Object.keys(fake).map(key => [key, globalThis[key]]))
  Object.assign(globalThis, fake)
  t.after(() => Object.assign(globalThis, before))

  const anchor = { current: { parentElement } }
  const hook = renderHook(props => useNewChatScene(anchor, props), { text: 'h', active: true })
  const scene = props => {
    hook.rerender(props)
    for (const run of frames.splice(0)) run()
    const { text, caret, edits, empty, leaving } = hook.result.current
    return { text, caret, edits, empty, leaving }
  }
  const caret = { x: 40, y: 730 }
  assert.deepEqual(scene({ text: 'hi', active: true }), { text: 'hi', caret, edits: 2, empty: false, leaving: false })
  const sent = { text: '', caret: null, edits: 2, empty: true, leaving: true }
  assert.deepEqual(scene({ text: '', active: false }), sent)
  assert.deepEqual(scene({ text: 'second one', active: false }), sent)
  hook.unmount()
})
