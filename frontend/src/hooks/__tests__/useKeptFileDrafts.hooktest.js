import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import { keptFileDraft } from '../../lib/projectFileDrafts.js'
import { unsavedTextSnapshot } from '../../lib/unsavedText.js'
import useKeptFileDrafts, { KEEP_TYPING_AFTER_MS } from '../useKeptFileDrafts.js'

function memoryStorage() {
  const values = new Map()
  return {
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
  }
}

function listenerTarget(extra = {}) {
  const listeners = new Map()
  return {
    ...extra,
    listeners,
    addEventListener: (type, fn) => listeners.set(type, fn),
    removeEventListener: (type, fn) => { if (listeners.get(type) === fn) listeners.delete(type) },
    fire(type, event = {}) { listeners.get(type)?.(event) },
  }
}

// The owner's browser: its storage, its page and its tab.
function installBrowser(t) {
  const previous = { window: globalThis.window, document: globalThis.document, localStorage: globalThis.localStorage }
  const browser = {
    storage: memoryStorage(),
    window: listenerTarget(),
    document: listenerTarget({ visibilityState: 'visible' }),
  }
  globalThis.localStorage = browser.storage
  globalThis.window = browser.window
  globalThis.document = browser.document
  t.after(() => {
    for (const [name, value] of Object.entries(previous)) {
      if (value === undefined) delete globalThis[name]
      else globalThis[name] = value
    }
  })
  return browser
}

const typing = (content, baseline = 'v1\n', revision = 'r1') => ({ content, baseline, revision })
const kept = path => keptFileDraft('project-1', path, globalThis.localStorage)

test('a file starting unsaved typing is kept at once; more typing is kept after a pause', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  installBrowser(t)
  const view = renderHook(unsaved => useKeptFileDrafts('project-1', unsaved), { 'a.md': typing('v1\na') })
  assert.equal(kept('a.md').content, 'v1\na')
  view.rerender({ 'a.md': typing('v1\nab') })
  view.rerender({ 'a.md': typing('v1\nabc') })
  assert.equal(kept('a.md').content, 'v1\na', 'not on every keystroke')
  t.mock.timers.tick(KEEP_TYPING_AFTER_MS)
  assert.equal(kept('a.md').content, 'v1\nabc')
  // Saved: forgotten at once.
  view.rerender({})
  assert.equal(kept('a.md'), null)
  view.unmount()
})

test('hiding the page keeps the latest typing and sends the waiting save; leaving the page keeps it too', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const browser = installBrowser(t)
  let savesSent = 0
  const view = renderHook(unsaved => useKeptFileDrafts('project-1', unsaved, () => { savesSent += 1 }), { 'a.md': typing('v1\na') })
  view.rerender({ 'a.md': typing('v1\nab') })
  // iOS: the tab goes to the background, and may be discarded there.
  browser.document.visibilityState = 'hidden'
  browser.document.fire('visibilitychange')
  assert.equal(kept('a.md').content, 'v1\nab')
  assert.equal(savesSent, 1)
  browser.document.visibilityState = 'visible'
  browser.document.fire('visibilitychange')
  assert.equal(savesSent, 1, 'coming back sends nothing')
  // A reload or a closed tab.
  view.rerender({ 'a.md': typing('v1\nabc') })
  browser.window.fire('pagehide')
  assert.equal(kept('a.md').content, 'v1\nabc')
  view.unmount()
})

test('closing the project keeps typing that has not saved, and stops asking before the tab closes', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const browser = installBrowser(t)
  const view = renderHook(unsaved => useKeptFileDrafts('project-1', unsaved), { 'a.md': typing('v1\na') })
  view.rerender({ 'a.md': typing('v1\nlast words') })
  const leave = { prevented: false, preventDefault() { this.prevented = true } }
  browser.window.fire('beforeunload', leave)
  assert.equal(leave.prevented, true, 'the browser asks while typing is not saved')
  view.unmount()
  assert.equal(kept('a.md').content, 'v1\nlast words')
  assert.equal(browser.window.listeners.size, 0)
  assert.equal(browser.document.listeners.size, 0)
})

test('nothing unsaved: nothing is kept and the browser does not ask', t => {
  const browser = installBrowser(t)
  const view = renderHook(unsaved => useKeptFileDrafts('project-1', unsaved), {})
  assert.equal(browser.window.listeners.has('beforeunload'), false)
  assert.equal(globalThis.localStorage.length, 0)
  view.unmount()
})

test('a link guest’s end screen can still read the typing while the editor holds it', t => {
  installBrowser(t)
  const mine = () => unsavedTextSnapshot().filter(entry => entry.path === 'rescue/plan.md')
  const view = renderHook(unsaved => useKeptFileDrafts('member:project-9', unsaved), { 'rescue/plan.md': typing('my plan') })
  assert.deepEqual(mine(), [{ path: 'rescue/plan.md', label: 'File', text: 'my plan' }])
  view.rerender({})
  assert.deepEqual(mine(), [])
  view.rerender({ 'rescue/plan.md': typing('again') })
  view.unmount()
  assert.deepEqual(mine(), [])
})

test('another file source keeps the first one’s typing under its own name', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  installBrowser(t)
  const view = renderHook((scope, unsaved) => useKeptFileDrafts(scope, unsaved), 'project-1', { 'a.md': typing('v1\nfirst') })
  view.rerender('project-1', { 'a.md': typing('v1\nfirst, more') })
  view.rerender('project-2', {})
  assert.equal(kept('a.md').content, 'v1\nfirst, more')
  assert.equal(keptFileDraft('project-2', 'a.md', globalThis.localStorage), null)
  view.unmount()
})
