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
  const appFrame = element('app frame', appPane)
  const overlay = element('key request overlay', appPane)
  const dialog = element('key request', overlay)
  const notNow = element('Not now', dialog)
  const chatPane = element('chat pane', body)
  const composer = element('chat composer', chatPane)
  return { body, appPane, appFrame, dialog, notNow, composer }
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
