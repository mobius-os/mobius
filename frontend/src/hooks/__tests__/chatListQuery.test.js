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

test('a failed page load holds further loads until its pause passes, then loads once', async t => {
  const originalFetch = globalThis.fetch
  t.mock.timers.enable({ apis: ['setTimeout'] })
  try {
    const { chatQueries } = await import('../queries.js')
    const client = new QueryClient()
    const [c2, c1] = [chat('c2', 2), chat('c1', 1)]
    const more = new URLSearchParams({ cursor: cursorAt(c2) }).toString()
    const pages = { '': { rows: [c2], next: cursorAt(c2) } }
    const requests = serve({ pages })
    await client.fetchQuery({
      queryKey: chatQueries.keys.all,
      queryFn: context => chatQueries.list.fetch(context),
    })
    const recents = () => client.getQueryData(['chat-list-paging']).recents

    requests.length = 0
    await chatQueries.list.loadMore(client, 'recents')
    assert.equal(recents().error, true)
    await chatQueries.list.loadMore(client, 'recents')
    assert.deepEqual(requests, [more], 'a failed segment is not asked again at once')

    pages[more] = { rows: [c1], next: null }
    t.mock.timers.tick(10_000)
    assert.equal(recents().error, false)
    await Promise.all([
      chatQueries.list.loadMore(client, 'recents'),
      chatQueries.list.loadMore(client, 'recents'),
    ])
    assert.deepEqual(requests, [more, more], 'overlapping asks load the page once')
    assert.deepEqual(ids(client.getQueryData(chatQueries.keys.all)), ['c2', 'c1'])
    assert.equal(recents().exhausted, true)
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
    // Settled as idle and past the page, a session's first read drops it.
    assert.deepEqual(ids(rows), ['top'])
  } finally {
    globalThis.fetch = originalFetch
  }
})

test("a session's first read drops persisted rows past its page unless they need attention", async () => {
  const originalFetch = globalThis.fetch
  try {
    const { chatQueries } = await import('../queries.js')
    const client = new QueryClient()
    const [top, edge] = [chat('top', 9), chat('edge', 8)]
    const stale = chat('stale', 2)
    const waiting = chat('waiting', 1, { waiting: true })
    const pinned = chat('pinned', 0, { pinned_at: '2026-01-01T00:00:00' })
    // Rows an earlier session loaded from older pages, now persisted.
    client.setQueryData(chatQueries.keys.all, [top, edge, stale, waiting, pinned])
    serve({ pages: { '': { rows: [top, edge, waiting, pinned], next: cursorAt(edge) } } })

    const rows = await chatQueries.list.fetch({ client })

    assert.deepEqual(ids(rows).sort(), ['edge', 'pinned', 'top', 'waiting'])

    // Once paging has started, a revalidation keeps the older loaded pages.
    client.setQueryData(chatQueries.keys.all, [...rows, stale])
    const again = await chatQueries.list.fetch({ client })
    assert.ok(ids(again).includes('stale'))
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

test('open chat tabs and on-screen chats keep their rows, a project chat included', async () => {
  const originalFetch = globalThis.fetch
  try {
    const { fillAbsentChatRows } = await import('../chatListQuery.js')
    const { withProjectChatsOnScreen } = await import('../../components/Shell/workspaceView.js')
    const client = new QueryClient()
    client.setQueryData(['chats'], [chat('pane-chat', 5)])
    const requests = serve({
      pages: {},
      byId: { 'tab-chat': chat('tab-chat', 1), 'old-project-chat': chat('old-project-chat', 0) },
    })

    // The project's front chat is older than the first drawer page and needs no attention.
    await fillAbsentChatRows(client, [
      { kind: 'chat', id: 'tab-chat' }, { kind: 'app', id: 7 }, { kind: 'chat', id: 'pane-chat' },
    ])
    await fillAbsentChatRows(client, withProjectChatsOnScreen(new Set(['pane-chat']), ['old-project-chat']))

    assert.deepEqual(requests, ['ids=tab-chat', 'ids=old-project-chat'])
    assert.deepEqual(ids(client.getQueryData(['chats'])), ['pane-chat', 'tab-chat', 'old-project-chat'])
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
