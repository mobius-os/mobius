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

const row = (id, extra) => ({ id, title: id, has_messages: true, pinned_at: null, activity_at: '2026-07-20T10:00:00', ...extra })
const settle = () => act(() => new Promise(resolve => setTimeout(resolve, 0)))

test('a chat older than the loaded list, pinned from its project, shows as pinned without holding up later pins', async () => {
  const requests = []
  let answerList
  globalThis.fetch = async (url, { method = 'GET' } = {}) => {
    const path = String(url).split('/api')[1]
    requests.push(`${method} ${path}`)
    const old = row('old', { pinned_at: '2026-07-25T10:00:00' })
    if (method === 'PATCH') return Response.json(path.endsWith('/old') ? old : row('new'))
    return new Promise(resolve => { answerList = () => resolve(Response.json([old, row('new')])) })
  }
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(chatQueries.keys.all, [row('new')])
  let pins
  function Probe() {
    const { data: chats } = chatQueries.list.useQuery()
    pins = usePinnedItemMutations({ chats, apps: [], projects: [] })
    return null
  }
  mount(h(Probe), { wrap: node => h(QueryClientProvider, { client }, node) })
  await act(() => pins.pin('chat', 'old', true))
  await settle()
  assert.equal(requests.shift(), 'PATCH /chats/old', 'the pin is saved before anything is read')
  assert.equal(requests.length, 1)
  assert.match(requests.shift(), /^GET \/chats/)
  // The list has not answered yet, and a later pin does not wait for it.
  let ran = false
  await act(() => pins.enqueue(async () => { ran = true }))
  assert.ok(ran)
  answerList()
  await settle(); await settle()
  assert.deepEqual(pins.projectedItems.chats.filter(chat => chat.pinned_at).map(chat => chat.id), ['old'])
  // A loaded chat needs no extra read.
  await act(() => pins.pin('chat', 'new', false))
  await settle()
  assert.deepEqual(requests, ['PATCH /chats/new'])
})
