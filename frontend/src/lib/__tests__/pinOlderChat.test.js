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

// Every pin is saved on the server at once; list reads wait until answered.
function pinsWithHeldReads(loaded) {
  const saved = new Map()
  const reads = []
  const rows = () => ['old', ...loaded].filter(id => id !== 'old' || saved.has('old'))
    .map(id => row(id, { pinned_at: saved.get(id) ?? null }))
  globalThis.fetch = (url, { method = 'GET', signal } = {}) => {
    const id = String(url).split('/').at(-1)
    if (method === 'PATCH') {
      saved.set(id, `2026-07-25T10:00:0${saved.size}`)
      return Promise.resolve(Response.json(row(id, { pinned_at: saved.get(id) })))
    }
    return new Promise((resolve, reject) => {
      signal?.addEventListener('abort', () => reject(signal.reason))
      reads.push({ signal, answer: () => resolve(Response.json(rows())) })
    })
  }
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(chatQueries.keys.all, loaded.map(id => row(id)))
  const surface = { client, reads }
  function Probe() {
    const { data: chats } = chatQueries.list.useQuery()
    surface.pins = usePinnedItemMutations({ chats, apps: [], projects: [] })
    return null
  }
  mount(h(Probe), { wrap: node => h(QueryClientProvider, { client }, node) })
  surface.finishReads = async () => {
    for (const read of reads) if (!read.signal?.aborted) read.answer()
    await settle(); await settle()
  }
  surface.pinnedIds = () => surface.pins.projectedItems.chats
    .filter(chat => chat.pinned_at).map(chat => chat.id).sort()
  return surface
}

test('a second pin keeps an older chat whose list read it interrupts', async () => {
  const surface = pinsWithHeldReads(['new'])
  await act(() => surface.pins.pin('chat', 'old', true))
  await settle()
  assert.equal(surface.reads.length, 1, 'the older chat is being read')
  await act(() => surface.pins.pin('chat', 'new', true))
  await settle()
  await surface.finishReads()
  assert.deepEqual(surface.pinnedIds(), ['new', 'old'])
})

test('two pins made together both show', async () => {
  const surface = pinsWithHeldReads(['new'])
  await act(() => Promise.all([
    surface.pins.pin('chat', 'old', true),
    surface.pins.pin('chat', 'new', true),
  ]))
  await settle()
  await surface.finishReads()
  assert.deepEqual(surface.pinnedIds(), ['new', 'old'])
})

test('a reorder starts an interrupted list read over, and starts none otherwise', async () => {
  const surface = pinsWithHeldReads(['new'])
  await act(async () => (await surface.pins.stopListReads(['chat', 'app', 'project']))())
  await settle()
  assert.equal(surface.reads.length, 0, 'nothing was being read')
  await act(() => surface.pins.pin('chat', 'old', true))
  await settle()
  await act(async () => (await surface.pins.stopListReads(['chat', 'app', 'project']))())
  await settle()
  assert.equal(surface.reads.length, 2)
  await surface.finishReads()
  assert.deepEqual(surface.pinnedIds(), ['old'])
})
