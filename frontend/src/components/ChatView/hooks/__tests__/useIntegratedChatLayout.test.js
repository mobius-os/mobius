import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from './react-hook-shim.mjs'
import useIntegratedChatLayout from '../useIntegratedChatLayout.js'

test('the preview layout follows its owning pane, a replaced pane included, and releases observation when closed', () => {
  const prior = globalThis.ResizeObserver
  const observers = []
  globalThis.ResizeObserver = class {
    constructor(resize) { this.resize = resize; observers.push(this) }
    observe(host) { this.host = host }
    disconnect() { this.closed = true }
  }
  const host = { clientWidth: 1200 }
  let hook
  try {
    hook = renderHook(useIntegratedChatLayout, host)
    assert.equal(hook.result.current, 'dock')
    assert.equal(observers[0].host, host)
    host.clientWidth = 700
    observers[0].resize()
    assert.equal(hook.result.current, 'sheet')
    host.clientWidth = 1000
    observers[0].resize()
    assert.equal(hook.result.current, 'dock')
    const other = { clientWidth: 700 }
    hook.rerender(other)
    assert.equal(observers[0].closed, true, 'the replaced pane is no longer observed')
    assert.equal(observers[1].host, other)
    assert.equal(hook.result.current, 'sheet', 'the new pane\'s width applies at once')
    other.clientWidth = 1400
    observers[1].resize()
    assert.equal(hook.result.current, 'dock')
    hook.unmount()
    assert.equal(observers[1].closed, true)
  } finally {
    hook?.unmount()
    globalThis.ResizeObserver = prior
  }
})
