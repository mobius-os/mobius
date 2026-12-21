// The project finder (Ctrl+P, ProjectSearch.jsx): lines found inside files
// belong to the query that found them. After the query changes, an earlier
// query's text hits are neither shown nor opened by Enter while the search for
// the new query is still running.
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
const { textHitsFor, quickOpenRows } = await vite.ssrLoadModule('/src/components/Projects/ProjectSearch.jsx')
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

function openFinder({ holdReads = false } = {}) {
  const reads = []
  const source = {
    filesKey: path => ['projects', 'files', 'p', path],
    files: async () => { throw new Error('the index is seeded') },
    readFile: path => new Promise(resolve => {
      const answer = () => resolve({ ok: true, headers: { get: () => 'text/plain' }, text: async () => TEXT[path] || '' })
      if (holdReads) reads.push(answer)
      else answer()
    }),
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData([...source.filesKey(''), 'recursive'], { files: FILES, truncated: false })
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
  return {
    source,
    opened,
    reads,
    get closed() { return closed },
    // Files are read one after another: answer each as it is asked for.
    answerReads: async () => {
      for (let turn = 0; turn < 10; turn += 1) {
        for (const answer of reads.splice(0)) answer()
        await flush()
      }
    },
    type: value => input().props.onChange({ target: { value } }),
    enter: () => input().props.onKeyDown({ key: 'Enter', preventDefault() {} }),
    rows: () => elements().filter(element => element.props.role === 'option').map(element => element.props.title + (element.props.className.includes('hit') ? ' (text)' : '')),
    searching: () => elements().some(element => element.props.role === 'status'),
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

test('while the new search is reading files, nothing from the previous query can be opened', async () => {
  const finder = openFinder({ holdReads: true })
  finder.type('gamma')
  await runTimers()
  await finder.answerReads()
  assert.deepEqual(finder.rows(), ['notes.md (text)'])

  // "zeta" matches no name; its search has started but not finished reading.
  finder.type('zeta')
  await runTimers()
  assert.equal(finder.reads.length > 0, true)
  assert.deepEqual(finder.rows(), [])
  assert.equal(finder.searching(), true)
  finder.enter()
  assert.deepEqual(finder.opened, [])
  assert.equal(finder.closed, 0)

  await finder.answerReads()
  assert.deepEqual(finder.rows(), [])
  assert.equal(finder.searching(), false)
})

test('text hits are shown only for the query and source they were computed for', () => {
  const source = {}
  const results = [{ path: 'notes.md', entry: FILES[0], nameMatch: false, lines: [{ text: 'the gamma ray', line: 2 }] }]
  const done = { status: 'done', results, query: 'gamma', source }
  assert.equal(textHitsFor(done, 'gamma', source), results)
  assert.equal(textHitsFor(done, 'gamm', source), null)
  assert.equal(textHitsFor(done, 'gamma', {}), null)
  assert.equal(textHitsFor({ ...done, status: 'searching' }, 'gamma', source), null)
  assert.deepEqual(textHitsFor(done, '', source), [])

  assert.deepEqual(quickOpenRows(FILES, 'gamma', null), [])
  assert.deepEqual(quickOpenRows(FILES, 'gamma', textHitsFor(done, 'gamma', source)).map(row => [row.path, row.line]), [['notes.md', 3]])
})
