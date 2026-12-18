/* Settings' Version rows: a saved channel stays on screen when the reads after it fail, and an owner's update check reads the local changes again. */
import assert from 'node:assert/strict'
import { afterEach, test } from 'node:test'
import { QueryClient, QueryObserver } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { platformVersionQueries } from '../queries.js'

const key = platformVersionQueries.current.key
const realVersion = api.platform.version
afterEach(() => { api.platform.version = realVersion })

const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const main = { channel: 'main', waiting: null, running: { behind: 1 }, local: null }

function seeded() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  queryClient.setQueryData(key, main)
  return queryClient
}

test('a saved channel whose details cannot be read stays saved and is marked stale', async () => {
  const queryClient = seeded()
  api.platform.version = async () => json(503, { detail: { code: 'platform_version_unavailable' } })

  assert.equal(await platformVersionQueries.channelSaved(queryClient, 'stable'), false)

  assert.deepEqual(queryClient.getQueryData(key), { ...main, channel: 'stable', details_stale: true })
  assert.equal(queryClient.getQueryState(key).status, 'error')
})

test('the details read after a saved channel replace the stale ones', async () => {
  const queryClient = seeded()
  const fresh = { ...main, channel: 'stable', running: { behind: 0 } }
  api.platform.version = async () => json(200, fresh)

  assert.equal(await platformVersionQueries.channelSaved(queryClient, 'stable'), true)

  assert.deepEqual(queryClient.getQueryData(key), fresh)
})

test('an update check reads the local changes again even when nothing else moved', async () => {
  const queryClient = seeded()
  let reads = 0
  api.platform.version = async () => { reads += 1; return json(200, main) }
  const observer = new QueryObserver(queryClient, {
    queryKey: key, queryFn: () => api.platform.version().then(response => response.json()), staleTime: Infinity,
  })
  const unsubscribe = observer.subscribe(() => {})
  try {
    await platformVersionQueries.checked(queryClient)
    assert.equal(reads, 1)
  } finally {
    unsubscribe()
  }
})

test('a read that started before the save cannot bring the old channel back', async () => {
  const queryClient = seeded()
  let answer = null
  api.platform.version = () => new Promise(resolve => { answer = resolve })
  const before = queryClient.fetchQuery({ queryKey: key, queryFn: () => api.platform.version().then(r => r.json()), staleTime: 0 }).catch(() => null)
  const stale = answer
  const fresh = { ...main, channel: 'stable', running: { behind: 0 } }
  api.platform.version = async () => json(200, fresh)

  const saving = platformVersionQueries.channelSaved(queryClient, 'stable')
  stale(json(200, main))
  assert.equal(await saving, true)
  await before

  assert.deepEqual(queryClient.getQueryData(key), fresh)
})
