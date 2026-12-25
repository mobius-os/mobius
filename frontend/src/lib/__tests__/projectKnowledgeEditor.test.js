/* The Knowledge editors keep a draft tied to the file it was typed on: a save
   is combined with what a collaborator saved meanwhile; typing
   during a save stays unsaved; a closed skill keeps its draft; and a viewer
   reads the knowledge without being offered edits it can never save. */
import test, { after, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { QUERY_SHIM, HOOK_SHIM, elementsOf, shimHooksFor } from './componentHooksHarness.mjs'

// The editors run their own hooks; the file calls are stand-ins a test answers.
const hooks = shimHooksFor({
  '/components/Projects/ProjectInstructions.jsx?hooks': {
    '../../api/client.js': `export const api = { projects: { readFile: (...args) => globalThis.__knowledge.read(...args), changes: (...args) => globalThis.__knowledge.changes(...args), knowledge: (...args) => globalThis.__knowledge.knowledge(...args) } }
      export async function jsonOrThrow(response) { if (response.error) throw response.error; return response.body }`,
    '../../api/projectFiles.js': `export function writeProjectFile(...args) { return globalThis.__knowledge.write(...args) }
      export function keepProjectVersion(...args) { return globalThis.__knowledge.keep(...args) }`,
    // The real save, with this file's stand-ins for server answers.
    '../../lib/projectTextSave.js': `import { saveTypedText as save } from '/src/lib/projectTextSave.js'
      export { openSaves, textRevision } from '/src/lib/projectTextSave.js'
      const answer = async pending => {
        const { status, body, error } = await pending
        if (error && error.status == null) throw error
        return Response.json(error ? { detail: error.detail ?? error.message } : body, { status: error?.status ?? status ?? 200 })
      }
      export const saveTypedText = (source, save_) => save({ ...source, writeFile: (...args) => answer(source.writeFile(...args)), readFile: path => answer(source.readFile(path)), changes: after => answer(source.changes(after)) }, save_)`,
    // The owner's settings are read only for a pending review, which these hook tests never show.
    '../../hooks/queries.js': 'export const settingsQueries = { owner: { useQuery: () => ({ data: undefined }) } }',
  },
})

const vite = await createSsrRenderServer({ plugins: [hooks] })
const { default: ProjectInstructions, FileEditor, SkillsSection, editDraft, useKeptDrafts, UNCONFIRMED_MESSAGE, KEPT_CHANGING_MESSAGE, UNCLEAR_MESSAGE, draftAsNewFile } = await vite.ssrLoadModule('/src/components/Projects/ProjectInstructions.jsx?hooks')
const { default: ProjectSettings } = await vite.ssrLoadModule('/src/components/Projects/ProjectSettings.jsx')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
const { unsavedKnowledgeSnapshot } = await vite.ssrLoadModule('/src/lib/unsavedKnowledge.js')
const { projectDraftStore } = await vite.ssrLoadModule('/src/lib/projectDraftStore.js')
const { setShimQueryClient } = await vite.ssrLoadModule(QUERY_SHIM)
after(() => vite.close())

// The 'Saved' note clears on a browser timer.
globalThis.window ??= globalThis

const PROJECT_ID = 'project-1'
const PATH = 'AGENTS.md'
const fileKey = path => ['projects', 'knowledge-file', PROJECT_ID, path]
// Query notifications and the stand-ins' promises settle on the next turns.
const settle = () => new Promise(resolve => setTimeout(resolve, 5))

let client
let server
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  setShimQueryClient(client)
  // The file on the server, and every write the editor sent.
  server = { file: { content: 'v1', revision: 'r1' }, writes: [], write: null, changes: [], saving: null }
  globalThis.__knowledge = {
    read: async () => ({ status: 200, body: { ...server.file } }),
    // As GET /projects/<id>/changes: without a cursor only where the log stands.
    changes: async (projectId, after) => ({
      status: 200, body: { cursor: server.changes.length, truncated: false, changes: after == null ? [] : server.changes.slice(after) },
    }),
    // As PUT /projects/<id>/file: refused unless it names the current version.
    write: async (projectId, path, content, expectedRevision, { openedRevision, saveId } = {}) => {
      server.writes.push({ content, expectedRevision })
      server.opened = openedRevision
      server.saving = saveId
      if (server.write) return server.write(content, expectedRevision)
      return expectedRevision === server.file.revision ? { body: accept(content) } : conflict()
    },
  }
})

const conflict = () => ({ error: Object.assign(new Error('Conflict'), { status: 409, detail: { code: 'file_revision_conflict' } }) })

// The file becomes `content`, by the save on its way or by someone else.
function accept(content, by = server.saving) {
  server.changes.push({ path: PATH, kind: 'file_edited', txn_id: by })
  const revision = `r${Number(server.file.revision?.slice(1) ?? 0) + 1}`
  server.file = { content, revision }
  return { ok: true, path: PATH, revision }
}

function editor(props = {}) {
  client.setQueryData(fileKey(PATH), { ...server.file })
  const view = renderHook(() => FileEditor({ projectId: PROJECT_ID, path: PATH, label: 'Instructions', ...props }))
  const find = predicate => elementsOf(view.result.current).find(predicate)
  return {
    view,
    textarea: () => find(element => element.type === 'textarea'),
    type: text => find(element => element.type === 'textarea').props.onChange({ target: { value: text } }),
    save: () => find(element => element.type === 'button' && element.props.className === 'knowledge__primary'),
    status: () => find(element => element.props.className === 'knowledge__status')?.props.children,
  }
}

// Someone else (`theirs`) saves while `mine` is typed on `base`; then Save.
async function saveOver({ base, mine, theirs }) {
  server.file = { content: base, revision: base ? 'r1' : null }
  const view = editor()
  try {
    view.type(mine)
    server.file = { content: theirs, revision: 'r2' }
    client.setQueryData(fileKey(PATH), { ...server.file })
    await settle()
    // Nothing to read or choose: the text is still just unsaved.
    assert.equal(view.status(), 'Unsaved changes')
    assert.equal(view.textarea().props.value, mine)
    view.save().props.onClick()
    await settle(); await settle()
    assert.equal(view.status(), 'Saved')
    assert.equal(view.textarea().props.value, server.file.content)
    return server.file.content
  } finally { view.view.unmount() }
}

test('a save is combined with what someone else changed meanwhile', async () => {
  assert.equal(await saveOver({ base: 'one\ntwo\nthree', mine: 'ONE\ntwo\nthree', theirs: 'one\ntwo\nTHREE' }), 'ONE\ntwo\nTHREE')
})

test('lines both sides added at the same place are both kept', async () => {
  assert.equal(await saveOver({ base: 'one', mine: 'one\nmine', theirs: 'one\ntheirs' }), 'one\ntheirs\nmine')
  assert.equal(await saveOver({ base: '', mine: 'my rules', theirs: 'their rules\n' }), 'their rules\nmy rules')
})

test('on the same line the newer save stands, and names the version it was typed on so the other person is told', async () => {
  assert.equal(await saveOver({ base: 'one\ntwo\n', mine: 'one\nmine\n', theirs: 'one\ntheirs\n' }), 'one\nmine\n')
  assert.equal(server.opened, 'r1')
})

test('in a file that mixes line breaks, only the lines someone typed count as theirs', async () => {
  const mixed = 'one\r\ntwo\r\nthree\r\nadded by agent\n'
  assert.equal(
    await saveOver({ base: mixed, mine: 'one\ntwo\nthree\nadded by agent!\n', theirs: mixed.replace('two', 'TWO') }),
    'one\r\nTWO\r\nthree\r\nadded by agent!\n',
  )
})

// A save of `sent` lands, its answer is lost, and the person goes on to
// `edited` and saves again.
const elsewhere = content => accept(content, null)

async function saveAfterLostAnswer({ base, sent, edited, meanwhile = text => text }) {
  server.file = { content: base, revision: base ? 'r1' : null }
  const view = editor()
  try {
    view.type(sent)
    server.write = async content => { accept(content); return { error: new TypeError('Failed to fetch') } }
    view.save().props.onClick()
    await settle(); await settle()
    assert.equal(view.status(), UNCONFIRMED_MESSAGE)
    server.write = null
    if (meanwhile(server.file.content) !== server.file.content) elsewhere(meanwhile(server.file.content))
    view.type(edited)
    view.save().props.onClick()
    await settle(); await settle()
    assert.equal(view.status(), 'Saved')
    assert.equal(view.textarea().props.value, server.file.content)
    return server.file.content
  } finally { view.view.unmount() }
}

test('text saved without an answer is not added again once it is edited', async () => {
  assert.equal(await saveAfterLostAnswer({ base: 'one', sent: 'one\nI like te', edited: 'one\nI like tea' }), 'one\nI like tea')
  assert.equal(await saveAfterLostAnswer({ base: '', sent: 'My rlues\nTwo', edited: 'My rules\nTwo' }), 'My rules\nTwo')
  // Also when someone else saved in between.
  assert.equal(await saveAfterLostAnswer({
    base: 'one', sent: 'one\nI like te', edited: 'one\nI like tea', meanwhile: text => `${text}\ntheirs`,
  }), 'one\nI like tea\ntheirs')
  assert.equal(await saveAfterLostAnswer({
    base: 'one', sent: 'one\nI like te', edited: 'one\nI like tea', meanwhile: text => `${text}\ntheirs\n`,
  }), 'one\nI like tea\ntheirs\n')
  // Or changed that very text: theirs stands where nothing was typed since.
  const page = 'One\nTwo\nThree'
  assert.equal(await saveAfterLostAnswer({ base: '', sent: page, edited: page, meanwhile: text => text.replace('Three', 'THREE') }), 'One\nTwo\nTHREE')
  assert.equal(await saveAfterLostAnswer({
    base: '', sent: page, edited: page.replace('One', 'First'), meanwhile: text => text.replace('Three', 'THREE'),
  }), 'First\nTwo\nTHREE')
})

// Random typing, other people's edits, lost answers and saves that run into
// each other, against a server that keeps revisions as the real one does.
test('random sessions double or lose no text, and replace no unseen line without the server being able to tell', async () => {
  const { mergeText } = await vite.ssrLoadModule('/src/lib/textMerge.js')
  let seed = 1
  const random = () => { seed = (seed * 48271) % 2147483647; return seed / 2147483647 }
  const pick = list => list[Math.floor(random() * list.length)]
  const revisionOf = text => createHash('sha256').update(text, 'utf8').digest('hex')
  // What the server stores of a save typed on `base` when the file moved on:
  // both combined, or null for a clash (then the save stands, and whose lines
  // it replaced is told). A line both sides added may not end up there twice
  // (backend line_merge.merge3).
  const combined = (base, text, current) => {
    const merged = mergeText(base, text, current)
    const count = (all, line) => all.split('\n').filter(other => other === line).length
    const twice = text.split('\n').some(line => count(merged.text, line) > Math.max(count(text, line), count(current, line)))
    return merged.clashes.length || twice ? null : merged.text
  }
  for (let run = 0; run < 150; run += 1) {
    let next = 0
    const change = (text, who) => {
      const lines = text.split('\n')
      const line = `${who}${next += 1}.`
      const at = Math.floor(random() * lines.length)
      lines.splice(random() < 0.5 ? at : pick([at, lines.length]), random() < 0.5 ? 1 : 0, line)
      return lines.join('\n')
    }
    const log = []
    const versions = new Map()
    const seen = new Set()
    const removed = new Set() // the person's lines someone else took out
    const problems = []
    let content
    let undo = null
    const become = (text, by) => {
      content = text
      versions.set(revisionOf(text), text)
      log.push({ path: PATH, kind: 'file_edited', txn_id: by })
    }
    become('L1.\nL2.\nL3.', null)
    const file = () => ({ content, revision: revisionOf(content) })
    // Someone else types, or takes back what they just typed.
    const othersEdit = () => {
      if (random() < 0.5) return
      const before = content
      become(undo?.after === content && random() < 0.8 ? undo.before : change(content, 'theirs'), null)
      undo = { before, after: content }
      for (const line of before.split('\n')) if (!content.includes(line)) removed.add(line)
    }
    const lost = () => ({ error: new TypeError('Failed to fetch') })
    globalThis.__knowledge.read = async () => { const now = file(); othersEdit(); return { status: 200, body: now } }
    globalThis.__knowledge.changes = async (projectId, after) => ({ status: 200, body: { cursor: log.length, truncated: false, changes: after == null ? [] : log.slice(after) } })
    globalThis.__knowledge.keep = async (projectId, revision, text) => { versions.set(revision, text); return new Response(null, { status: 204 }) }
    globalThis.__knowledge.write = async (projectId, path, text, expected, { openedRevision, saveId } = {}) => {
      if (random() < 0.35) return lost()
      if (!log.some(row => row.txn_id === saveId)) {
        if (expected !== file().revision) return conflict()
        if (openedRevision && !versions.has(openedRevision)) return { error: Object.assign(new Error('Unavailable'), { status: 409, detail: { code: 'opened_revision_unavailable' } }) }
        const stored = openedRevision && openedRevision !== expected ? combined(versions.get(openedRevision), text, content) : text
        const gone = content.split('\n').filter(line => line.startsWith('theirs') && !seen.has(line) && !(stored ?? text).includes(line))
        if (gone.length && stored !== null) problems.push(`replaced unseen ${gone}`)
        become(stored ?? text, saveId)
      }
      return random() < 0.3 ? lost() : { status: 200, body: { ok: true, ...file() } }
    }
    client.setQueryData(fileKey(PATH), file())
    const view = renderHook(() => FileEditor({ projectId: PROJECT_ID, path: PATH, label: 'Instructions' }))
    const find = predicate => elementsOf(view.result.current).find(predicate)
    const textarea = () => find(element => element.type === 'textarea')
    const look = () => { for (const line of textarea().props.value.split('\n')) seen.add(line) }
    try {
      for (let step = 0; step < 6; step += 1) {
        look()
        textarea().props.onChange({ target: { value: change(textarea().props.value, 'mine') } })
        othersEdit()
        const pressed = textarea().props.value.split('\n')
        find(element => element.props.className === 'knowledge__primary').props.onClick()
        // Now and then typing goes on while the save is on its way.
        if (random() < 0.4) {
          await new Promise(resolve => setTimeout(resolve, 0))
          look()
          textarea().props.onChange({ target: { value: change(textarea().props.value, 'mine') } })
        }
        do await settle(); while (find(element => element.props.className === 'knowledge__primary').props.children === 'Saving…')
        const lines = content.split('\n')
        const doubled = lines.filter((line, index) => lines.indexOf(line) !== index)
        if (doubled.length) problems.push(`doubled ${doubled}`)
        if (find(element => element.props.className === 'knowledge__status').props.children === 'Saved') {
          const missing = pressed.filter(line => line.startsWith('mine') && !lines.includes(line) && !removed.has(line))
          if (missing.length) problems.push(`lost ${missing}`)
        }
        assert.deepEqual(problems, [], `run ${run}, step ${step}: ${JSON.stringify(content)}`)
      }
    } finally { view.unmount() }
  }
})

test('when nothing can tell whether a save landed, nothing is written again', async () => {
  const view = editor()
  try {
    view.type('v1\nmine')
    server.write = async content => { accept(content); return { error: new TypeError('Failed to fetch') } }
    view.save().props.onClick()
    await settle(); await settle()
    server.write = null
    elsewhere('v1\nmine, reworded')
    // That stretch of the project's changes is no longer kept.
    globalThis.__knowledge.changes = async (projectId, after) => ({
      status: 200, body: { cursor: server.changes.length, truncated: after != null, changes: [] },
    })
    const sent = server.writes.length
    view.save().props.onClick()
    await settle(); await settle()
    assert.equal(view.status(), UNCLEAR_MESSAGE)
    assert.equal(view.textarea().props.value, 'v1\nmine')
    assert.equal(server.writes.length, sent)
    assert.equal(server.file.content, 'v1\nmine, reworded')
  } finally { view.view.unmount() }
})

test('a save that failed and did not land still combines from where the typing began', async () => {
  server.file = { content: 'one\ntwo', revision: 'r1' }
  const view = editor()
  try {
    view.type('ONE\ntwo')
    server.write = async () => unavailable()
    view.save().props.onClick()
    await settle(); await settle()
    server.write = null
    elsewhere('one\nTWO')
    view.save().props.onClick()
    await settle(); await settle()
    assert.equal(server.file.content, 'ONE\nTWO')
  } finally { view.view.unmount() }
})

test('a save whose draft was discarded never goes on top of a newer one', async () => {
  const store = projectDraftStore('discarded-save')
  const kept = () => store.get()[PATH] ?? null
  store.update(PATH, { text: 'v1\nDISCARDED', revision: 'r1', base: 'v1' })
  let refuse
  server.write = () => new Promise(resolve => { refuse = () => resolve(conflict()) })
  const first = editor({ draft: kept(), onDraft: update => store.update(PATH, update) })
  first.save().props.onClick()
  await settle()
  // Settings closes with Discard; something new is typed and saved.
  first.view.unmount()
  store.clear()
  server.write = null
  elsewhere('v1\nNEW')
  refuse()
  await settle(); await settle()
  assert.equal(server.file.content, 'v1\nNEW')
  assert.equal(kept(), null)
})

// The text whose version a save named as the one its typing started from.
const openedText = async (...texts) => {
  const { textRevision } = await vite.ssrLoadModule('/src/lib/projectTextSave.js')
  for (const text of texts) if (await textRevision(text) === server.opened) return text
  return server.opened
}

test('replacing someone else’s line after a lost answer names the text it was typed on, so they are told', async () => {
  const view = editor()
  server.file = { content: 'one\ntwo', revision: 'r1' }
  client.setQueryData(fileKey(PATH), { ...server.file })
  await settle()
  try {
    view.type('one\ntwo\nmine')
    server.write = async content => { accept(content); return { error: new TypeError('Failed to fetch') } }
    view.save().props.onClick()
    await settle(); await settle()
    server.write = null
    elsewhere('THEIRS\ntwo\nmine')
    view.type('MINE\ntwo\nmine')
    view.save().props.onClick()
    await settle(); await settle()
    assert.equal(server.file.content, 'MINE\ntwo\nmine')
    assert.equal(await openedText('one\ntwo\nmine'), 'one\ntwo\nmine')
    // The next save replaces nobody's line and names the version it is on.
    const { revision } = server.file
    view.type('MINE\ntwo\nmine\nmore')
    view.save().props.onClick()
    await settle(); await settle()
    assert.equal(server.opened, revision)
  } finally { view.view.unmount() }
})

test('replacing someone else’s line typed during a combined save names the text it was typed on', async () => {
  server.file = { content: 'one\ntwo', revision: 'r1' }
  const view = editor()
  try {
    view.type('one\ntwo\nmine')
    server.file = { content: 'THEIRS\ntwo', revision: 'r2' }
    let finish
    server.write = (content, revision) => (revision === 'r1' ? conflict() : new Promise(resolve => { finish = () => resolve({ body: accept(content) }) }))
    view.save().props.onClick()
    await settle(); await settle()
    view.type('MINE\ntwo\nmine')
    finish()
    await settle(); await settle()
    server.write = null
    view.save().props.onClick()
    await settle(); await settle()
    assert.equal(server.file.content, 'MINE\ntwo\nmine')
    assert.equal(await openedText('one\ntwo\nmine'), 'one\ntwo\nmine')
  } finally { view.view.unmount() }
})

test('text discarded before its save is sent never is', async () => {
  const store = projectDraftStore('discarded-early')
  store.update(PATH, { text: 'v1\nDISCARDED', revision: 'r1', base: 'v1' })
  const view = editor({ draft: store.get()[PATH], onDraft: update => store.update(PATH, update) })
  const { changes } = globalThis.__knowledge
  let answer
  globalThis.__knowledge.changes = (...args) => new Promise(resolve => { answer = () => resolve(changes(...args)) })
  view.save().props.onClick()
  await settle()
  view.view.unmount()
  store.clear()
  answer()
  await settle(); await settle()
  assert.deepEqual(server.writes, [])
  assert.equal(server.file.content, 'v1')
})

test('a file that keeps changing is not called a dropped connection', async () => {
  const view = editor()
  try {
    view.type('mine')
    server.write = async () => conflict()
    view.save().props.onClick()
    await settle(); await settle()
    assert.equal(view.status(), KEPT_CHANGING_MESSAGE)
  } finally { view.view.unmount() }
})

test('typing during a combined save goes on top of the combined text', async () => {
  server.file = { content: 'one\r\ntwo\r\nthree\r\n', revision: 'r1' }
  const view = editor()
  try {
    view.type('ONE\ntwo\nthree\n')
    server.file = { content: 'one\r\ntwo\r\nTHREE\r\n', revision: 'r2' }
    let finish
    server.write = (content, revision) => (revision === 'r1' ? conflict() : new Promise(resolve => { finish = () => resolve({ body: accept(content) }) }))
    view.save().props.onClick()
    await settle(); await settle()
    view.type('ONE\ntwo!\nthree\n')
    finish()
    await settle(); await settle()
    assert.equal(server.file.content, 'ONE\r\ntwo\r\nTHREE\r\n', 'the file keeps its line breaks')
    assert.equal(view.textarea().props.value, 'ONE\ntwo!\nTHREE\n')
    assert.equal(view.status(), 'Unsaved changes')
  } finally { view.view.unmount() }
})

test('typing during a save stays unsaved, and the next save builds on the saved one', async () => {
  const view = editor()
  try {
    view.type('first')
    let finish
    server.write = content => new Promise(resolve => { finish = () => resolve({ body: accept(content) }) })
    view.save().props.onClick()
    await settle()
    view.type('first and more')
    finish()
    await settle()
    assert.equal(view.textarea().props.value, 'first and more')
    assert.equal(view.status(), 'Unsaved changes')
    assert.equal(view.save().props.disabled, false)
    server.write = null
    view.save().props.onClick()
    await settle()
    assert.deepEqual(server.writes, [
      { content: 'first', expectedRevision: 'r1' },
      { content: 'first and more', expectedRevision: 'r2' },
    ])
    assert.equal(view.status(), 'Saved')
    assert.equal(view.textarea().props.value, 'first and more')
    assert.equal(view.save().props.disabled, true)
  } finally { view.view.unmount() }
})

// Settings closed with Discard while a save was still being sent, then typed in
// again: the late answer is about the discarded text, not the new draft.
for (const outcome of ['success', 'refusal']) {
  test(`a save that ends in ${outcome} after its draft was discarded leaves a newer draft alone`, async () => {
    const store = projectDraftStore(`late-${outcome}`)
    const kept = () => store.get()[PATH] ?? null
    const open = () => editor({ draft: kept(), onDraft: update => store.update(PATH, update) })
    store.update(PATH, { text: 'same text', revision: 'r1', base: 'v1' })
    let finish
    server.write = content => new Promise(resolve => {
      finish = () => resolve(outcome === 'success' ? { body: accept(content) } : { error: Object.assign(new Error('Too large'), { status: 413 }) })
    })
    const first = open()
    first.save().props.onClick()
    await settle()
    assert.ok(kept().pending)
    first.view.unmount()
    store.clear()
    // The new draft happens to say the same, on a newer version of the file,
    // and is itself being saved.
    const fresh = { text: 'same text', revision: 'r7', base: 'theirs', tried: true, pending: 'its own save' }
    store.update(PATH, fresh)
    finish()
    await settle(); await settle()
    assert.deepEqual(kept(), fresh)
    store.clear()
  })
}

test('typing back to the original text during a save keeps it, and the next save sends it', async () => {
  const view = editor()
  try {
    view.type('edited')
    let finish
    server.write = content => new Promise(resolve => { finish = () => resolve({ body: accept(content) }) })
    view.save().props.onClick()
    await settle()
    // Back to the file as it was loaded, while the save of 'edited' is in flight.
    view.type('v1')
    finish()
    await settle()
    // The save committed 'edited'; what the user typed afterwards still stands.
    assert.equal(view.textarea().props.value, 'v1')
    assert.equal(view.status(), 'Unsaved changes')
    assert.equal(view.save().props.disabled, false)
    server.write = null
    view.save().props.onClick()
    await settle()
    assert.deepEqual(server.writes, [
      { content: 'edited', expectedRevision: 'r1' },
      { content: 'v1', expectedRevision: 'r2' },
    ])
    assert.equal(view.status(), 'Saved')
    assert.equal(server.file.content, 'v1')
  } finally { view.view.unmount() }
})

// Reports one kept draft the way the Knowledge draft store does.
function useKeptDraftsReporter(onDirtyChange) {
  return draft => { if (draft != null) onDirtyChange(PATH, 'Instructions'); else onDirtyChange(PATH, null) }
}

function dirtyReports() {
  // The settings window asks before closing whatever the editors report unsaved.
  const reported = new Map()
  return { reported, onDirtyChange: (path, name) => { if (name) reported.set(path, name); else reported.delete(path) } }
}

test('a sent save stays protected until it is confirmed, and a later edit stays unsaved', async () => {
  const { reported, onDirtyChange } = dirtyReports()
  const view = editor({ onDirtyChange })
  try {
    view.type('edited')
    let finish
    server.write = content => new Promise(resolve => { finish = () => resolve({ body: accept(content) }) })
    view.save().props.onClick()
    await settle()
    // Sent, not yet saved: leaving now would ask.
    assert.equal(reported.get(PATH), 'Instructions')
    // Back to the old text while 'edited' is still saving.
    view.type('v1')
    finish()
    await settle()
    // 'edited' is saved; the later edit is still unsaved and still protected.
    assert.equal(reported.get(PATH), 'Instructions')
    assert.equal(view.textarea().props.value, 'v1')
    assert.equal(view.status(), 'Unsaved changes')
  } finally { view.view.unmount() }
})

test('a sent save that is refused keeps the draft protected and says why', async () => {
  const { reported, onDirtyChange } = dirtyReports()
  const view = editor({ onDirtyChange })
  try {
    view.type('edited')
    let refuse
    server.write = () => new Promise(resolve => { refuse = () => resolve({ error: Object.assign(new Error('The disk is full.'), { status: 507 }) }) })
    view.save().props.onClick()
    await settle()
    assert.equal(reported.get(PATH), 'Instructions')
    // No edit since the save was sent.
    refuse()
    await settle()
    assert.equal(reported.get(PATH), 'Instructions')
    assert.equal(view.textarea().props.value, 'edited')
    assert.match(String(view.status()), /The disk is full\./)
    assert.equal(view.save().props.disabled, false)
  } finally { view.view.unmount() }
})

test('a confirmed save with no later edit leaves nothing to protect', async () => {
  const { reported, onDirtyChange } = dirtyReports()
  const view = editor({ onDirtyChange })
  try {
    view.type('edited')
    view.save().props.onClick()
    await settle()
    assert.equal(reported.has(PATH), false)
    assert.equal(view.status(), 'Saved')
  } finally { view.view.unmount() }
})

test('an editor reopened while its kept draft is still saving sends nothing more', async () => {
  // A skill collapsed mid-save and opened again: its parent kept the draft,
  // still pending from the first editor.
  const { reported, onDirtyChange } = dirtyReports()
  const kept = { text: 'edited', revision: 'r1', base: 'v1', pending: true }
  const view = editor({ draft: kept, onDraft() {}, onDirtyChange })
  try {
    assert.equal(view.save().props.disabled, true)
    assert.equal(view.save().props.children, 'Saving…')
    view.save().props.onClick()
    await settle()
    assert.deepEqual(server.writes, [])
    const discard = elementsOf(view.view.result.current).find(element => element.type === 'button' && element.props.children === 'Discard')
    assert.equal(discard.props.disabled, true)
    // Still protected until the first save settles.
    assert.equal(reported.get(PATH), 'Instructions')
  } finally { view.view.unmount() }
})

const unavailable = () => ({ error: Object.assign(new Error('Service unavailable.'), { status: 503 }) })

test('a failed refresh of a file keeps its editor, its draft and the leave warning', async () => {
  const { reported, onDirtyChange } = dirtyReports()
  const view = editor({ onDirtyChange })
  try {
    view.type('my unsaved text')
    globalThis.__knowledge.read = async () => unavailable()
    await client.refetchQueries({ queryKey: fileKey(PATH) })
    await settle()
    assert.equal(view.textarea().props.value, 'my unsaved text')
    assert.equal(reported.get(PATH), 'Instructions')
    const notice = elementsOf(view.view.result.current).find(element => element.props.className === 'knowledge__refresh-error')
    assert.ok(notice, 'the refresh error shows beside the editor')
    // Recovery brings the file back without touching the draft.
    globalThis.__knowledge.read = async () => ({ status: 200, body: { ...server.file } })
    await client.refetchQueries({ queryKey: fileKey(PATH) })
    await settle()
    assert.equal(view.textarea().props.value, 'my unsaved text')
    assert.equal(elementsOf(view.view.result.current).some(element => element.props.className === 'knowledge__refresh-error'), false)
  } finally { view.view.unmount() }
})

test('a failed background refresh of Knowledge keeps the editors mounted', async () => {
  const knowledgeKey = ['projects', 'knowledge', PROJECT_ID]
  client.setQueryData(knowledgeKey, KNOWLEDGE)
  globalThis.__knowledge.knowledge = async () => unavailable()
  const view = renderHook(() => ProjectInstructions({ project: { id: PROJECT_ID }, onDirtyChange() {} }))
  try {
    await client.refetchQueries({ queryKey: knowledgeKey })
    await settle()
    const all = elementsOf(view.result.current)
    assert.ok(all.some(element => element.props.className === 'knowledge__refresh-error'), 'the error shows above the editors')
    assert.ok(all.filter(element => element.type === FileEditor).length >= 2, 'Instructions and Memory editors stay mounted')
    assert.ok(all.some(element => element.type === SkillsSection), 'the skills stay mounted')
  } finally { view.unmount() }
})

test('Knowledge that never loaded shows the error with Try again instead of editors', async () => {
  globalThis.__knowledge.knowledge = async () => unavailable()
  const view = renderHook(() => ProjectInstructions({ project: { id: PROJECT_ID }, onDirtyChange() {} }))
  try {
    await settle(); await settle()
    const all = elementsOf(view.result.current)
    assert.equal(all.some(element => element.type === FileEditor), false)
    assert.ok(all.some(element => element.type === 'button' && element.props.children === 'Try again'))
  } finally { view.unmount() }
})

test('an Instructions draft stays on its own file when another file takes over, until it is saved or discarded', async () => {
  const knowledgeKey = ['projects', 'knowledge', PROJECT_ID]
  const claudeOnly = { ...KNOWLEDGE, paths: { ...KNOWLEDGE.paths, instructions: 'CLAUDE.md' } }
  client.setQueryData(knowledgeKey, claudeOnly)
  client.setQueryData(fileKey('CLAUDE.md'), { content: 'old rules', revision: 'c1' })
  client.setQueryData(fileKey('AGENTS.md'), { content: 'new rules', revision: 'a1' })
  client.setQueryData(fileKey(KNOWLEDGE.paths.memory), { content: '', revision: null })
  const { reported, onDirtyChange } = dirtyReports()
  const view = renderHook(() => ProjectInstructions({ project: { id: PROJECT_ID }, onDirtyChange }))
  const all = () => elementsOf(view.result.current)
  const instructions = () => all().find(element => element.type === FileEditor && element.props.label === 'Instructions')
  const note = () => all().find(element => element.props.className === 'knowledge__file-note')
  try {
    instructions().props.onDraft(current => editDraft(current, 'my edit', { content: 'old rules', revision: 'c1' }))
    await settle()
    // A collaborator adds AGENTS.md; the refreshed manifest now prefers it.
    client.setQueryData(knowledgeKey, KNOWLEDGE)
    await settle()
    assert.equal(instructions().props.path, 'CLAUDE.md')
    assert.equal(instructions().props.draft.text, 'my edit')
    assert.ok(note(), 'the editor says which file the edits are for')
    assert.equal(reported.get('CLAUDE.md'), 'Instructions')
    // Discarding lets the editor follow the project to AGENTS.md.
    instructions().props.onDraft(null)
    await settle()
    assert.equal(instructions().props.path, 'AGENTS.md')
    assert.equal(note(), undefined)
    assert.equal(reported.size, 0)
  } finally { view.unmount() }
})

test('saving a kept Instructions draft writes its original file, then follows the project', async () => {
  const knowledgeKey = ['projects', 'knowledge', PROJECT_ID]
  const claudeOnly = { ...KNOWLEDGE, paths: { ...KNOWLEDGE.paths, instructions: 'CLAUDE.md' } }
  client.setQueryData(knowledgeKey, claudeOnly)
  client.setQueryData(fileKey('CLAUDE.md'), { content: 'old rules', revision: 'c1' })
  client.setQueryData(fileKey('AGENTS.md'), { content: 'new rules', revision: 'a1' })
  client.setQueryData(fileKey(KNOWLEDGE.paths.memory), { content: '', revision: null })
  const writes = []
  globalThis.__knowledge.write = (projectId, path, content, expectedRevision) => {
    writes.push({ path, content, expectedRevision })
    return Promise.resolve({ body: { ok: true, path, revision: 'c2' } })
  }
  globalThis.__knowledge.read = async () => ({ status: 200, body: { content: 'my edit', revision: 'c2' } })
  globalThis.__knowledge.knowledge = async () => ({ body: KNOWLEDGE })
  const open = () => renderHook(() => ProjectInstructions({ project: { id: PROJECT_ID }, onDirtyChange() {} }))
  let view = open()
  const instructions = () => elementsOf(view.result.current).find(element => element.type === FileEditor && element.props.label === 'Instructions')
  try {
    instructions().props.onDraft(current => editDraft(current, 'my edit', { content: 'old rules', revision: 'c1' }))
    client.setQueryData(knowledgeKey, KNOWLEDGE)
    await settle()
    assert.equal(instructions().props.path, 'CLAUDE.md')
    // Saving through the kept draft, as the editor's Save does. The harness
    // holds one component's state at a time, so the page closes meanwhile; its
    // draft is the project's own and stays.
    const props = instructions().props
    view.unmount()
    const editorView = renderHook(() => FileEditor({ ...props }))
    const save = elementsOf(editorView.result.current).find(element => element.type === 'button' && element.props.className === 'knowledge__primary')
    save.props.onClick()
    await settle(); await settle()
    editorView.unmount()
    assert.deepEqual(writes, [{ path: 'CLAUDE.md', content: 'my edit', expectedRevision: 'c1' }])
    view = open()
    await settle()
    assert.equal(instructions().props.draft, null)
    assert.equal(instructions().props.path, 'AGENTS.md')
  } finally { view.unmount() }
})

test('a draft goes on plain undo only: back to where it began, never saved, on the same version', () => {
  const draft = { text: 'mine', revision: 'r1', base: 'v1' }
  // Undo before any save was tried, while the editor still shows r1.
  assert.equal(editDraft(draft, 'v1', { content: 'v1', revision: 'r1' }), null)
  // A collaborator's r2 is loaded now: matching where it began or what the
  // file now says proves nothing, so the text is kept.
  assert.deepEqual(editDraft(draft, 'v1', { content: 'theirs', revision: 'r2' }), { text: 'v1', revision: 'r1', base: 'v1', error: null })
  assert.deepEqual(editDraft(draft, 'theirs', { content: 'theirs', revision: 'r2' }), { text: 'theirs', revision: 'r1', base: 'v1', error: null })
  // Once a save was tried, only an acknowledged save or Discard ends it.
  const tried = { ...draft, tried: true }
  assert.deepEqual(editDraft(tried, 'v1', { content: 'v1', revision: 'r1' }), { ...tried, text: 'v1', error: null })
})

test('a save refused after the text went back to where it began keeps that text and its warning', async () => {
  client.setQueryData(fileKey(PATH), { ...server.file })
  const { reported, onDirtyChange } = dirtyReports()
  let kept = null
  const store = update => { kept = typeof update === 'function' ? update(kept) : update }
  const props = () => ({ projectId: PROJECT_ID, path: PATH, label: 'Instructions', draft: kept, onDraft: store })
  const view = renderHook(() => FileEditor(props()))
  const kept2 = useKeptDraftsReporter(onDirtyChange)
  try {
    const all = () => elementsOf(view.result.current)
    all().find(element => element.type === 'textarea').props.onChange({ target: { value: 'edited' } })
    view.rerender()
    let refuse
    server.write = () => new Promise(resolve => { refuse = () => resolve({ error: Object.assign(new Error('The disk is full.'), { status: 507 }) }) })
    all().find(element => element.props.className === 'knowledge__primary').props.onClick()
    await settle(); view.rerender()
    // Back to where it began while the save is still being sent.
    all().find(element => element.type === 'textarea').props.onChange({ target: { value: 'v1' } })
    refuse()
    await settle(); view.rerender()
    assert.equal(kept.text, 'v1')
    assert.match(kept.error, /The disk is full\./)
    kept2(kept)
    assert.equal(reported.get(PATH), 'Instructions')
  } finally { view.unmount() }
})

test('a save whose answer never came keeps the later text and says it couldn’t be confirmed', async () => {
  client.setQueryData(fileKey(PATH), { ...server.file })
  let kept = null
  const store = update => { kept = typeof update === 'function' ? update(kept) : update }
  const view = renderHook(() => FileEditor({ projectId: PROJECT_ID, path: PATH, label: 'Instructions', draft: kept, onDraft: store }))
  try {
    const all = () => elementsOf(view.result.current)
    all().find(element => element.type === 'textarea').props.onChange({ target: { value: 'edited' } })
    view.rerender()
    let drop
    server.write = content => new Promise(resolve => { drop = () => { accept(content); resolve({ error: new TypeError('Failed to fetch') }) } })
    all().find(element => element.props.className === 'knowledge__primary').props.onClick()
    await settle(); view.rerender()
    all().find(element => element.type === 'textarea').props.onChange({ target: { value: 'edited and more' } })
    // The write landed on the server, but its answer was lost on the way back.
    drop()
    await settle(); view.rerender()
    assert.equal(kept.text, 'edited and more')
    assert.equal(kept.error, UNCONFIRMED_MESSAGE)
    assert.equal(all().find(element => element.type === 'textarea').props.value, 'edited and more')
  } finally { view.unmount() }
})

test('a skill closed after a save failed says why when opened again', () => {
  const kept = { text: 'mine', revision: 'r1', base: 'v1', tried: true, error: 'The disk is full.' }
  const view = editor({ draft: kept, onDraft() {} })
  try { assert.equal(view.status(), 'The disk is full.') } finally { view.view.unmount() }
})

test('a save that finds its file removed offers saving it as a new one, without a second message', async () => {
  const view = editor({ actionsNode: null })
  try {
    view.type('my rules')
    globalThis.__knowledge.read = async () => ({ status: 404, body: { detail: 'Not found' } })
    server.write = async () => conflict()
    elementsOf(view.view.result.current).find(element => element.type === 'textarea').props.onKeyDown({ key: 's', ctrlKey: true, preventDefault() {} })
    await settle(); await settle()
    const notes = elementsOf(view.view.result.current).filter(element => element.props.className === 'knowledge__file-note')
    assert.equal(notes.length, 1)
    assert.match(JSON.stringify(notes[0].props.children), /removed or renamed/)
    assert.equal(view.textarea().props.value, 'my rules')
  } finally { view.view.unmount() }
})

test('a draft whose file was removed can only be saved as a new file, never over another', async () => {
  // The file is gone now (no revision); the draft began on r1.
  client.setQueryData(fileKey(PATH), { content: '', revision: null })
  let kept = { text: 'my rules', revision: 'r1', base: 'old rules' }
  const props = () => ({ projectId: PROJECT_ID, path: PATH, label: 'Instructions', draft: kept, onDraft: update => { kept = typeof update === 'function' ? update(kept) : update } })
  const view = renderHook(() => FileEditor(props()))
  try {
    const all = () => elementsOf(view.result.current)
    assert.ok(all().some(element => element.props.className === 'knowledge__file-note'))
    assert.equal(all().find(element => element.props.className === 'knowledge__primary').props.disabled, true)
    all().find(element => element.type === 'button' && element.props.children === 'Save as a new file here').props.onClick()
    view.rerender()
    // Someone put a file there again meanwhile: theirs is kept too.
    server.file = { content: 'their rules', revision: 'r5' }
    all().find(element => element.props.className === 'knowledge__primary').props.onClick()
    await settle(); await settle()
    assert.deepEqual(server.writes[0], { content: 'my rules', expectedRevision: null })
    assert.equal(server.file.content, 'their rules\nmy rules')
  } finally { view.unmount() }
})

test('a removed file that came back as it was is saved over, not added to', async () => {
  server.file = { content: 'old\nrules', revision: 'r1' }
  client.setQueryData(fileKey(PATH), { content: '', revision: null })
  let kept = { text: 'old\nmy rules', revision: 'r1', base: 'old\nrules' }
  const props = () => ({ projectId: PROJECT_ID, path: PATH, label: 'Instructions', draft: kept, onDraft: update => { kept = typeof update === 'function' ? update(kept) : update } })
  const view = renderHook(() => FileEditor(props()))
  try {
    const all = () => elementsOf(view.result.current)
    all().find(element => element.type === 'button' && element.props.children === 'Save as a new file here').props.onClick()
    view.rerender()
    all().find(element => element.props.className === 'knowledge__primary').props.onClick()
    await settle(); await settle()
    assert.equal(server.file.content, 'old\nmy rules')
  } finally { view.unmount() }
})

test('a removed file that came back keeps whose line the draft replaced', () => {
  const draft = { text: 'MINE\ntwo', revision: 'r2', base: 'THEIRS\ntwo', typedFrom: 'one\ntwo' }
  assert.deepEqual(draftAsNewFile(draft).began, { revision: 'r2', base: 'THEIRS\ntwo', typedFrom: 'one\ntwo' })
  assert.equal(draftAsNewFile(draft).typedFrom, undefined)
})

test('someone who can no longer edit still sees a kept draft, can copy it, and can discard it', () => {
  let kept = { text: 'my unsaved rules', revision: 'r1', base: 'v1' }
  const view = editor({ readOnly: true, draft: kept, onDraft: update => { kept = typeof update === 'function' ? update(kept) : update } })
  try {
    assert.equal(view.textarea().props.value, 'my unsaved rules')
    assert.equal(view.textarea().props.readOnly, true)
    const all = elementsOf(view.view.result.current)
    assert.ok(all.some(element => element.props.className === 'knowledge__file-note'))
    assert.equal(all.some(element => element.props.className === 'knowledge__primary'), false)
    all.find(element => element.type === 'button' && element.props.children === 'Discard').props.onClick()
    assert.equal(kept, null)
  } finally { view.view.unmount() }
})

test('Ctrl+S saves with Caps Lock on', async () => {
  const view = editor()
  try {
    view.type('edited')
    view.textarea().props.onKeyDown({ key: 'S', ctrlKey: true, preventDefault() {} })
    await settle()
    assert.deepEqual(server.writes, [{ content: 'edited', expectedRevision: 'r1' }])
  } finally { view.view.unmount() }
})

test('a new skill may not reuse the name of one already listed', async () => {
  const view = renderHook(() => useSkillsWithKeptDrafts({ knowledge: { ...KNOWLEDGE, skills: [{ path: '.claude/skills/deploy/SKILL.md', name: 'deploy', description: '' }] } }))
  try {
    const all = () => elementsOf(view.result.current)
    all().find(element => element.props['aria-label'] === 'New skill name').props.onChange({ target: { value: 'Deploy' } })
    view.rerender()
    all().find(element => element.type === 'form').props.onSubmit({ preventDefault() {} })
    await settle()
    view.rerender()
    assert.deepEqual(server.writes, [])
    assert.ok(all().some(element => element.props.className === 'projects-error' && element.props.children === 'A skill with that name already exists.'))
  } finally { view.unmount() }
})

test('the leave question learns which unsaved drafts are still being sent', () => {
  const reports = []
  const view = renderHook(() => useKeptDrafts((path, name, info) => reports.push([path, name, info?.sending ?? null]), () => 'Instructions'))
  try {
    view.result.current.updaterFor('AGENTS.md')({ text: 'x', revision: 'r1', base: 'v1', pending: true })
    view.rerender()
    assert.deepEqual(reports.at(-1), ['AGENTS.md', 'Instructions', true])
  } finally { view.unmount() }
})

test('Ctrl+S on a removed file’s draft sends nothing, like the disabled Save', async () => {
  client.setQueryData(fileKey(PATH), { content: '', revision: null })
  const kept = { text: 'my rules', revision: 'r1', base: 'old rules' }
  const view = renderHook(() => FileEditor({ projectId: PROJECT_ID, path: PATH, label: 'Instructions', draft: kept, onDraft() {} }))
  try {
    elementsOf(view.result.current).find(element => element.type === 'textarea').props.onKeyDown({ key: 's', ctrlKey: true, preventDefault() {} })
    await settle()
    assert.deepEqual(server.writes, [])
  } finally { view.unmount() }
})

test('a new skill may not take the name an unsaved draft still belongs to', async () => {
  // A draft for a skill someone removed: its row is an orphan now.
  const view = renderHook(() => {
    const kept = useKeptDrafts(null, () => 'the foo skill')
    if (!kept.drafts['.mobius/skills/foo/SKILL.md']) kept.updaterFor('.mobius/skills/foo/SKILL.md')({ text: 'mine', revision: 'r3', base: 'old' })
    return SkillsSection({ projectId: PROJECT_ID, knowledge: { ...KNOWLEDGE, skills: [] }, onChanged() {}, drafts: kept.drafts, draftFor: kept.updaterFor })
  })
  try {
    view.rerender()
    const all = () => elementsOf(view.result.current)
    all().find(element => element.props['aria-label'] === 'New skill name').props.onChange({ target: { value: 'foo' } })
    view.rerender()
    all().find(element => element.type === 'form').props.onSubmit({ preventDefault() {} })
    await settle()
    view.rerender()
    assert.deepEqual(server.writes, [])
    assert.ok(all().some(element => element.props.className === 'projects-error' && element.props.children === 'A skill with that name already exists.'))
  } finally { view.unmount() }
})

test('the draft store keeps its unsaved text outside the screen until it is saved, discarded or closed', () => {
  // Only this store's text: other tests' editors may still be reporting.
  const mine = () => unsavedKnowledgeSnapshot().filter(entry => entry.path === 'rescue/AGENTS.md')
  const view = renderHook(() => useKeptDrafts(null, () => 'Instructions'))
  try {
    view.result.current.updaterFor('rescue/AGENTS.md')({ text: 'my rules', revision: 'r1', base: 'v1' })
    view.rerender()
    assert.deepEqual(mine(), [{ path: 'rescue/AGENTS.md', label: 'Instructions', text: 'my rules' }])
    view.result.current.updaterFor('rescue/AGENTS.md')(null)
    view.rerender()
    assert.deepEqual(mine(), [])
    view.result.current.updaterFor('rescue/AGENTS.md')({ text: 'again', revision: 'r1', base: 'v1' })
    view.rerender()
    assert.equal(mine().length, 1)
  } finally { view.unmount() }
  assert.deepEqual(mine(), [])
})

test('a refresh never clears a draft, even one showing its exact text', async () => {
  // A save whose answer was lost: the draft is kept on the old revision.
  client.setQueryData(fileKey(PATH), { content: 'v1', revision: 'r1' })
  let kept = { text: 'edited', revision: 'r1', base: 'v1', tried: true, error: UNCONFIRMED_MESSAGE }
  const view = renderHook(() => FileEditor({ projectId: PROJECT_ID, path: PATH, label: 'Instructions', draft: kept, onDraft: update => { kept = typeof update === 'function' ? update(kept) : update } }))
  try {
    // A refresh shows the save landed: the text stays until it is saved
    // again (acknowledged) or discarded.
    client.setQueryData(fileKey(PATH), { content: 'edited', revision: 'r2' })
    await settle(); view.rerender(); await settle()
    assert.equal(kept?.text, 'edited')
    // Saving again finds its own text there and adds nothing twice; only that
    // acknowledged save ends the draft.
    server.file = { content: 'edited', revision: 'r2' }
    elementsOf(view.result.current).find(element => element.props.className === 'knowledge__primary').props.onClick()
    await settle(); await settle()
    assert.deepEqual(server.writes.at(-1), { content: 'edited', expectedRevision: 'r2' })
    assert.equal(kept, null)
  } finally { view.unmount() }
})

test('typing back to a version the draft already moved past keeps the text', () => {
  // Saved as r2; the editor's read is still the stale r1.
  const draft = { text: 'X and more', revision: 'r2', base: 'X', older: ['r1'] }
  assert.deepEqual(editDraft(draft, 'v1', { content: 'v1', revision: 'r1' }), { ...draft, text: 'v1', error: null })
  // The read it builds on still lets typing back clear it.
  assert.equal(editDraft(draft, 'X', { content: 'X', revision: 'r2' }), null)
})

test('typing back to the original during a save survives a refetch that returns the stale version', async () => {
  client.setQueryData(fileKey(PATH), { content: 'v1', revision: 'r1' })
  let kept = null
  const store = update => { kept = typeof update === 'function' ? update(kept) : update }
  const view = renderHook(() => FileEditor({ projectId: PROJECT_ID, path: PATH, label: 'Instructions', draft: kept, onDraft: store }))
  try {
    const all = () => elementsOf(view.result.current)
    all().find(element => element.type === 'textarea').props.onChange({ target: { value: 'X' } })
    view.rerender()
    let finish
    server.write = content => new Promise(resolve => { finish = () => resolve({ body: accept(content) }) })
    // The refetch after the save comes back with the stale version (cancelled
    // by a change event, or failed): the server holds X at r2 meanwhile.
    globalThis.__knowledge.read = async () => ({ status: 200, body: { content: 'v1', revision: 'r1' } })
    all().find(element => element.props.className === 'knowledge__primary').props.onClick()
    await settle(); view.rerender()
    all().find(element => element.type === 'textarea').props.onChange({ target: { value: 'v1' } })
    finish()
    await settle(); view.rerender(); await settle(); view.rerender()
    // The draft builds on r2 now and moved past r1: the stale r1 read can't clear it.
    assert.equal(kept?.text, 'v1')
    assert.equal(kept.revision, 'r2')
  } finally { view.unmount() }
})

test('a save that failed keeps the draft, even when the text matches a version loaded since', async () => {
  // The file is A (rA). A save of 'mine' starts from it and is held.
  client.setQueryData(fileKey(PATH), { content: 'A', revision: 'rA' })
  let kept = null
  const store = update => { kept = typeof update === 'function' ? update(kept) : update }
  const view = renderHook(() => FileEditor({ projectId: PROJECT_ID, path: PATH, label: 'Instructions', draft: kept, onDraft: store }))
  const all = () => elementsOf(view.result.current)
  try {
    all().find(element => element.type === 'textarea').props.onChange({ target: { value: 'mine' } })
    view.rerender()
    let refuse
    server.write = () => new Promise(resolve => { refuse = () => resolve(unavailable()) })
    all().find(element => element.props.className === 'knowledge__primary').props.onClick()
    await settle(); view.rerender()
    // A collaborator's B arrives by refresh; the person types B while saving.
    client.setQueryData(fileKey(PATH), { content: 'B', revision: 'rB' })
    view.rerender()
    all().find(element => element.type === 'textarea').props.onChange({ target: { value: 'B' } })
    view.rerender()
    refuse()
    await settle(); view.rerender(); await settle(); view.rerender()
    assert.equal(kept?.text, 'B')
    assert.equal(kept.error, UNCONFIRMED_MESSAGE)
    assert.equal(all().find(element => element.props.className === 'knowledge__primary').props.disabled, false)
  } finally { view.unmount() }
})

test('a viewer reads the file with nothing to save', () => {
  const view = editor({ readOnly: true })
  try {
    assert.equal(view.textarea().props.readOnly, true)
    assert.equal(view.textarea().props.value, 'v1')
    assert.equal(view.save(), undefined)
    assert.equal(view.status(), undefined)
  } finally { view.view.unmount() }
})

const SKILL = { path: '.mobius/skills/deploy/SKILL.md', name: 'deploy', description: 'Ship it.' }
const KNOWLEDGE = {
  paths: { instructions: PATH, memory: '.mobius/memory.md', skills: '.mobius/skills' },
  skills: [SKILL], review_pending: false,
}

// The skills list as ProjectInstructions draws it: its drafts are kept by the
// one Knowledge draft store, which also tells the settings window.
function useSkillsWithKeptDrafts({ knowledge, onDirtyChange = null, readOnly = false }) {
  const kept = useKeptDrafts(onDirtyChange, path => `the ${(knowledge.skills.find(skill => skill.path === path) || { name: path.split('/').slice(-2, -1)[0] }).name} skill`)
  return SkillsSection({ projectId: PROJECT_ID, knowledge, onChanged() {}, drafts: kept.drafts, draftFor: kept.updaterFor, readOnly })
}

test('a skill that leaves the list while it has a draft stays reachable until it is saved or discarded', () => {
  const reports = new Map()
  const onDirtyChange = (key, name) => { if (name) reports.set(key, name); else reports.delete(key) }
  let knowledge = KNOWLEDGE
  const view = renderHook(() => useSkillsWithKeptDrafts({ knowledge, onDirtyChange }))
  try {
    const all = () => elementsOf(view.result.current)
    const row = () => all().find(element => element.type === 'button' && String(element.props.className).startsWith('knowledge__skill'))
    const skillEditor = () => all().find(element => element.type === FileEditor)
    row().props.onClick()
    skillEditor().props.onDraft(current => editDraft(current, 'better steps', { content: 'steps', revision: 'r7' }))
    // Someone else removes or moves the skill: the refreshed list no longer has it.
    knowledge = { ...KNOWLEDGE, skills: [] }
    view.rerender()
    assert.equal(row().props.className, 'knowledge__skill knowledge__skill--orphan')
    assert.equal(skillEditor().props.path, SKILL.path)
    assert.equal(skillEditor().props.draft.text, 'better steps')
    assert.deepEqual([...reports], [[SKILL.path, 'the deploy skill']])
    // Discarding it lets it go.
    skillEditor().props.onDraft(null)
    assert.equal(row(), undefined)
    assert.equal(reports.size, 0)
  } finally { view.unmount() }
})

test('closing a skill keeps its unsaved draft, and the settings window still knows it is unsaved', () => {
  const reports = new Map()
  const onDirtyChange = (key, name) => { if (name) reports.set(key, name); else reports.delete(key) }
  const view = renderHook(() => useSkillsWithKeptDrafts({ knowledge: KNOWLEDGE, onDirtyChange }))
  try {
    const all = () => elementsOf(view.result.current)
    const toggle = () => all().find(element => element.props.className === 'knowledge__skill').props.onClick()
    const skillEditor = () => all().find(element => element.type === FileEditor)
    toggle()
    const loaded = { content: 'steps', revision: 'r7' }
    skillEditor().props.onDraft(current => editDraft(current, 'better steps', loaded))
    assert.equal(skillEditor().props.draft.text, 'better steps')
    toggle()
    assert.equal(skillEditor(), undefined)
    assert.ok(all().some(element => element.props.className === 'knowledge__unsaved'))
    assert.deepEqual([...reports], [[SKILL.path, 'the deploy skill']])
    toggle()
    assert.deepEqual(skillEditor().props.draft, { text: 'better steps', revision: 'r7', base: 'steps' })
    // Discarding it there clears it for good.
    skillEditor().props.onDraft(null)
    assert.equal(skillEditor().props.draft, null)
    assert.equal(reports.size, 0)
  } finally { view.unmount() }
})

test('a viewer gets no Add skill', () => {
  const view = renderHook(() => useSkillsWithKeptDrafts({ knowledge: KNOWLEDGE, readOnly: true }))
  try {
    const all = elementsOf(view.result.current)
    assert.equal(all.some(element => element.type === 'form'), false)
    assert.equal(all.some(element => element.props.children === 'Add skill'), false)
  } finally { view.unmount() }
})

function knowledgeFor(role) {
  const seeded = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  seeded.setQueryData(['projects', 'knowledge', PROJECT_ID], KNOWLEDGE)
  seeded.setQueryData(fileKey(PATH), { content: 'Be kind.', revision: 'r1' })
  seeded.setQueryData(fileKey(KNOWLEDGE.paths.memory), { content: '', revision: null })
  const membership = { role, members: [] }
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client: seeded },
    React.createElement(ProjectSettings, { project: { id: PROJECT_ID, name: 'Notes' }, section: 'instructions', membership, onSection() {} })))
}

test('Knowledge follows the member’s role: a viewer reads it, an editor edits it', () => {
  const viewer = knowledgeFor('viewer')
  assert.match(viewer, /<textarea aria-label="Instructions"[^>]*readOnly=""[^>]*>Be kind\.<\/textarea>/i)
  assert.doesNotMatch(viewer, />Save<|>Add skill<|New skill name/)
  assert.match(viewer, /deploy/)
  const editorView = knowledgeFor('editor')
  assert.doesNotMatch(editorView, /readOnly=""/i)
  // Save draws in the page's header once it is on screen (projectSettings.test.js).
  assert.match(editorView, />Add skill</)
})

// The pending-review banner of a saved copy, as the owner or a member sees it,
// with the owner's settings as loaded (`undefined`: not loaded yet).
function pendingReviewFor({ membership = null, settings } = {}) {
  const seeded = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  seeded.setQueryData(['projects', 'knowledge', PROJECT_ID], { ...KNOWLEDGE, review_pending: true })
  seeded.setQueryData(fileKey(PATH), { content: 'Be kind.', revision: 'r1' })
  seeded.setQueryData(fileKey(KNOWLEDGE.paths.memory), { content: '', revision: null })
  if (settings !== undefined) seeded.setQueryData(['settings'], settings)
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client: seeded },
    React.createElement(ProjectSettings, { project: { id: PROJECT_ID, name: 'Notes' }, section: 'instructions', membership, onSection() {} })))
}

test('a saved copy’s pending review says Claude can still find its skills only while Claude’s own skill loading is on', () => {
  const onNote = /Claude’s own skill loading is on, so Claude can still find them in the files\./
  const on = pendingReviewFor({ settings: { skills_enabled: true } })
  assert.match(on, /You can read them in Files first\. Claude’s own skill loading is on/)
  for (const settings of [{ skills_enabled: false }, {}, undefined]) {
    const plain = pendingReviewFor({ settings })
    assert.match(plain, /Möbius doesn’t give them to agents until you turn them on, because someone else wrote them\. You can read them in Files first\.</)
    assert.doesNotMatch(plain, onNote)
  }
  const member = pendingReviewFor({ membership: { role: 'editor', members: [] }, settings: { skills_enabled: true } })
  assert.match(member, /Möbius doesn’t give them to agents until the project owner turns them on\.</)
  assert.doesNotMatch(member, onNote)
})
