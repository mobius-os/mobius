import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'

import { saveFailure, saveStatus, saveTypedText, takeInNewerText } from '../projectTextSave.js'
import { mergeText } from '../textMerge.js'

const revisionOf = text => createHash('sha256').update(text, 'utf8').digest('hex')
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

// A project file on a server that checks the revision a save replaces, as
// PUT /projects/<id>/file does, and keeps the versions it was handed. Like
// project_mutations, it compares a save with the file through the version the
// typing started from (`opened_revision`) and records a clash where the save
// replaced lines the file changed since.
// `older`: one that does not recognize a save sent again.
function fakeServer(path, text, { older = false } = {}) {
  const files = { [path]: text }
  const versions = new Map([[revisionOf(text), text]])
  const writes = []
  const clashes = []
  // Each save by its name: one sent again after it landed is answered with
  // what the file holds now, as the project's save route does.
  const landed = new Map()
  const source = {
    async writeFile(target, content, expected, { openedRevision, saveId } = {}) {
      writes.push({ target, content, expected, openedRevision, saveId })
      if (!older && landed.get(saveId) === `${expected} ${content}` && target in files) {
        const now = files[target]
        return json({ ok: true, path: target, revision: revisionOf(now), ...(now === content ? {} : { content: now }) })
      }
      const conflict = { detail: { code: 'file_revision_conflict', ...(older ? {} : { landed: false }) } }
      if (!(target in files)) return json(conflict, 409)
      if (revisionOf(files[target]) !== expected) return json(conflict, 409)
      if (openedRevision && !versions.has(openedRevision)) return json({ detail: { code: 'opened_revision_unavailable' } }, 409)
      const current = files[target]
      if (openedRevision && openedRevision !== revisionOf(current) && content !== current) {
        if (mergeText(versions.get(openedRevision), content, current).clashes.length) clashes.push(target)
      }
      files[target] = content
      landed.set(saveId, `${expected} ${content}`)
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

test('a save that got no answer says so in plain words, never "Failed to fetch"', () => {
  const offline = saveFailure(new TypeError('Failed to fetch'), false)
  assert.deepEqual(offline, { message: 'You’re offline, so this isn’t saved yet.', offline: true })
  const away = saveFailure(new TypeError('Failed to fetch'), true)
  assert.equal(away.offline, true)
  assert.doesNotMatch(away.message, /fetch/i)
  // The project's host is away while this Möbius is not: it says which.
  const host = 'Couldn’t reach @ana’s Möbius. Try again soon.'
  assert.deepEqual(saveFailure(Object.assign(new Error(host), { status: 502, detail: host }), true), { message: host, offline: true })
  // A proxy's bare 502 has no words of its own.
  assert.equal(saveFailure(Object.assign(new Error('File save failed: (502)'), { status: 502 }), true).message, away.message)
  // A refusal from Möbius keeps its own reason and is not retried by itself.
  const refused = Object.assign(new Error('This file is too large.'), { status: 413, detail: 'This file is too large.' })
  assert.deepEqual(saveFailure(refused, true), { message: 'This file is too large.', offline: false })
  assert.equal(saveFailure(refused, false).offline, false)
})

// Loses the answer to the next save: it lands, or never arrives.
function loseNext(server, { lands }) {
  const { writeFile } = server.source
  server.source.writeFile = async (...args) => {
    server.source.writeFile = writeFile
    if (lands) await writeFile(...args)
    throw new TypeError('Failed to fetch')
  }
}
const edit = (server, text) => { server.files['a.txt'] = text; server.versions.set(revisionOf(text), text) }
async function loseSave(server, opened, text, lands) {
  loseNext(server, { lands })
  const from = { path: 'a.txt', base: opened, baseRevision: revisionOf(opened), typedFrom: { revision: revisionOf(opened), text: opened } }
  const cause = await saveTypedText(server.source, { ...from, text }).then(() => null, error => error)
  assert.ok(cause?.unanswered, 'the save is handed back to settle')
  return next => saveTypedText(server.source, { ...from, text: next, unanswered: cause.unanswered })
}

test('a save that landed without an answer never replaces a newer edit of its lines', async () => {
  const server = fakeServer('a.txt', 'one\n')
  const again = await loseSave(server, 'one\n', 'mine\n', true)
  edit(server, 'theirs\n')
  assert.deepEqual(await again('mine\n'), { saved: 'theirs\n', revision: revisionOf('theirs\n') })
  assert.equal(server.files['a.txt'], 'theirs\n')
  assert.deepEqual(server.clashes, [])
})

test('typing added since goes on from the newer edit', async () => {
  const server = fakeServer('a.txt', 'one\ntwo\nthree\n')
  const again = await loseSave(server, 'one\ntwo\nthree\n', 'mine\ntwo\nthree\n', true)
  edit(server, 'theirs\ntwo\nthree\n')
  const result = await again('mine\ntwo\nthree, and more\n')
  assert.equal(result.saved, 'theirs\ntwo\nthree, and more\n')
  assert.equal(server.files['a.txt'], result.saved)
  assert.deepEqual(server.clashes, [])
})

test('a save that never arrived is an ordinary save the next time', async () => {
  const server = fakeServer('a.txt', 'one\ntwo\nthree\n')
  const again = await loseSave(server, 'one\ntwo\nthree\n', 'mine\ntwo\nthree\n', false)
  edit(server, 'one\ntwo\ntheirs\n')
  assert.equal((await again('mine\ntwo\nthree\n')).saved, 'mine\ntwo\ntheirs\n')
  const untouched = fakeServer('a.txt', 'one\n')
  const retry = await loseSave(untouched, 'one\n', 'mine\n', false)
  assert.equal((await retry('mine, longer\n')).saved, 'mine, longer\n')
  assert.equal(untouched.files['a.txt'], 'mine, longer\n')
})

test('a host that cannot say whether the save landed: an edit of the same lines is a choice, never replaced', async () => {
  const older = text => fakeServer('a.txt', text, { older: true })
  const server = older('one\n')
  const again = await loseSave(server, 'one\n', 'mine\n', true)
  edit(server, 'theirs\n')
  const cause = await again('mine\n').then(() => null, error => error)
  assert.equal(cause?.code, 'file_changed')
  assert.deepEqual(cause.latest, { content: 'theirs\n', revision: revisionOf('theirs\n') })
  assert.equal(server.files['a.txt'], 'theirs\n')
  // Also when the connection goes again before the file could be read.
  const { readFile } = server.source
  server.source.readFile = async () => { throw new TypeError('Failed to fetch') }
  const cut = await again('mine\n').then(() => null, error => error)
  assert.ok(cut?.unanswered)
  server.source.readFile = readFile
  const settled = saveTypedText(server.source, { path: 'a.txt', text: 'mine\n', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null, unanswered: cut.unanswered })
  await assert.rejects(settled, { code: 'file_changed' })
  // Nobody else edited: typing on after it needs no choice.
  const alone = older('one\n')
  assert.equal((await (await loseSave(alone, 'one\n', 'mine\n', true))('mine, longer\n')).saved, 'mine, longer\n')
  // Edits of other lines combine as ever.
  const apart = older('one\ntwo\nthree\n')
  const retry = await loseSave(apart, 'one\ntwo\nthree\n', 'mine\ntwo\nthree\n', true)
  edit(apart, 'mine\ntwo\ntheirs\n')
  assert.equal((await retry('mine\ntwo\nthree\n')).saved, 'mine\ntwo\ntheirs\n')
})

test('a second lost answer is settled too, and so is one that breaks off', async () => {
  const server = fakeServer('a.txt', 'one\n')
  const again = await loseSave(server, 'one\n', 'mine\n', true)
  loseNext(server, { lands: true })
  const cause = await again('mine\n').then(() => null, error => error)
  assert.equal(cause.unanswered.id, server.writes[0].saveId, 'the same save, not a new one')
  const cut = fakeServer('a.txt', 'one\n')
  const { writeFile } = cut.source
  cut.source.writeFile = async (...args) => { await writeFile(...args); return new Response('{"ok": tr', { status: 200 }) }
  const broken = await saveTypedText(cut.source, { path: 'a.txt', text: 'mine\n', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null })
    .then(() => null, error => error)
  assert.ok(broken.unanswered)
  assert.equal(saveFailure(broken, true).offline, true)
})
