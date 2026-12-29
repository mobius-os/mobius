/* Typing whose save got no answer, in the real ProjectFinder hooks: it saves
   by itself once Möbius answers again, never lands twice over a newer edit,
   and stops trying once only a choice can go on. */
import test, { after, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { QUERY_SHIM, HOOK_SHIM, elementsOf, flush, shimHooksFor } from './componentHooksHarness.mjs'

const hooks = shimHooksFor({
  '/components/Projects/ProjectFinder.jsx?hooks': {
    './ProjectSearch.jsx': 'export function useProjectFileIndex() { return { data: null, isError: false } }',
    './DiffLayout.jsx': 'export function useDiffLayout() { return ["split", []] }',
    '../../hooks/useHistoryDismiss.jsx': 'export function useHistoryDismiss() { return { open() {}, close() {} } }',
  },
  '/components/Projects/ProjectPdfPreview.jsx': {},
})
const vite = await createSsrRenderServer({ plugins: [hooks] })
const { default: ProjectFinder } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx?hooks')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
const { setShimQueryClient } = await vite.ssrLoadModule(QUERY_SHIM)
after(() => vite.close())

// The page, with its waits shortened; the retry's interval runs on demand.
const intervals = new Set()
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout: (fn, ms) => setTimeout(fn, Math.min(ms, 20)),
  clearTimeout,
  setInterval: (fn, ms) => { const entry = { fn, ms }; intervals.add(entry); return entry },
  clearInterval: entry => intervals.delete(entry),
})
globalThis.document ??= { addEventListener() {}, removeEventListener() {}, hidden: false, visibilityState: 'visible' }
const waiting = () => [...intervals].filter(entry => entry.ms === 15_000)
const retryNow = () => waiting().forEach(entry => entry.fn())

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
const revisionOf = async text => Array.from(
  new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))),
  byte => byte.toString(16).padStart(2, '0'),
).join('')

// The project on its server. `away`: how a save fails without an answer,
// after it landed ('lost') or before it arrived ('unreachable', 'host').
// While away, nothing else is answered either. `answers`: keeps the answers to the next saves that land on their way. `log`: the changes made there; `pruned`: how many of them it has dropped.
let server
// An app's source keeps no log of changes and no versions handed to it.
const appSource = () => ({ ...fileSource(), changes: undefined, keepVersion: undefined, liveSync: false })
function fileSource() {
  const own = server
  return {
    id: 'project-1',
    liveSync: true,
    keepVersion: async () => new Response(null, { status: 204 }),
    changes: async cursor => {
      if (own.away) throw new TypeError('Failed to fetch')
      return json({
        cursor: own.log.length,
        changes: cursor === null ? [] : own.log.slice(Math.max(cursor, own.pruned)),
        truncated: cursor !== null && cursor < own.pruned,
      })
    },
    filesKey: path => ['projects', 'files', 'project-1', path],
    gitStatusKey: () => ['projects', 'git', 'project-1', 'status'],
    gitDiffKey: path => ['projects', 'git', 'project-1', 'diff', path],
    files: async () => json({ entries: [] }),
    gitStatus: async () => json({ available: false }),
    gitDiff: async () => json({ available: false }),
    readFile: async path => (await own.reading, own.binary ? new Response(new Uint8Array([0xff, 0xfe]), { headers: { 'content-type': 'application/octet-stream' } }) : path in own.files
      ? json({ content: own.files[path], revision: await revisionOf(own.files[path]) })
      : json({ detail: 'Not found' }, 404)),
    writeFile: async (path, content, expected, { saveId } = {}) => {
      own.tries += 1
      if (own.away === 'unreachable') throw new TypeError('Failed to fetch')
      if (own.away === 'host') return json({ detail: 'Couldn’t reach @ana’s Möbius. Try again soon.' }, 502)
      const now = own.files[path]
      if (saveId && own.landed.has(saveId)) return json({ ok: true, revision: await revisionOf(now), content: now })
      if (now === undefined ? expected !== null : await revisionOf(now) !== expected) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      own.files[path] = content
      own.landed.add(saveId)
      own.log.push({ path, txn_id: saveId })
      if (own.away === 'lost') throw new TypeError('Failed to fetch')
      await own.answers.shift()
      return json({ ok: true, revision: await revisionOf(content) })
    },
    invalidate: async () => {},
  }
}

beforeEach(() => {
  intervals.clear()
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {}, key: () => null, length: 0 }
  server = { files: { 'notes.txt': 'one\n' }, landed: new Set(), log: [], pruned: 0, binary: false, tries: 0, away: null, answers: [] }
  setShimQueryClient(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
})

const settle = async () => { for (let turn = 0; turn < 8; turn += 1) await flush() }
async function until(reached, ms = 3000) {
  for (let waited = 0; waited < ms && !reached(); waited += 10) await new Promise(resolve => setTimeout(resolve, 10))
  return reached()
}
const textOf = node => [node?.props?.children].flat(9).map(child => (typeof child === 'string' ? child : child?.props ? textOf(child) : '')).join('')

function openNotes(source = fileSource()) {
  const props = { projectId: 'project-1', projectName: 'Notes', fileSource: source, file: 'notes.txt', openFiles: ['notes.txt'], onOpenFile() {} }
  const view = renderHook(next => ProjectFinder(next), props)
  const all = () => elementsOf(view.result.current)
  const finder = {
    view,
    props,
    show: file => view.rerender({ ...props, file, openFiles: ['notes.txt', 'other.txt'] }),
    type: text => all().find(element => typeof element.props.onChange === 'function' && element.props.label === 'Edit notes.txt').props.onChange(text),
    text: () => all().find(element => element.props.label === 'Edit notes.txt')?.props.value,
    edit: async () => {
      assert.ok(await until(() => finder.button('Edit')), 'the file is open')
      finder.button('Edit').props.onClick()
      assert.ok(await until(() => finder.text() !== undefined), 'the editor is open')
    },
    status: () => textOf(all().find(element => element.props.className === 'project-source-editor__state')),
    warning: () => textOf(all().find(element => element.props.className === 'projects-error' && element.props.role === 'alert')),
    button: label => all().find(element => (element.type === 'button' || ['ToolbarButton', 'Button'].includes(element.type?.name)) && textOf(element).trim() === label),
  }
  return finder
}

async function typeWhileAway(away, typed, { source, promise = /saves by itself when the connection is back/ } = {}) {
  const finder = openNotes(source)
  try {
    await finder.edit()
    server.away = away
    finder.type(typed)
    assert.ok(await until(() => waiting().length === 1), 'it waits to try again')
    assert.equal(finder.status(), 'Not saved')
    assert.match(finder.warning(), promise)
    return finder
  } catch (cause) {
    finder.view.unmount()
    throw cause
  }
}

test('a save that never arrived lands by itself once the connection is back', async () => {
  const finder = await typeWhileAway('unreachable', 'mine\n')
  try {
    server.away = null
    window.dispatchEvent(new Event('online'))
    assert.ok(await until(() => finder.status() === 'Saved'))
    assert.equal(server.files['notes.txt'], 'mine\n')
    assert.equal(waiting().length, 0)
  } finally { finder.view.unmount() }
})

test('a shared project whose host was away saves by itself, and the notice names the host', async () => {
  const finder = await typeWhileAway('host', 'mine\n')
  try {
    assert.match(finder.warning(), /Couldn’t reach @ana’s Möbius/)
    server.away = null
    retryNow()
    assert.ok(await until(() => finder.status() === 'Saved'))
    assert.equal(server.files['notes.txt'], 'mine\n')
  } finally { finder.view.unmount() }
})

for (const how of ['the retry', 'a refresh']) {
  test(`${how} after a lost answer keeps a newer edit of the same line`, async () => {
    const finder = await typeWhileAway('lost', 'mine\n')
    try {
      server.files['notes.txt'] = 'theirs\n'
      server.log.push({ path: 'notes.txt', txn_id: 'theirs' })
      server.away = null
      if (how === 'the retry') retryNow()
      assert.ok(await until(() => finder.status() === 'Saved'))
      assert.equal(finder.text(), 'theirs\n')
      assert.equal(server.files['notes.txt'], 'theirs\n')
      assert.equal(waiting().length, 0)
    } finally { finder.view.unmount() }
  })
}

// The save may have landed, so the text put back is not in the file yet.
for (const leaving of [false, true]) {
  test(`text put back as it was after a lost answer is saved ${leaving ? 'as the project is left' : 'once the connection is back'}`, async () => {
    const finder = await typeWhileAway('lost', 'mine\n')
    try {
      finder.type('one\n')
      await settle()
      const closing = new Event('beforeunload', { cancelable: true })
      window.dispatchEvent(closing)
      assert.equal(closing.defaultPrevented, true, 'closing the page asks first')
      assert.equal(server.files['notes.txt'], 'mine\n')
      server.away = null
      if (leaving) finder.view.unmount()
      else assert.ok(await until(() => finder.status() === 'Saved'))
      assert.ok(await until(() => server.files['notes.txt'] === 'one\n'))
    } finally { finder.view.unmount() }
  })
}

test('a refresh that finds the text already saved clears the warning', async () => {
  const finder = await typeWhileAway('lost', 'mine\n')
  try {
    server.away = null
    assert.ok(await until(() => finder.status() === 'Saved'))
    assert.equal(finder.warning(), '')
    assert.equal(waiting().length, 0)
  } finally { finder.view.unmount() }
})

test('a file removed meanwhile asks what to do and is not tried again', async () => {
  const finder = await typeWhileAway('unreachable', 'mine\n')
  try {
    delete server.files['notes.txt']
    server.away = null
    retryNow()
    assert.ok(await until(() => finder.button('Keep as a new file')))
    assert.equal(waiting().length, 0)
    assert.doesNotMatch(finder.warning(), /saves by itself/)
    const tries = server.tries
    window.dispatchEvent(new Event('online'))
    await new Promise(resolve => setTimeout(resolve, 80))
    assert.equal(server.tries, tries)
    assert.equal(finder.text(), 'mine\n')
  } finally { finder.view.unmount() }
})

// The save may have landed, and the project's changes no longer say.
async function askWhichStays() {
  const finder = await typeWhileAway('lost', 'mine\n')
  server.files['notes.txt'] = 'theirs\n'
  server.files['other.txt'] = 'other\n'
  server.log.push({ path: 'notes.txt', txn_id: 'theirs' })
  server.pruned = server.log.length
  server.away = null
  retryNow()
  if (!await until(() => finder.button('Load latest'))) {
    finder.view.unmount()
    assert.fail('it asks which text stays')
  }
  return finder
}
const quiet = () => new Promise(resolve => setTimeout(resolve, 80))

test('nothing saves a file that waits for a choice: not Done, not another tab, not coming back', async () => {
  const finder = await askWhichStays()
  try {
    const { tries } = server
    finder.button('Done').props.onClick()
    await quiet()
    finder.show('other.txt')
    await settle()
    await quiet()
    assert.equal(finder.button('Load latest'), undefined, 'the choice is about the other file')
    finder.show('notes.txt')
    assert.ok(await until(() => finder.button('Load latest')), 'the choice comes back with the file')
    await quiet()
    assert.equal(server.tries, tries)
    assert.equal(server.files['notes.txt'], 'theirs\n')
    assert.equal(finder.text(), 'mine\n')
    finder.button('Load latest').props.onClick()
    assert.ok(await until(() => !finder.button('Load latest')))
    await finder.edit()
    assert.equal(finder.text(), 'theirs\n')
    finder.type('theirs, and mine\n')
    assert.ok(await until(() => server.files['notes.txt'] === 'theirs, and mine\n'), 'typing saves again')
  } finally { finder.view.unmount() }
})

test('a name another file took over is a choice, and only a copy or the latest is offered', async () => {
  const finder = await typeWhileAway('unreachable', 'mine\n')
  try {
    server.files['old.txt'] = 'one\n'
    server.log.push({ kind: 'path_moved', prior_path: 'notes.txt', path: 'old.txt', txn_id: 'theirs' }, { path: 'notes.txt', txn_id: 'theirs' })
    server.away = null
    retryNow()
    assert.ok(await until(() => finder.button('Keep as a new file')))
    assert.ok(finder.button('Load latest'))
    assert.equal(finder.button('Save mine'), undefined)
    await quiet()
    assert.equal(finder.text(), 'mine\n')
    assert.deepEqual(server.files, { 'notes.txt': 'one\n', 'old.txt': 'one\n' })
  } finally { finder.view.unmount() }
})

test('an app’s source says it will ask, and Save mine saves over exactly the version shown', async () => {
  const finder = await typeWhileAway('unreachable', 'mine\n', { source: appSource(), promise: /checks whether it was saved and asks you/ })
  try {
    server.away = null
    retryNow()
    assert.ok(await until(() => finder.button('Save mine')))
    await quiet()
    assert.equal(server.files['notes.txt'], 'one\n', 'nothing is saved before the choice')
    // Someone saves between the card and the press: that is asked about too.
    server.files['notes.txt'] = 'theirs\n'
    finder.button('Save mine').props.onClick()
    assert.ok(await until(() => finder.button('Load latest')), 'the newer edit is not saved over')
    await quiet()
    assert.equal(server.files['notes.txt'], 'theirs\n')
    assert.equal(finder.text(), 'mine\n')
  } finally { finder.view.unmount() }
})

test('Save mine ends the choice, and typing saves by itself again', async () => {
  const finder = await typeWhileAway('unreachable', 'mine\n', { source: appSource(), promise: /asks you/ })
  try {
    server.away = null
    retryNow()
    assert.ok(await until(() => finder.button('Save mine')))
    finder.button('Save mine').props.onClick()
    assert.ok(await until(() => server.files['notes.txt'] === 'mine\n' && finder.status() === 'Saved'))
    assert.equal(finder.button('Load latest'), undefined)
    finder.type('mine, longer\n')
    assert.ok(await until(() => server.files['notes.txt'] === 'mine, longer\n'))
  } finally { finder.view.unmount() }
})

test('a newer edit while the choice waits is offered, not combined', async () => {
  const finder = await askWhichStays()
  try {
    const { tries } = server
    server.files['notes.txt'] = 'one\n'
    server.log.push({ path: 'notes.txt', txn_id: 'undone' })
    document.dispatchEvent?.(new Event('visibilitychange'))
    await quiet()
    assert.equal(server.tries, tries)
    assert.equal(finder.text(), 'mine\n')
    finder.button('Load latest').props.onClick()
    assert.ok(await until(() => !finder.button('Load latest')))
    await finder.edit()
    assert.equal(finder.text(), 'one\n')
  } finally { finder.view.unmount() }
})

test('typing on a file that stopped being text is kept for a choice', async () => {
  const finder = await typeWhileAway('lost', 'mine\n')
  try {
    server.binary = true
    server.log.push({ path: 'notes.txt', txn_id: 'theirs' })
    server.away = null
    const { tries } = server
    retryNow()
    assert.ok(await until(() => finder.button('Load latest')))
    assert.equal(finder.text(), 'mine\n')
    finder.button('Done').props.onClick()
    await quiet()
    assert.equal(server.tries, tries)
  } finally { finder.view.unmount() }
})

for (const binary of [false, true]) {
  test(`typing added after Load latest is kept, and the choice with it (${binary ? 'a file no longer text' : 'text'})`, async () => {
    const finder = await askWhichStays()
    try {
      let arrive
      server.reading = new Promise(resolve => { arrive = resolve })
      server.binary = binary
      finder.button('Load latest').props.onClick()
      await settle()
      finder.type('mine, and more\n')
      arrive()
      await quiet()
      assert.equal(finder.text(), 'mine, and more\n')
      assert.ok(finder.button('Load latest'), 'the choice is still open')
      assert.equal(server.files['notes.txt'], 'theirs\n')
      finder.button('Load latest').props.onClick()
      assert.ok(await until(() => !finder.button('Load latest')))
      assert.equal(finder.text(), undefined)
    } finally { finder.view.unmount() }
  })
}

test('typing added while a copy is made goes on in the copy', async () => {
  const finder = await askWhichStays()
  try {
    const open = file => finder.view.rerender({ ...finder.props, file, openFiles: ['notes.txt', file], onOpenFile: open })
    open('notes.txt')
    finder.button('Keep as a new file').props.onClick()
    finder.type('mine, and more\n')
    const copy = () => Object.keys(server.files).find(path => !['notes.txt', 'other.txt'].includes(path))
    assert.ok(await until(() => copy() && server.files[copy()] === 'mine, and more\n'))
    assert.equal(server.files['notes.txt'], 'theirs\n')
  } finally { finder.view.unmount() }
})

// A file left while its save is on its way is saved again at once. The first
// save lands, the second never arrives.
for (const ends of ['is lost last', 'is lost first', 'is answered', 'is lost only after the file is shown again']) {
  for (const now of ['theirs\n', 'one\n']) {
    test(`a second save that never arrives does not hide the one that landed, which ${ends}: ${now === 'one\n' ? 'an undo' : 'a newer edit'} stays`, async () => {
      server.files['other.txt'] = 'other\n'
      const finder = openNotes()
      const { writeFile } = finder.props.fileSource
      let failSecond
      try {
        await finder.edit()
        let answer
        let lose
        server.answers.push(new Promise((resolve, reject) => { answer = resolve; lose = () => reject(new TypeError('Failed to fetch')) }))
        finder.type('mine\n')
        assert.ok(await until(() => server.files['notes.txt'] === 'mine\n'))
        const second = new Promise(resolve => {
          finder.props.fileSource.writeFile = async () => {
            resolve()
            await new Promise((_, reject) => { failSecond = () => reject(new TypeError('Failed to fetch')) })
          }
        })
        finder.show('other.txt')
        await second
        server.away = 'unreachable'
        const secondFails = ends === 'is lost last' || ends.includes('shown again')
        if (secondFails) failSecond()
        await settle()
        if (ends === 'is answered') answer()
        else if (!ends.includes('shown again')) lose()
        await settle()
        if (!secondFails) failSecond()
        await settle()
        server.files['notes.txt'] = now
        server.log.push({ path: 'notes.txt', txn_id: 'theirs' })
        finder.props.fileSource.writeFile = writeFile
        server.away = null
        const { tries } = server
        finder.show('notes.txt')
        if (ends.includes('shown again')) {
          await quiet()
          assert.equal(server.files['notes.txt'], now)
          lose()
          assert.ok(await until(() => waiting().length === 1))
          retryNow()
        }
        assert.ok(await until(() => finder.text() === now && finder.status() === 'Saved'), `the editor shows ${finder.text()}`)
        assert.equal(server.files['notes.txt'], now)
        assert.equal(server.tries, tries, 'nothing is sent again')
      } finally { finder.view.unmount() }
    })
  }
}
