import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import useDialogFocus from '../useDialogFocus.js'

// A split workspace: an app pane whose key request dialog blocks only that
// pane, and a chat pane beside it that stays usable while the dialog is open.
function workspace() {
  const element = (name, parent = null) => {
    const node = {
      name, parentElement: parent, children: [], inert: false, isConnected: true,
      focus() { globalThis.document.activeElement = node },
      contains(other) {
        for (let at = other; at; at = at.parentElement) if (at === node) return true
        return false
      },
      querySelectorAll: () => [],
    }
    parent?.children.push(node)
    return node
  }
  const body = element('body')
  globalThis.document = {
    body, activeElement: body, addEventListener() {}, removeEventListener() {},
  }
  const appPane = element('app pane', body)
  // Like AppCanvas, every frame version the app renders sits in one branch.
  const frames = element('app frames', appPane)
  const appFrame = element('app frame', frames)
  const overlay = element('key request overlay', appPane)
  const dialog = element('key request', overlay)
  const notNow = element('Not now', dialog)
  const chatPane = element('chat pane', body)
  const composer = element('chat composer', chatPane)
  return { body, appPane, frames, appFrame, dialog, notNow, composer }
}

function openKeyDialog(dom) {
  const options = {
    containerRef: { current: dom.dialog },
    initialFocusRef: { current: dom.notNow },
    inertBoundaryRef: { current: dom.appPane },
    modal: false,
  }
  return renderHook(open => useDialogFocus({ ...options, open }), true)
}

const settle = () => new Promise(resolve => queueMicrotask(resolve))

afterEach(() => { delete globalThis.document })

test('closing a pane-local dialog leaves focus in the neighbouring pane the owner moved to', async () => {
  const dom = workspace()
  dom.appFrame.focus()
  const hook = openKeyDialog(dom)
  await settle()
  assert.equal(document.activeElement, dom.notNow, 'opened from inside its pane, it takes focus')

  dom.composer.focus()
  hook.rerender(false)
  assert.equal(document.activeElement, dom.composer)
  hook.unmount()
})

test('closing a pane-local dialog from inside it gives focus back to the app', async () => {
  const dom = workspace()
  dom.appFrame.focus()
  const hook = openKeyDialog(dom)
  await settle()

  hook.rerender(false)
  assert.equal(document.activeElement, dom.appFrame)
  hook.unmount()
})

test('a pane-local dialog removed with focus in it gives focus back to the app', async () => {
  const dom = workspace()
  dom.appFrame.focus()
  const hook = openKeyDialog(dom)
  await settle()

  // A removed element drops focus to the body before React runs the cleanup.
  document.activeElement = dom.body
  hook.unmount()
  assert.equal(document.activeElement, dom.appFrame)
})

// An app canvas keeps every frame version in one stable branch. A rebuild adds
// a hidden incoming frame and then promotes it, all while the key request
// stays open: neither frame may take keys the request blocks.
test('a frame swapped in while a pane-local dialog is open stays blocked', async () => {
  const dom = workspace()
  const { frames } = dom
  const blocked = node => {
    for (let at = node; at; at = at.parentElement) if (at.inert) return true
    return false
  }
  const liveFrame = dom.appFrame
  liveFrame.focus()
  const hook = openKeyDialog(dom)
  await settle()

  const incomingFrame = { name: 'incoming frame', parentElement: frames, inert: false }
  frames.children.push(incomingFrame)
  assert.ok(blocked(liveFrame) && blocked(incomingFrame), 'both frames are blocked while the swap buffers')
  frames.children.splice(frames.children.indexOf(liveFrame), 1)
  assert.ok(blocked(incomingFrame), 'the promoted frame is still blocked')
  assert.ok(!blocked(dom.composer), 'the chat beside the app stays usable')

  hook.rerender(false)
  assert.ok(!blocked(incomingFrame), 'closing the request lets the app have its keys back')
  hook.unmount()
})
