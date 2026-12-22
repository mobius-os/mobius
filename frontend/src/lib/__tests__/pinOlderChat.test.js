import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { h, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import usePinnedItemMutations from '../../components/Drawer/usePinnedItemMutations.js'
import { chatQueries } from '../../hooks/queries.js'

const originalFetch = globalThis.fetch
afterEach(unmountAll)
after(() => { globalThis.fetch = originalFetch })

test('a chat older than the loaded list, pinned from its project, shows as pinned', async () => {
  const requests = []
  globalThis.fetch = async (url, { method = 'GET' } = {}) => {
    requests.push(`${method} ${String(url).split('/api')[1]}`)
    const old = { id: 'old', title: 'Old plan', has_messages: true, pinned_at: null }
    return Response.json(method === 'PATCH' ? { ...old, pinned_at: '2026-07-25T10:00:00' } : [old])
  }
  const client = new QueryClient()
  client.setQueryData(chatQueries.keys.all, [{ id: 'new', title: 'New', pinned_at: null }])
  let pins
  function Probe() {
    const { data: chats } = chatQueries.list.useQuery()
    pins = usePinnedItemMutations({ chats, apps: [], projects: [] })
    return null
  }
  client.setDefaultOptions({ queries: { staleTime: Infinity } })
  mount(h(Probe), { wrap: node => h(QueryClientProvider, { client }, node) })
  await act(() => pins.pin('chat', 'old', true))
  assert.deepEqual(requests, ['GET /chats?ids=old', 'PATCH /chats/old'])
  assert.deepEqual(pins.projectedItems.chats.filter(chat => chat.pinned_at).map(chat => chat.id), ['old'])
  // A loaded chat needs no extra read.
  await act(() => pins.pin('chat', 'new', false))
  assert.deepEqual(requests.slice(2), ['PATCH /chats/new'])
})
