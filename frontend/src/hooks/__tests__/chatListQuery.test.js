import test from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient } from '@tanstack/react-query'

const chat = (id, minute, extra = {}) => ({
  id,
  title: id,
  activity_at: `2026-01-01T12:${String(minute).padStart(2, '0')}:00.000001`,
  updated_at: '2026-01-01T00:00:00',
  pinned_at: null,
  archived_at: null,
  running: false,
  handoff: { kind: 'none', reason: null },
  ...extra,
})
const cursorAt = row => `${row.activity_at.replace('T', ' ')}|${row.id}`

// A stand-in for GET /api/chats: `pages` maps each request's query string to
// `{ rows, next }`; `ids=` reads answer from `byId`.
function serve({ pages, byId = {} }) {
  const requests = []
  globalThis.fetch = async (url) => {
    const query = String(url).split('?')[1] || ''
    requests.push(query)
    const params = new URLSearchParams(query)
    const ids = params.getAll('ids')
    const page = ids.length
      ? { rows: ids.flatMap(id => (byId[id] ? [byId[id]] : [])), next: null }
      : pages[query]
    if (!page) return new Response('missing', { status: 500 })
    return new Response(JSON.stringify(page.rows), {
      status: 200,
      headers: {
        'content-type': 'application/json',
        ...(page.next ? { 'X-Chat-List-Next-Cursor': page.next } : {}),
      },
    })
  }
  return requests
}

const ids = rows => (rows || []).map(row => row.id)

test('scrolling loads older pages; revalidation re-reads only the first page', async () => {
  const originalFetch = globalThis.fetch
  try {
    const { chatQueries } = await import('../queries.js')
    const client = new QueryClient()
    const [c4, c3, c2, c1] = [chat('c4', 4), chat('c3', 3), chat('c2', 2), chat('c1', 1)]
    const pages = {
      '': { rows: [c4, c3], next: cursorAt(c3) },
      [new URLSearchParams({ cursor: cursorAt(c3) }).toString()]: { rows: [c2], next: cursorAt(c2) },
      [new URLSearchParams({ cursor: cursorAt(c2) }).toString()]: { rows: [c1], next: null },
    }
    const requests = serve({ pages })
    const read = () => client.fetchQuery({
      queryKey: chatQueries.keys.all,
      queryFn: context => chatQueries.list.fetch(context),
      staleTime: 0,
    })

    await read()
    await chatQueries.list.loadMore(client, 'recents')
    await chatQueries.list.loadMore(client, 'recents')
    assert.deepEqual(ids(client.getQueryData(chatQueries.keys.all)), ['c4', 'c3', 'c2', 'c1'])
    assert.equal(client.getQueryData(['chat-list-paging']).recents.exhausted, true)

    // c2 became active elsewhere; c4 was deleted. The first page now says so.
    const c2Now = { ...c2, activity_at: '2026-01-01T12:59:00.000000' }
    pages[''] = { rows: [c2Now, c3], next: cursorAt(c3) }
    requests.length = 0
    await read()

    assert.deepEqual(requests, [''], 'revalidation reads the first page only')
    const rows = client.getQueryData(chatQueries.keys.all)
    assert.deepEqual(ids(rows).sort(), ['c1', 'c2', 'c3'])
    assert.deepEqual(rows.find(row => row.id === 'c2'), c2Now)
    const paging = client.getQueryData(['chat-list-paging']).recents
    assert.equal(paging.exhausted, true, 'the deeper paging position is kept')
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('a first read settles a formerly running chat outside its page by id', async () => {
  const originalFetch = globalThis.fetch
  try {
    const { chatQueries } = await import('../queries.js')
    const client = new QueryClient()
    const top = chat('top', 9)
    const old = chat('old', 1, { running: true })
    client.setQueryData(chatQueries.keys.all, [top, old])
    const requests = serve({
      pages: { '': { rows: [top], next: cursorAt(top) } },
      byId: { old: { ...old, running: false } },
    })

    const rows = await chatQueries.list.fetch({ client })

    assert.deepEqual(requests, ['', 'ids=old'])
    assert.equal(rows.find(row => row.id === 'old').running, false)
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('Archived loads on first view and then refreshes with each revalidation', async () => {
  const originalFetch = globalThis.fetch
  try {
    const { chatQueries } = await import('../queries.js')
    const client = new QueryClient()
    const filed = chat('filed', 1, { archived_at: '2026-02-01T00:00:00' })
    const requests = serve({
      pages: {
        '': { rows: [chat('recent', 5)], next: null },
        'archived=true': { rows: [filed], next: null },
      },
    })
    await chatQueries.list.fetch({ client }).then(rows => client.setQueryData(chatQueries.keys.all, rows))
    assert.deepEqual(requests, [''])

    await chatQueries.list.loadMore(client, 'archived')
    assert.deepEqual(ids(client.getQueryData(chatQueries.keys.all)), ['recent', 'filed'])

    requests.length = 0
    await chatQueries.list.fetch({ client })
    assert.deepEqual(requests.sort(), ['', 'archived=true'])
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('a chat a surface shows is read by id once, without replacing loaded rows', async () => {
  const originalFetch = globalThis.fetch
  try {
    const { fillAbsentChatRows } = await import('../chatListQuery.js')
    const { chatQueries } = await import('../queries.js')
    const client = new QueryClient()
    const loaded = chat('loaded', 5)
    client.setQueryData(chatQueries.keys.all, [loaded])
    const requests = serve({
      pages: {},
      byId: { open: chat('open', 1), loaded: { ...loaded, title: 'stale copy' } },
    })

    await fillAbsentChatRows(client, ['loaded', 'open', 'hidden-app-panel'])
    await fillAbsentChatRows(client, ['open', 'hidden-app-panel'])

    assert.deepEqual(requests, ['ids=open&ids=hidden-app-panel'], 'each id is asked for once')
    const rows = client.getQueryData(chatQueries.keys.all)
    assert.deepEqual(ids(rows), ['loaded', 'open'])
    assert.equal(rows[0], loaded, 'a loaded row is never replaced by a fill')
  } finally {
    globalThis.fetch = originalFetch
  }
})
