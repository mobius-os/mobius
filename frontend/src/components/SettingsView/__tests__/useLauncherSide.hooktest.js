// Settings › Accounts › Möbius: the launcher side is read once the account has loaded.
import { afterEach, beforeEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'
import useLauncherSide from '../useLauncherSide.js'

const saved = {}
let asked

beforeEach(() => {
  saved.fetch = Object.getOwnPropertyDescriptor(globalThis, 'fetch')
  asked = 0
  globalThis.fetch = async () => {
    asked += 1
    return new Response(JSON.stringify({ available: true, side: 'staging' }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    })
  }
})
afterEach(() => {
  if (saved.fetch) Object.defineProperty(globalThis, 'fetch', saved.fetch)
  else delete globalThis.fetch
})

const settle = async () => { for (let i = 0; i < 5; i += 1) await new Promise(resolve => setImmediate(resolve)) }

test('nothing is read before the account has loaded', async () => {
  const hook = renderHook(enabled => useLauncherSide(enabled), false)
  await settle()
  assert.equal(asked, 0)
  assert.equal(hook.result.current, null)
  hook.unmount()
})

test('the read starts when the account loads, once, and keeps its answer', async () => {
  const hook = renderHook(enabled => useLauncherSide(enabled), false)
  hook.rerender(true)
  await settle()
  assert.equal(asked, 1)
  hook.rerender(true)
  await settle()
  assert.equal(asked, 1)
  assert.deepEqual(hook.result.current, { available: true, side: 'staging' })
  hook.unmount()
})
