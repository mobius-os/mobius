// The project finder (Ctrl+P, ProjectSearch.jsx). Results belong to the query
// that found them: after the query changes, an earlier query's results are
// neither shown nor opened by Enter while the search for the new query is
// still running. The server searches every file and answers in pages, each
// shown as it arrives; "Show more results" reaches every match, a page the
// server cut short to answer promptly continues by itself, and one that fails
// can be asked for again. A project on an older Möbius, which has no such
// search, has its text files read from here.
import test, { after, afterEach, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { HOOK_SHIM, QUERY_SHIM, elementsOf, flush, shimHooksFor, withRefs } from './componentHooksHarness.mjs'

const hooks = shimHooksFor({
  '/components/Projects/ProjectSearch.jsx?hooks': {
    // The finder portals into its window host, which resolves to the page body
    // (PaneHost.jsx); here that is the fake body the test installs below.
    '../ui/PaneHost.jsx': 'export const useOverlayHost = () => ({ host: globalThis.document && globalThis.document.body })',
  },
})
const vite = await createSsrRenderServer({ plugins: [hooks] })
const { ProjectQuickOpen } = await vite.ssrLoadModule('/src/components/Projects/ProjectSearch.jsx?hooks')
const { searchFor, quickOpenRows } = await vite.ssrLoadModule('/src/components/Projects/ProjectSearch.jsx')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
const { setShimQueryClient } = await vite.ssrLoadModule(QUERY_SHIM)
after(() => vite.close())

const FILES = [
  { name: 'notes.md', path: 'notes.md', type: 'file', size: 40 },
  { name: 'alpha.md', path: 'docs/alpha.md', type: 'file', size: 10 },
]
const TEXT = {
  'notes.md': 'intro\nnothing here\nthe gamma ray\n',
  'docs/alpha.md': 'plain\n',
}

// Timers run only when a test says so, so "the new search has not settled
// yet" is a state the test holds rather than a race it hopes to win.
let timers
let saved
beforeEach(() => {
  timers = []
  saved = { window: globalThis.window, document: globalThis.document }
  globalThis.window = {
    setTimeout: fn => { timers.push(fn); return timers.length },
    clearTimeout: id => { timers[id - 1] = null },
  }
  // The finder renders into a portal on the page's body (an element node).
  globalThis.document = { body: { nodeType: 1 } }
})
afterEach(() => {
  globalThis.window = saved.window
  globalThis.document = saved.document
})

async function runTimers() {
  const due = timers.splice(0).filter(Boolean)
  for (const fn of due) fn()
  for (let turn = 0; turn < 10; turn += 1) await flush()
}

// A stand-in for the server's search (backend project_search.py): names that
// contain the query, then matching lines, `pageSize` rows per answer. The
// first `slowPages` answers come back empty with a cursor, as a page the
// server cut short does.
function fakeServer(text, { pageSize = 100, slowPages = 0 } = {}) {
  let slow = slowPages
  return (query, cursor) => {
    const lower = query.toLowerCase()
    if (slow > 0) { slow -= 1; return { names: [], lines: [], next: cursor || 'slow' } }
    const rows = [
      ...Object.keys(text).filter(path => path.toLowerCase().includes(lower)).map(path => ({ kind: 'names', path, name: path.split('/').pop() })),
      ...Object.entries(text).flatMap(([path, body]) => body.split('\n').flatMap((value, line) => (
        value.toLowerCase().includes(lower) ? [{ kind: 'lines', path, name: path.split('/').pop(), line: line + 1, text: value }] : []
      ))),
    ]
    const offset = cursor && cursor !== 'slow' ? Number(cursor) : 0
    const page = rows.slice(offset, offset + pageSize)
    const pick = kind => page.filter(row => row.kind === kind).map(({ kind: _, ...row }) => row)
    return { names: pick('names'), lines: pick('lines'), next: offset + pageSize < rows.length ? String(offset + pageSize) : null }
  }
}

function openFinder({ holdSearch = false, files = FILES, text = TEXT, server = fakeServer(text), fail = null, searchable = true, truncated = false } = {}) {
  const asked = []
  const cursors = []
  const read = []
  const source = {
    filesKey: path => ['projects', 'files', 'p', path],
    files: async () => { throw new Error('the index is seeded') },
    readFile: async path => {
      read.push(path)
      return new Response(JSON.stringify({ content: text[path] }), { headers: { 'content-type': 'application/json' } })
    },
    search: (query, cursor) => new Promise(resolve => {
      cursors.push(cursor)
      const failure = typeof fail === 'function' ? fail(cursor) : fail
      const answer = () => resolve(failure
        ? { ok: false, status: 502, json: async () => ({ detail: failure }) }
        : { ok: true, status: 200, json: async () => server(query, cursor) })
      if (holdSearch) asked.push(answer)
      else answer()
    }),
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData([...source.filesKey(''), 'recursive'], { files, truncated, searchable })
  setShimQueryClient(client)
  const opened = []
  let closed = 0
  // The portal's own content is what the finder shows.
  const view = renderHook(() => withRefs(
    ProjectQuickOpen({ source, onOpen: (...args) => opened.push(args), onClose: () => { closed += 1 } }).children,
    () => ({ focus() {} }),
  ))
  const elements = () => elementsOf(view.result.current)
  const input = () => elements().find(element => element.type === 'input')
  const more = () => elements().find(element => element.props.className === 'project-quick-open__more')
  return {
    source,
    opened,
    asked,
    cursors,
    read,
    hints: () => elements().filter(element => element.props.className === 'project-quick-open__hint').map(element => element.props.children),
    get closed() { return closed },
    answerSearch: async () => {
      for (let turn = 0; turn < 10; turn += 1) {
        for (const answer of asked.splice(0)) answer()
        await flush()
      }
    },
    type: value => input().props.onChange({ target: { value } }),
    enter: () => input().props.onKeyDown({ key: 'Enter', preventDefault() {} }),
    rows: () => elements().filter(element => element.props.role === 'option').map(element => element.props.title + (element.props.className.includes('hit') ? ' (text)' : '')),
    searching: () => elements().some(element => element.props.role === 'status' && element.props.children === 'Searching inside files…'),
    more,
    showMore: async () => {
      more().props.onClick()
      for (let turn = 0; turn < 10; turn += 1) await flush()
    },
    alert: () => elements().find(element => element.props.role === 'alert')?.props.children,
  }
}

test('a text-only match opens at its line once the search for that query has finished', async () => {
  const finder = openFinder()
  finder.type('gamma')
  assert.deepEqual(finder.rows(), [])
  assert.equal(finder.searching(), true)
  await runTimers()
  assert.deepEqual(finder.rows(), ['notes.md (text)'])
  finder.enter()
  assert.deepEqual(finder.opened, [['notes.md', true, 3]])
})

test('after the query changes, Enter opens the name match for the new query, never the previous text hit', async () => {
  const finder = openFinder()
  finder.type('gamma')
  await runTimers()
  assert.deepEqual(finder.rows(), ['notes.md (text)'])

  // The search for "alpha" is still waiting on its debounce.
  finder.type('alpha')
  assert.deepEqual(finder.rows(), ['docs/alpha.md'])
  assert.equal(finder.searching(), true)
  finder.enter()
  assert.deepEqual(finder.opened, [['docs/alpha.md', true, null]])
})

test('while the new search is on its way, nothing from the previous query can be opened', async () => {
  const finder = openFinder({ holdSearch: true })
  finder.type('gamma')
  await runTimers()
  await finder.answerSearch()
  assert.deepEqual(finder.rows(), ['notes.md (text)'])

  // "zeta" matches no name; its search has been asked but not answered.
  finder.type('zeta')
  await runTimers()
  assert.equal(finder.asked.length > 0, true)
  assert.deepEqual(finder.rows(), [])
  assert.equal(finder.searching(), true)
  finder.enter()
  assert.deepEqual(finder.opened, [])
  assert.equal(finder.closed, 0)

  await finder.answerSearch()
  assert.deepEqual(finder.rows(), [])
  assert.equal(finder.searching(), false)
})

test('every match is reachable: Show more adds the next rows until the search has seen every file', async () => {
  const text = { 'log.txt': Array.from({ length: 250 }, (_, line) => `hit ${line}`).join('\n') }
  const finder = openFinder({ files: [{ name: 'log.txt', path: 'log.txt', type: 'file' }], text })
  finder.type('hit')
  await runTimers()
  assert.equal(finder.rows().length, 100)
  assert.equal(finder.more().props.children, 'Show more results')

  await finder.showMore()
  assert.equal(finder.rows().length, 200)
  await finder.showMore()
  assert.equal(finder.rows().length, 250)
  assert.equal(finder.more(), undefined)
  // The last line of the file is there, at its own line number.
  assert.equal(finder.rows().at(-1), 'log.txt (text)')
})

test('a page the server cut short continues by itself instead of reading as "No matches"', async () => {
  const finder = openFinder({ server: fakeServer(TEXT, { slowPages: 3 }) })
  finder.type('gamma')
  await runTimers()
  assert.deepEqual(finder.rows(), ['notes.md (text)'])
  assert.equal(finder.more(), undefined)
})

test('a page is shown before the next one is asked for, and a failure keeps it', async () => {
  // The first page has a name and a line and is cut short; the second fails.
  let down = true
  const server = (query, cursor) => (cursor
    ? { names: [], lines: [{ path: 'z.txt', name: 'z.txt', line: 1, text: 'gamma again' }], next: null }
    : { names: [{ path: 'gamma.md', name: 'gamma.md' }], lines: [{ path: 'notes.md', name: 'notes.md', line: 3, text: 'the gamma ray' }], next: 'on' })
  const finder = openFinder({ server, fail: cursor => (cursor && down ? 'Couldn’t reach @ana’s Möbius. Try again soon.' : null) })
  finder.type('gamma')
  await runTimers()
  assert.deepEqual(finder.rows(), ['gamma.md', 'notes.md (text)'])
  assert.match(finder.alert(), /Couldn’t reach @ana’s Möbius/)
  assert.equal(finder.searching(), false)
  assert.equal(finder.more().props.children, 'Try again')
  // Asked again, it goes on from that page.
  down = false
  await finder.showMore()
  assert.deepEqual(finder.rows(), ['gamma.md', 'notes.md (text)', 'z.txt (text)'])
  assert.deepEqual(finder.cursors, [null, 'on', 'on'])
  assert.equal(finder.alert(), undefined)
  assert.equal(finder.more(), undefined)
})

test('rows already found are shown while a slow page is still on its way', async () => {
  const server = (query, cursor) => ({ names: [], lines: [{ path: cursor ? 'z.txt' : 'a.txt', name: 'a', line: 1, text: 'gamma' }], next: cursor ? null : 'on' })
  const finder = openFinder({ server, holdSearch: true })
  finder.type('gamma')
  await runTimers()
  finder.asked.shift()()
  for (let turn = 0; turn < 10; turn += 1) await flush()
  assert.deepEqual(finder.rows(), ['a.txt (text)'])
  assert.equal(finder.searching(), true)
  await finder.answerSearch()
  assert.deepEqual(finder.rows(), ['a.txt (text)', 'z.txt (text)'])
})

test('a file that changed between pages has its lines replaced, not doubled', async () => {
  const hit = (line, text) => ({ path: 'log.txt', name: 'log.txt', line, text })
  const server = (query, cursor) => (cursor
    ? { names: [], lines: [hit(2, 'gamma one'), hit(3, 'gamma two')], next: null, again: 'log.txt' }
    : { names: [], lines: [hit(1, 'gamma one')], next: 'on' })
  const finder = openFinder({ server })
  finder.type('gamma')
  await runTimers()
  assert.equal(finder.rows().length, 2)
  finder.enter()
  assert.deepEqual(finder.opened, [['log.txt', true, 2]])
})

test('a failed search says so, still offers the files whose names match, and can be tried again', async () => {
  let down = true
  const finder = openFinder({ fail: () => (down ? 'Your access to this project ended.' : null) })
  finder.type('alpha')
  await runTimers()
  assert.deepEqual(finder.rows(), ['docs/alpha.md'])
  assert.equal(finder.alert(), 'Couldn’t search inside files. Your access to this project ended.')
  assert.equal(finder.searching(), false)
  assert.deepEqual(finder.read, [], 'a refusal is never worked around by reading files')
  down = false
  await finder.showMore()
  assert.equal(finder.alert(), undefined)
})

test('a project on an older Möbius keeps its text search', async () => {
  const finder = openFinder({ searchable: false })
  finder.type('gamma')
  await runTimers()
  assert.deepEqual(finder.rows(), ['notes.md (text)'])
  assert.deepEqual(finder.cursors, [], 'the search it does not have is not asked for')
  finder.enter()
  assert.deepEqual(finder.opened, [['notes.md', true, 3]])
  // Past the bound it says that something may be missing.
  const files = Array.from({ length: 151 }, (_, index) => ({ name: `f${index}.md`, path: `f${index}.md`, type: 'file', size: 5 }))
  const large = openFinder({ searchable: false, files, text: Object.fromEntries(files.map(file => [file.path, 'gamma'])) })
  large.type('gamma')
  await runTimers()
  for (let turn = 0; turn < 200 && large.searching(); turn += 1) await flush()
  assert.equal(large.rows().length, 150)
  assert.match(String(large.hints().at(-1)), /some matches may be missing/)
  // So does a file list that was itself cut short.
  const cut = openFinder({ searchable: false, truncated: true })
  cut.type('gamma')
  await runTimers()
  assert.deepEqual(cut.rows(), ['notes.md (text)'])
  assert.match(String(cut.hints().at(-1)), /some matches may be missing/)
})

test('on an older Möbius a line is shown around its match, however far along', async () => {
  const text = { 'notes.md': `${'x'.repeat(500)}gamma${'y'.repeat(500)}`, 'docs/alpha.md': 'plain' }
  const { scanProjectText } = await vite.ssrLoadModule('/src/lib/projectTextScan.js')
  const finder = openFinder({ searchable: false, text })
  const { lines: [line] } = await scanProjectText(finder.source, { files: FILES }, 'gamma')
  assert.equal(line.text, `…${'x'.repeat(60)}gamma${'y'.repeat(135)}…`)
})

test('a phrase longer than the server takes says how long it may be', async () => {
  const finder = openFinder()
  finder.type('g'.repeat(1001))
  await runTimers()
  assert.equal(finder.alert(), 'Search for up to 1,000 characters at a time.')
  assert.deepEqual(finder.cursors, [])
  finder.type('g'.repeat(1000))
  await runTimers()
  assert.equal(finder.alert(), undefined)
  assert.equal(finder.cursors.length, 1)
})

test('results are shown only for the query and source they were found for', () => {
  const source = {}
  const done = { answered: true, query: 'gamma', source, names: [], lines: [{ path: 'notes.md', name: 'notes.md', line: 3, text: 'the gamma ray' }], next: null }
  assert.equal(searchFor(done, 'gamma', source), done)
  assert.equal(searchFor(done, 'gamm', source), null)
  assert.equal(searchFor(done, 'gamma', {}), null)
  assert.equal(searchFor({ ...done, answered: false }, 'gamma', source), null)
  assert.equal(searchFor(done, '', source), null)

  assert.deepEqual(quickOpenRows(FILES, 'gamma', null), [])
  assert.deepEqual(quickOpenRows(FILES, 'gamma', searchFor(done, 'gamma', source)).map(row => [row.path, row.line]), [['notes.md', 3]])
  // Until the search answers, names come from the file index.
  assert.deepEqual(quickOpenRows(FILES, 'alpha', null).map(row => row.path), ['docs/alpha.md'])
})
