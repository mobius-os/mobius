import assert from 'node:assert/strict'
import { test } from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { QueryClient, QueryObserver } from '@tanstack/react-query'
import { modelQueries } from '../queries.js'

function openColdPicker(t) {
  const client = new QueryClient()
  const first = Promise.withResolvers()
  const registry = rows => Response.json({ providers: { 'app-1': rows } })
  const fetch = t.mock.method(globalThis, 'fetch', async url => {
    assert.match(String(url), /\/api\/models$/)
    return registry([])
  })
  fetch.mock.mockImplementationOnce(() => first.promise)
  const observer = new QueryObserver(client, modelQueries.registry.options())
  const close = observer.subscribe(() => {})
  t.after(() => {
    close()
    client.clear()
  })
  assert.equal(fetch.mock.callCount(), 1)
  return {
    client, observer, close, fetch,
    async finishOldRead() {
      first.resolve(registry([{ id: 'removed' }]))
      await setImmediate()
    },
  }
}

test('a provider change supersedes the first picker read even when the old response arrives last', async t => {
  const { client, observer, fetch, finishOldRead } = openColdPicker(t)
  const refresh = modelQueries.providersChanged(client)
  assert.equal(fetch.mock.callCount(), 2)
  await refresh
  assert.deepEqual(observer.getCurrentResult().data.providers['app-1'], [])
  await finishOldRead()
  assert.deepEqual(observer.getCurrentResult().data.providers['app-1'], [])
})

test('closing the picker before a change cannot leave a stale first read cached on reopen', async t => {
  const { client, close, finishOldRead } = openColdPicker(t)
  close()
  await modelQueries.providersChanged(client)
  await finishOldRead()
  const current = await client.fetchQuery(modelQueries.registry.options())
  assert.deepEqual(current.providers['app-1'], [])
})
