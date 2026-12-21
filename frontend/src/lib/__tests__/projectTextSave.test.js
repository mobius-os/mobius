import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'

import {
  handOverClosedTyping, keepTypingUntilSaved, lettingGoOfTyping, saveAsFileOwner, saveStatus, saveTypedText, takeInNewerText,
  takeKeptTyping, typingHandedOver, typingLeftUnsaved,
} from '../projectTextSave.js'
import { mergeText } from '../textMerge.js'

const revisionOf = text => createHash('sha256').update(text, 'utf8').digest('hex')
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

// A project file on a server that checks the revision a save replaces, as
// PUT /projects/<id>/file does, and keeps the versions it was handed. Like
// project_mutations, it compares a save with the file through the version the
// typing started from (`opened_revision`) and records a clash where the save
// replaced lines the file changed since.
function fakeServer(path, text) {
  const files = { [path]: text }
  const versions = new Map([[revisionOf(text), text]])
  const writes = []
  const clashes = []
  const source = {
    async writeFile(target, content, expected, { openedRevision } = {}) {
      writes.push({ target, content, expected, openedRevision })
      if (!(target in files)) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      if (revisionOf(files[target]) !== expected) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      if (openedRevision && !versions.has(openedRevision)) return json({ detail: { code: 'opened_revision_unavailable' } }, 409)
      const current = files[target]
      if (openedRevision && openedRevision !== revisionOf(current) && content !== current) {
        if (mergeText(versions.get(openedRevision), content, current).clashes.length) clashes.push(target)
      }
      files[target] = content
      versions.set(revisionOf(content), content)
      return json({ ok: true, path: target, revision: revisionOf(content) })
    },
    async readFile(target) {
      if (!(target in files)) return json({ detail: 'Not found' }, 404)
      return json({ content: files[target], revision: revisionOf(files[target]) })
    },
    async keepVersion(revision, content) {
      assert.equal(revisionOf(content), revision)
      versions.set(revision, content)
      return new Response(null, { status: 204 })
    },
  }
  return { files, versions, writes, clashes, source }
}

test('a save on the current revision lands as typed', async () => {
  const opened = 'one\ntwo\n'
  const server = fakeServer('a.txt', opened)
  const typedFrom = { revision: revisionOf(opened), text: opened }
  const result = await saveTypedText(server.source, { path: 'a.txt', text: 'one\ntwo!\n', base: opened, baseRevision: typedFrom.revision, typedFrom })
  assert.equal(server.files['a.txt'], 'one\ntwo!\n')
  assert.deepEqual(result, { saved: 'one\ntwo!\n', revision: revisionOf('one\ntwo!\n') })
})

test('an agent edit made meanwhile is combined with the typing, never overwritten', async () => {
  const opened = 'one\ntwo\nthree\n'
  const server = fakeServer('a.txt', opened)
  server.files['a.txt'] = 'ONE\ntwo\nthree\n' // the agent's newer edit
  const typedFrom = { revision: revisionOf(opened), text: opened }
  const result = await saveTypedText(server.source, { path: 'a.txt', text: 'one\ntwo\nthree!\n', base: opened, baseRevision: typedFrom.revision, typedFrom })
  assert.equal(server.files['a.txt'], 'ONE\ntwo\nthree!\n')
  assert.equal(result.saved, 'ONE\ntwo\nthree!\n')
  // Combined cleanly, the typing continues from the agent's version.
  assert.equal(server.writes.at(-1).openedRevision, revisionOf('ONE\ntwo\nthree\n'))
  assert.equal(server.writes.at(-1).expected, revisionOf('ONE\ntwo\nthree\n'))
  assert.deepEqual(server.clashes, [])
})

test('Windows line breaks survive a combined save', async () => {
  const opened = 'one\r\ntwo\r\nthree\r\n'
  const server = fakeServer('a.txt', opened)
  server.files['a.txt'] = 'ONE\r\ntwo\r\nthree\r\n'
  const typedFrom = { revision: revisionOf(opened), text: opened }
  await saveTypedText(server.source, { path: 'a.txt', text: 'one\r\ntwo\r\nthree!\r\n', base: opened, baseRevision: typedFrom.revision, typedFrom })
  assert.equal(server.files['a.txt'], 'ONE\r\ntwo\r\nthree!\r\n')
})

test('the version the typing started from is handed over when the server lacks it', async () => {
  const opened = 'one\n'
  const server = fakeServer('a.txt', 'one\n')
  server.versions.clear()
  server.versions.set(revisionOf('one\n'), 'one\n')
  const typedFrom = { revision: revisionOf('zero\n'), text: 'zero\n' }
  await saveTypedText(server.source, { path: 'a.txt', text: 'one!\n', base: opened, baseRevision: revisionOf(opened), typedFrom })
  assert.ok(server.versions.has(typedFrom.revision))
  assert.equal(server.files['a.txt'], 'one!\n')
})

test('a hand-over refused for room says why, not that a version was missing', async () => {
  const server = fakeServer('a.txt', 'one\n')
  const message = 'This Möbius is low on disk space, so it is not taking new content from collaborators.'
  server.source.keepVersion = async () => json({ detail: { code: 'storage_low', message } }, 413)
  const typedFrom = { revision: revisionOf('zero\n'), text: 'zero\n' }
  await assert.rejects(
    saveTypedText(server.source, { path: 'a.txt', text: 'one!\n', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom }),
    error => error.code === 'storage_low' && error.message === message,
  )
})

test('a refused save shows as not saved, not as typing in progress', () => {
  assert.equal(saveStatus({ saving: false, refused: true, typing: true }), 'Not saved')
  assert.equal(saveStatus({ saving: true, refused: true, typing: true }), 'Saving…')
  assert.equal(saveStatus({ saving: false, refused: false, typing: true }), 'Typing…')
  assert.equal(saveStatus({ saving: false, refused: false, typing: false }), 'Saved')
})

test('a renamed file is reported with where it went', async () => {
  const server = fakeServer('a.txt', 'one\n')
  server.source.writeFile = async () => json({ detail: { code: 'file_revision_conflict', current_path: 'b.txt' } }, 409)
  await assert.rejects(
    saveTypedText(server.source, { path: 'a.txt', text: 'one!\n', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null }),
    error => error.code === 'file_moved' && error.movedTo === 'b.txt',
  )
})

test('a removed file is reported, keeping the typing with the caller', async () => {
  const server = fakeServer('a.txt', 'one\n')
  delete server.files['a.txt']
  await assert.rejects(
    saveTypedText(server.source, { path: 'a.txt', text: 'one!\n', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null }),
    error => error.code === 'file_removed',
  )
})

const FIVE = 'a\nb\nc\nd\ne\n'

test('typing beside an agent edit on the neighbouring line records no clash', async () => {
  const server = fakeServer('a.txt', FIVE)
  server.files['a.txt'] = 'a\nB\nc\nd\ne\n' // the agent's newer edit, line 2
  const typedFrom = { revision: revisionOf(FIVE), text: FIVE }
  await saveTypedText(server.source, { path: 'a.txt', text: 'a\nb\nC\nd\ne\n', base: FIVE, baseRevision: typedFrom.revision, typedFrom })
  assert.equal(server.files['a.txt'], 'a\nB\nC\nd\ne\n')
  assert.deepEqual(server.clashes, [])
})

test('typing over the same lines as an agent edit still reaches the server as a clash', async () => {
  const server = fakeServer('a.txt', FIVE)
  server.files['a.txt'] = 'a\nb\nAgent\nd\ne\n'
  const typedFrom = { revision: revisionOf(FIVE), text: FIVE }
  await saveTypedText(server.source, { path: 'a.txt', text: 'a\nb\nMine\nd\ne\n', base: FIVE, baseRevision: typedFrom.revision, typedFrom })
  assert.equal(server.files['a.txt'], 'a\nb\nMine\nd\ne\n')
  assert.equal(server.writes.at(-1).openedRevision, typedFrom.revision)
  assert.deepEqual(server.clashes, ['a.txt'])
})

// An app's source: PUT /apps/<id>/source/file checks only the revision a
// save replaces; it neither combines nor records a clash.
function revisionOnlyServer(path, text) {
  const server = fakeServer(path, text)
  delete server.source.keepVersion
  const write = server.source.writeFile
  server.source.writeFile = (target, content, expected) => write(target, content, expected)
  return server
}

test('on a revision-only source, typing never silently replaces an agent edit to the same lines', async () => {
  const opened = 'title = "Old"\n'
  const server = revisionOnlyServer('app.py', opened)
  server.files['app.py'] = 'title = "Agent"\n'
  const typedFrom = { revision: revisionOf(opened), text: opened }
  await assert.rejects(
    saveTypedText(server.source, { path: 'app.py', text: 'title = "Mine"\n', base: opened, baseRevision: typedFrom.revision, typedFrom }),
    error => error.code === 'file_changed'
      && error.latest.content === 'title = "Agent"\n'
      && error.latest.revision === revisionOf('title = "Agent"\n'),
  )
  assert.equal(server.files['app.py'], 'title = "Agent"\n')
})

test('on a revision-only source, edits on different lines still combine', async () => {
  const server = revisionOnlyServer('a.txt', FIVE)
  server.files['a.txt'] = 'A\nb\nc\nd\ne\n'
  await saveTypedText(server.source, { path: 'a.txt', text: 'a\nb\nc\nd\nE\n', base: FIVE, baseRevision: revisionOf(FIVE), typedFrom: null })
  assert.equal(server.files['a.txt'], 'A\nb\nc\nd\nE\n')
})

test('a file that keeps changing asks for more typing or Done rather than promising a retry', async () => {
  const server = fakeServer('a.txt', 'one\n')
  let n = 0
  server.source.readFile = async () => json({ content: `other ${n}\n`, revision: `r${n++}` })
  server.source.writeFile = async () => json({ detail: { code: 'file_revision_conflict' } }, 409)
  await assert.rejects(
    saveTypedText(server.source, { path: 'a.txt', text: 'one\ntwo\n', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null }),
    error => /press Done to try again/.test(error.message) && !/will save again/.test(error.message),
  )
})

test('an open editor takes in a neighbouring edit without marking a clash', () => {
  const project = { keepVersion() {} }
  assert.deepEqual(takeInNewerText(project, { text: 'a\nb\nC\nd\ne\n', base: FIVE }, 'a\nB\nc\nd\ne\n'), { text: 'a\nB\nC\nd\ne\n', clashed: false })
  assert.deepEqual(takeInNewerText(project, { text: 'a\nb\nMine\nd\ne\n', base: FIVE }, 'a\nb\nX\nd\ne\n'), { text: 'a\nb\nMine\nd\ne\n', clashed: true })
  assert.equal(takeInNewerText({}, { text: 'a\nb\nMine\nd\ne\n', base: FIVE }, 'a\nb\nX\nd\ne\n'), null)
})

test('an editor closed before its autosave ran still hands over the shown file and its kept drafts to save', () => {
  const shown = { selected: 'notes.md', dirty: true, content: 'typed', baseline: 'saved', revision: 'r1' }
  const drafts = { 'other.md': { content: 'kept', baseline: 'old', revision: 'r2' } }
  assert.deepEqual(typingLeftUnsaved({ shown, drafts }), [
    ['other.md', drafts['other.md']],
    ['notes.md', { content: 'typed', baseline: 'saved', revision: 'r1' }],
  ])
  // Nothing typed since the last save, or a file the server co-edits, has nothing to hand over.
  assert.deepEqual(typingLeftUnsaved({ shown: { ...shown, dirty: false }, drafts: {} }), [])
  assert.deepEqual(typingLeftUnsaved({ shown, drafts: {}, coEditedPath: 'notes.md' }), [])
  assert.deepEqual(typingLeftUnsaved({ shown: null, drafts: null }), [])
})

test('an editor closed on typing waiting for its choice hands it over with that choice', () => {
  const latest = { content: 'theirs', revision: 'r3' }
  const shown = { selected: 'notes.md', dirty: true, content: 'typed', baseline: 'saved', revision: 'r1', latest }
  const drafts = { 'other.md': { content: 'kept', baseline: 'old', revision: 'r2', latest } }
  assert.deepEqual(typingLeftUnsaved({ shown, drafts }), [
    ['other.md', drafts['other.md']],
    ['notes.md', { content: 'typed', baseline: 'saved', revision: 'r1', latest }],
  ])
})

test('left typing already waiting for its choice is kept for it, never saved', async () => {
  const server = fakeServer('notes.md', 'theirs\n')
  let attempts = 0
  const latest = { content: 'theirs\n', revision: revisionOf('theirs\n') }
  const typing = { content: 'mine\n', baseline: 'one\n', revision: revisionOf('one\n'), typedFrom: null, latest }
  const outcome = await keepTypingUntilSaved({
    sourceId: 'project-1', path: 'notes.md', typing,
    save: async () => { attempts += 1; return { saved: 'mine\n', revision: revisionOf('mine\n') } },
    sleep: async () => {},
  })
  assert.equal(outcome, 'kept')
  assert.equal(attempts, 0, 'no save is tried')
  assert.equal(unloadAsks(), true)
  assert.deepEqual(takeKeptTyping('project-1', 'notes.md'), typing, 'it comes back with its choice')
  assert.equal(unloadAsks(), false)
  assert.equal(server.files['notes.md'], 'theirs\n')
})

// A server that answers 503 while `down`, as one restarting or overloaded does.
function flakyServer(path, text) {
  const server = fakeServer(path, text)
  const healthy = server.source.writeFile
  server.down = true
  server.source.writeFile = (...args) => (server.down ? json({ detail: 'Service unavailable' }, 503) : healthy(...args))
  return server
}

// Saves typing into notes.md the way an editor does (ProjectFinder
// `persistText`): as the file's newest save, its owner.
function ownerSave(server, typing) {
  return saveAsFileOwner('project-1', 'notes.md', signal => saveTypedText(server.source, {
    path: 'notes.md', text: typing.content, base: typing.baseline, baseRevision: typing.revision, typedFrom: typing.typedFrom, signal,
  }))
}

function leftTyping(server, opened, typed) {
  const revision = revisionOf(opened)
  const typing = { content: typed, baseline: opened, revision, typedFrom: { revision, text: opened } }
  return { typing, save: kept => ownerSave(server, kept) }
}

// Holds the next write in flight until `release()`; the server sees it only then.
function holdNextWrite(server) {
  const write = server.source.writeFile
  const held = {}
  server.source.writeFile = (...args) => {
    server.source.writeFile = write
    return new Promise(resolve => { held.release = () => resolve(write(...args)) })
  }
  return held
}

// The page the kept typing lives in: whether closing or reloading it would
// ask first, as the browser decides from its `beforeunload` listeners.
globalThis.window = new EventTarget()
function unloadAsks() {
  const event = new Event('beforeunload', { cancelable: true })
  globalThis.window.dispatchEvent(event)
  return event.defaultPrevented
}

// A retry wait the test ends by hand (`next()`), recording each delay asked for.
function heldSleep() {
  const waits = []
  let release = null
  return {
    waits,
    sleep: ms => { waits.push(ms); return new Promise(resolve => { release = resolve }) },
    next: () => release?.(),
  }
}
const settle = () => new Promise(resolve => setImmediate(resolve))

test('typing left by a closed editor survives a failed save and comes back when the file is reopened', async () => {
  const server = flakyServer('notes.md', 'one\n')
  const { typing, save } = leftTyping(server, 'one\n', 'one\ntwo\n')
  const wait = heldSleep()
  const outcome = keepTypingUntilSaved({ sourceId: 'project-1', path: 'notes.md', typing, save, sleep: wait.sleep })
  await settle()
  assert.equal(wait.waits.length, 1, 'the failed save waits to retry')
  assert.equal(server.files['notes.md'], 'one\n')
  // Reopening the file hands the typing to its editor, once; another
  // project's file of the same name has none.
  assert.equal(takeKeptTyping('project-2', 'notes.md'), null)
  assert.deepEqual(takeKeptTyping('project-1', 'notes.md'), typing)
  assert.equal(takeKeptTyping('project-1', 'notes.md'), null)
  // The retry then stands down, and the editor's own save lands it once the server is back.
  wait.next()
  assert.equal(await outcome, 'taken')
  server.down = false
  await save(typing)
  assert.equal(server.files['notes.md'], 'one\ntwo\n')
})

test('typing left by a closed editor keeps being retried past the listed delays until the server recovers', async () => {
  const server = flakyServer('notes.md', 'one\n')
  const { typing, save } = leftTyping(server, 'one\n', 'one\ntwo\n')
  const waits = []
  const outcome = await keepTypingUntilSaved({
    sourceId: 'project-1', path: 'notes.md', typing, save,
    retryDelays: [2000, 10000], retryEvery: 60000,
    sleep: async ms => { waits.push(ms); if (waits.length === 6) server.down = false },
  })
  assert.equal(outcome, 'saved')
  assert.deepEqual(waits, [2000, 10000, 60000, 60000, 60000, 60000])
  assert.equal(server.files['notes.md'], 'one\ntwo\n')
  assert.equal(takeKeptTyping('project-1', 'notes.md'), null)
})

test('a left-typing retry in flight when its editor takes the file back never writes over the newer save', async () => {
  const server = flakyServer('notes.md', 'one\n')
  const { typing, save } = leftTyping(server, 'one\n', 'one!\n')
  const wait = heldSleep()
  const outcome = keepTypingUntilSaved({ sourceId: 'project-1', path: 'notes.md', typing, save, sleep: wait.sleep })
  await settle()
  // The exit save got a 503; its first retry is now on its way to the server.
  server.down = false
  const retry = holdNextWrite(server)
  wait.next()
  await settle()
  // The file is reopened, the same line changed again, and that edit saves.
  const kept = takeKeptTyping('project-1', 'notes.md')
  await ownerSave(server, { ...kept, content: 'one!!\n' })
  assert.equal(server.files['notes.md'], 'one!!\n')
  // The old retry then reaches the server: refused for its stale revision,
  // it stands down without taking in the newer text and writing again.
  const writesBefore = server.writes.length
  retry.release()
  assert.equal(await outcome, 'taken')
  assert.equal(server.writes.length, writesBefore + 1)
  assert.equal(server.writes.at(-1).content, 'one!\n')
  assert.equal(server.files['notes.md'], 'one!!\n')
  assert.equal(unloadAsks(), false)
})

test('an older save of a file still in flight stops once a newer save of it lands', async () => {
  // A left file's draft saving in the background while its editor, shown
  // again, saves newer typing on the same line.
  const server = fakeServer('notes.md', 'one\n')
  const revision = revisionOf('one\n')
  const typedFrom = { revision, text: 'one\n' }
  const draft = holdNextWrite(server)
  const older = ownerSave(server, { content: 'one!\n', baseline: 'one\n', revision, typedFrom })
  await settle()
  await ownerSave(server, { content: 'one!!\n', baseline: 'one\n', revision, typedFrom })
  draft.release()
  await assert.rejects(older, error => error.code === 'save_superseded')
  assert.equal(server.files['notes.md'], 'one!!\n')
  assert.deepEqual(server.writes.map(write => write.content), ['one!!\n', 'one!\n'])
})

test('closing or reloading the page asks first exactly while typing is kept', async () => {
  assert.equal(unloadAsks(), false)
  // Kept through a failed save: the page asks; once it saves, it no longer does.
  const server = flakyServer('notes.md', 'one\n')
  const { typing, save } = leftTyping(server, 'one\n', 'one\ntwo\n')
  const wait = heldSleep()
  const saved = keepTypingUntilSaved({ sourceId: 'project-1', path: 'notes.md', typing, save, sleep: wait.sleep })
  await settle()
  assert.equal(unloadAsks(), true)
  server.down = false
  wait.next()
  assert.equal(await saved, 'saved')
  assert.equal(unloadAsks(), false)
  // Two files kept: taking one back still leaves the other to protect.
  server.down = true
  const first = heldSleep()
  const second = heldSleep()
  const a = keepTypingUntilSaved({ sourceId: 'project-1', path: 'a.md', typing, save, sleep: first.sleep })
  const b = keepTypingUntilSaved({ sourceId: 'project-1', path: 'b.md', typing, save, sleep: second.sleep })
  await settle()
  assert.equal(unloadAsks(), true)
  takeKeptTyping('project-1', 'a.md')
  assert.equal(unloadAsks(), true)
  takeKeptTyping('project-1', 'b.md')
  assert.equal(unloadAsks(), false)
  first.next(); second.next()
  assert.deepEqual(await Promise.all([a, b]), ['taken', 'taken'])
})

test('left typing that clashes with a newer edit is kept for its editor rather than retried', async () => {
  const server = fakeServer('notes.md', 'one\n')
  let attempts = 0
  const refused = Object.assign(new Error('This file changed elsewhere on the same lines.'), { code: 'file_changed' })
  const typing = { content: 'mine\n', baseline: 'one\n', revision: revisionOf('one\n'), typedFrom: null }
  const outcome = await keepTypingUntilSaved({
    sourceId: 'project-1', path: 'notes.md', typing,
    save: async () => { attempts += 1; throw refused },
    sleep: async () => {},
  })
  assert.equal(outcome, 'kept')
  assert.equal(attempts, 1)
  // Still protected from a reload until its editor takes it back.
  assert.equal(unloadAsks(), true)
  assert.deepEqual(takeKeptTyping('project-1', 'notes.md'), typing)
  assert.equal(unloadAsks(), false)
  assert.equal(server.files['notes.md'], 'one\n')
})

test('letting go of files waits for their saves and asks only about typing still unsaved', async () => {
  const unsaved = new Set(['a.md', 'b.md'])
  const asked = []
  const confirm = async paths => { asked.push(paths); return true }
  // Saves that finish while it waits: no question.
  const settled = await lettingGoOfTyping({ paths: ['a.md'], unsaved: () => unsaved, confirm, sleep: async () => { unsaved.delete('a.md') } })
  assert.equal(settled, true)
  assert.deepEqual(asked, [])
  // Typing that still can't save asks, and the answer decides.
  const stuck = await lettingGoOfTyping({ paths: ['b.md'], unsaved: () => unsaved, confirm: async paths => { asked.push(paths); return false }, sleep: async () => {} })
  assert.equal(stuck, false)
  assert.deepEqual(asked, [['b.md']])
})

test('leaving a project that another navigation overtook neither asks nor goes ahead', async () => {
  const unsaved = new Set(['a.md'])
  let asked = 0
  // Back pressed while it waited for a save: no question, no navigation,
  // even though the save then landed.
  let wanted = true
  const overtakenWhileWaiting = await lettingGoOfTyping({
    paths: ['a.md'], unsaved: () => unsaved, stillWanted: () => wanted,
    confirm: async () => { asked += 1; return true },
    sleep: async () => { wanted = false; unsaved.delete('a.md') },
  })
  assert.equal(overtakenWhileWaiting, false)
  assert.equal(asked, 0)
  // Back pressed while the question was open: its answer is not acted on.
  unsaved.add('a.md')
  wanted = true
  const overtakenWhileAsking = await lettingGoOfTyping({
    paths: ['a.md'], unsaved: () => unsaved, stillWanted: () => wanted,
    confirm: async () => { asked += 1; wanted = false; return true },
    sleep: async () => {},
  })
  assert.equal(overtakenWhileAsking, false)
  assert.equal(asked, 1)
})

test('co-edited typing a closed editor cannot get confirmed is the store’s from the moment it closes, through a failed fallback, until reopened', async () => {
  // The Finder closed (All projects) while the server was not confirming:
  // the detached editor is still trying to send, so nothing is kept yet,
  // but closing the page already asks.
  const server = flakyServer('notes.md', 'one\n')
  const { typing, save } = leftTyping(server, 'one\n', 'one\ntwo\n')
  const wait = heldSleep()
  const end = handOverClosedTyping({ sourceId: 'project-1', path: 'notes.md', save, sleep: wait.sleep })
  assert.equal(unloadAsks(), true, 'asks while the typing is still being handed over')
  // The session gives up and hands the typing back; its fallback save gets a 503.
  const outcome = end(typing)
  await settle()
  assert.equal(server.files['notes.md'], 'one\n')
  assert.equal(wait.waits.length, 1, 'the failed fallback waits to retry')
  assert.equal(unloadAsks(), true, 'still asks: the typing is kept, not lost')
  // Reopening the file gets it back.
  assert.deepEqual(takeKeptTyping('project-1', 'notes.md'), typing)
  wait.next()
  assert.equal(await outcome, 'taken')
  assert.equal(unloadAsks(), false)
})

test('a handover that ends with everything confirmed keeps nothing and stops asking', async () => {
  const end = handOverClosedTyping({ sourceId: 'project-1', path: 'notes.md', save: () => assert.fail('nothing to save') })
  assert.equal(unloadAsks(), true)
  assert.equal(await end(null), null)
  assert.equal(unloadAsks(), false)
  assert.equal(takeKeptTyping('project-1', 'notes.md'), null)
  // Ending twice changes nothing.
  assert.equal(await end(null), null)
})

test('typing kept for a file renamed meanwhile follows it to its new name', async () => {
  const revision = revisionOf('one\n')
  const typing = { content: 'one\ntwo\n', baseline: 'one\n', revision, typedFrom: null }
  const paths = []
  const save = async (_kept, at) => {
    paths.push(at)
    if (at === 'notes.md') throw Object.assign(new Error('This file was renamed.'), { code: 'file_moved', movedTo: 'docs/notes.md' })
    throw Object.assign(new Error('Service unavailable'), { status: 503 })
  }
  const wait = heldSleep()
  const outcome = keepTypingUntilSaved({ sourceId: 'project-1', path: 'notes.md', typing, save, sleep: wait.sleep })
  await settle()
  assert.deepEqual(paths, ['notes.md', 'docs/notes.md'], 'saved again at once under the new name')
  assert.equal(takeKeptTyping('project-1', 'notes.md'), null)
  assert.deepEqual(takeKeptTyping('project-1', 'docs/notes.md'), typing, 'offered back when the renamed file opens')
  wait.next()
  assert.equal(await outcome, 'taken')
  assert.equal(unloadAsks(), false)
})

// A file renamed from notes.md to docs/notes.md on the server, where an
// editor saves at the new name; the first save of typing kept for the old
// name is held in flight until `release()`, then told of the rename.
function renamedServer(text) {
  const server = fakeServer('docs/notes.md', text)
  const write = server.source.writeFile
  const held = {}
  server.source.writeFile = (target, ...rest) => {
    if (target !== 'notes.md') return write(target, ...rest)
    return new Promise(resolve => {
      held.release = () => resolve(json({ detail: { code: 'file_revision_conflict', current_path: 'docs/notes.md' } }, 409))
    })
  }
  return { server, held }
}

// Saves as ProjectFinder does for each: an editor's typing, and typing a
// closed editor left (`keepTypingUntilSaved`), at the path it has now.
const editorSave = (server, path, typing) => saveAsFileOwner('project-1', path, signal => saveTypedText(server.source, {
  path, text: typing.content, base: typing.baseline, baseRevision: typing.revision, typedFrom: typing.typedFrom, signal,
}))
const keptSave = server => (kept, at, order) => saveAsFileOwner('project-1', at, signal => saveTypedText(server.source, {
  path: at, text: kept.content, base: kept.baseline, baseRevision: kept.revision, typedFrom: kept.typedFrom, signal,
  yieldOnClash: !!order?.yieldOnClash,
}), { keptTyping: true })

for (const [lines, older, newer, combined] of [
  ['the same line', 'one older\n', 'one newer\n', null],
  ['other lines', 'one\ntwo\n', 'one newer\n', 'one newer\ntwo\n'],
]) {
  test(`typing that follows a rename never writes over a newer save there (${lines})`, async () => {
    const { server, held } = renamedServer('one\n')
    const { typing } = leftTyping(server, 'one\n', older)
    const outcome = keepTypingUntilSaved({ sourceId: 'project-1', path: 'notes.md', typing, save: keptSave(server), sleep: async () => {} })
    await settle()
    // The renamed file is opened (nothing kept there yet) and a newer edit saves.
    assert.equal(takeKeptTyping('project-1', 'docs/notes.md'), null)
    const revision = revisionOf('one\n')
    await editorSave(server, 'docs/notes.md', { content: newer, baseline: 'one\n', revision, typedFrom: { revision, text: 'one\n' } })
    // The old save then learns of the rename, and the typing follows it.
    held.release()
    if (combined) {
      // On other lines it combines beneath the newer save.
      assert.equal(await outcome, 'saved')
      assert.equal(server.files['docs/notes.md'], combined)
      return
    }
    // On the same lines it waits beside the newer save for a choice.
    assert.equal(await outcome, 'kept')
    assert.equal(server.files['docs/notes.md'], newer)
    const kept = takeKeptTyping('project-1', 'docs/notes.md')
    assert.equal(kept.content, older)
    assert.deepEqual(kept.latest, { content: newer, revision: revisionOf(newer) })
    assert.equal(unloadAsks(), false)
  })
}

test('typing kept before an editor saved its file still wins the same lines over a save made before it', async () => {
  // An editor's save that started before the typing was left is older: the
  // typing replaces its lines as the newest typing, as before.
  const server = fakeServer('notes.md', 'one\n')
  const revision = revisionOf('one\n')
  await editorSave(server, 'notes.md', { content: 'one earlier\n', baseline: 'one\n', revision, typedFrom: { revision, text: 'one\n' } })
  const { typing } = leftTyping(server, 'one\n', 'one later\n')
  assert.equal(await keepTypingUntilSaved({ sourceId: 'project-1', path: 'notes.md', typing, save: keptSave(server), sleep: async () => {} }), 'saved')
  assert.equal(server.files['notes.md'], 'one later\n')
})

test('a file whose typing is still being handed over says when it has been', async () => {
  assert.equal(typingHandedOver('project-1', 'notes.md'), null)
  const end = handOverClosedTyping({ sourceId: 'project-1', path: 'notes.md', save: async () => {} })
  const other = handOverClosedTyping({ sourceId: 'project-1', path: 'other.md', save: async () => {} })
  assert.equal(typingHandedOver('project-2', 'notes.md'), null, 'another project’s file of that name does not wait')
  let handedOver = false
  void typingHandedOver('project-1', 'notes.md').then(() => { handedOver = true })
  await other(null)
  await settle()
  assert.equal(handedOver, false, 'another file’s handover ending is not this one’s')
  await end(null)
  await settle()
  assert.equal(handedOver, true)
  assert.equal(typingHandedOver('project-1', 'notes.md'), null)
  assert.equal(unloadAsks(), false)
})
