import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from './react-hook-shim.mjs'
import useChatPanels from '../useChatPanels.js'

test('each panel opens and closes without touching the others', () => {
  const { result } = renderHook(useChatPanels)
  assert.ok(!result.current.open.changes)

  result.current.show('changes')
  result.current.show('usage')
  assert.equal(result.current.open.changes, true)
  assert.equal(result.current.open.usage, true)
  assert.ok(!result.current.open.context)

  result.current.hide('changes')
  assert.equal(result.current.open.changes, false)
  assert.equal(result.current.open.usage, true)
})

test('show and hide keep their identity, so callbacks built on them stay stable', () => {
  const { result } = renderHook(useChatPanels)
  const { show, hide } = result.current

  show('context')
  hide('context')
  assert.equal(result.current.show, show)
  assert.equal(result.current.hide, hide)
})

test('a chat that goes off screen closes them all, and they stay closed on its return', () => {
  const { result, rerender } = renderHook(useChatPanels, false)
  result.current.show('summary')
  result.current.show('changes')
  rerender(true)
  assert.deepEqual(result.current.open, {})
  rerender(false)
  assert.deepEqual(result.current.open, {})
})

test('repeating a request leaves the open set as it was', () => {
  const { result } = renderHook(useChatPanels)
  result.current.hide('summary')
  const closed = result.current.open
  result.current.hide('summary')
  assert.equal(result.current.open, closed)

  result.current.show('summary')
  const open = result.current.open
  result.current.show('summary')
  assert.equal(result.current.open, open)
})
