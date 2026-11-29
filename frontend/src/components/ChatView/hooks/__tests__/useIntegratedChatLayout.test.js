import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from './react-hook-shim.mjs'
import useIntegratedChatLayout from '../useIntegratedChatLayout.js'

test('the preview layout follows its owning pane and releases observation when closed', () => {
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
    hook.unmount()
    assert.equal(observers[0].closed, true)
  } finally {
    hook?.unmount()
    globalThis.ResizeObserver = prior
  }
})
