/* A Settings row opens with what it last said (hooks/useSavedRow.js). */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { QueryClient, QueryClientContext } from '@tanstack/react-query'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import useSavedRow from '../useSavedRow.js'

const saved = (client, name) => client.getQueryData(['settings', 'row', name])

test('a row returns its live facts, saves them once they change, and reopens with them', t => {
  const client = new QueryClient()
  QueryClientContext._defaultValue = client // renderHook has no provider
  let writes = 0
  t.after(client.getQueryCache().subscribe(event => { if (event.action?.type === 'success') writes += 1 }))
  const first = renderHook(live => useSavedRow('keys', live), null)
  assert.equal(first.result.current, null)
  first.rerender({ count: 2 })
  assert.deepEqual(first.result.current, { count: 2 })
  first.rerender({ count: 2 })
  assert.equal(writes, 1)
  first.unmount()

  const next = renderHook(live => useSavedRow('keys', live), null)
  t.after(() => next.unmount())
  assert.deepEqual(next.result.current, { count: 2 })
  next.rerender({ count: 3 })
  assert.deepEqual(saved(client, 'keys'), { count: 3 })
})
