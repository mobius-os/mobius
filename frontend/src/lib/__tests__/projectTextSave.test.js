import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'

import { openSaves, saveFailure, saveStatus, saveTypedText, takeInNewerText } from '../projectTextSave.js'
import { mergeText } from '../textMerge.js'

const revisionOf = text => createHash('sha256').update(text, 'utf8').digest('hex')
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

// A project file on a server that checks the revision a save replaces, as
// PUT /projects/<id>/file does, and keeps the versions it was handed. Like
// project_mutations, it compares a save with the file through the version the
// typing started from (`opened_revision`): where the save replaced lines the
// file changed since it records a clash, elsewhere it stores the two combined.
// `older`: one that does not recognize a save sent again. Either names each
// save in its changes (`changes`), like every host a project is shared from.
function fakeServer(path, text, { older = false } = {}) {
  const files = { [path]: text }
  const versions = new Map([[revisionOf(text), text]])
  const writes = []
  const clashes = []
  // Each save by its name: one sent again after it landed is answered with
  // what the file holds now, as the project's save route does.
  const landed = new Map()
  const log = { rows: [], pruned: 0 }
  const record = row => log.rows.push({ id: log.rows.length + 1, kind: 'file_saved', ...row })
  const source = {
    async changes(after) {
      const kept = log.rows.filter(row => row.id > Math.max(after, log.pruned))
      return json({ cursor: kept.slice(0, 100).at(-1)?.id ?? after, changes: kept.slice(0, 100), truncated: kept.length > 100 || after < log.pruned })
    },
    async writeFile(target, content, expected, { openedRevision, saveId } = {}) {
      writes.push({ target, content, expected, openedRevision, saveId })
      if (!older && landed.get(saveId) === `${expected} ${content}` && target in files) {
        const now = files[target]
        return json({ ok: true, path: target, revision: revisionOf(now), ...(now === content ? {} : { content: now }) })
      }
      const conflict = { detail: { code: 'file_revision_conflict' } }
      if (!(target in files)) return json(conflict, 409)
      if (revisionOf(files[target]) !== expected) return json(conflict, 409)
      if (openedRevision && !versions.has(openedRevision)) return json({ detail: { code: 'opened_revision_unavailable' } }, 409)
      const current = files[target]
      let stored = content
      if (openedRevision && openedRevision !== revisionOf(current) && content !== current) {
        const merged = mergeText(versions.get(openedRevision), content, current)
        if (merged.clashes.length) clashes.push(target)
        else stored = merged.text
      }
      files[target] = stored
      landed.set(saveId, `${expected} ${content}`)
      record({ path: target, txn_id: saveId })
      versions.set(revisionOf(stored), stored)
      return json({ ok: true, path: target, revision: revisionOf(stored), ...(stored === content ? {} : { content: stored }) })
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
  return { files, versions, writes, clashes, log, record, source }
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
  delete server.source.changes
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
    error => error.choice.content === 'title = "Agent"\n'
      && error.choice.revision === revisionOf('title = "Agent"\n'),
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
const edit = (server, text) => {
  server.files['a.txt'] = text
  server.versions.set(revisionOf(text), text)
  server.record({ path: 'a.txt', txn_id: 'someone-else' })
}
async function loseSave(server, opened, text, lands) {
  loseNext(server, { lands })
  const saves = openSaves()
  const from = { path: 'a.txt', base: opened, baseRevision: revisionOf(opened), typedFrom: { revision: revisionOf(opened), text: opened }, since: server.log.rows.length, saves }
  await assert.rejects(saveTypedText(server.source, { ...from, text }), TypeError)
  assert.equal(saves.unsettled, true, 'the save is kept to settle')
  return Object.assign(next => saveTypedText(server.source, { ...from, text: next }), { saves })
}

for (const arrives of [true, false]) {
  test(`typing over an edit combined into a save without an answer names what was typed on (${arrives ? 'it landed' : 'it did not land'})`, async () => {
    const server = fakeServer('a.txt', 'one\ntwo\n')
    const saves = openSaves()
    let lose = false
    const source = { ...server.source, async writeFile(...args) {
      if (!lose) return server.source.writeFile(...args)
      if (arrives) await server.source.writeFile(...args)
      throw new TypeError('Failed to fetch')
    }, async readFile(path) {
      lose = true // the save after this read, which combines both, is the one lost
      return server.source.readFile(path)
    } }
    const save = text => saveTypedText(source, {
      path: 'a.txt', text, base: 'one\ntwo\n', baseRevision: revisionOf('one\ntwo\n'),
      typedFrom: { revision: revisionOf('one\ntwo\n'), text: 'one\ntwo\n' }, since: 0, saves,
    })
    edit(server, 'one\nTHEIRS\n')
    await assert.rejects(save('ONE\ntwo\n'), TypeError)
    assert.equal(server.files['a.txt'], arrives ? 'ONE\nTHEIRS\n' : 'one\nTHEIRS\n')
    // The editor still shows its own text; the person goes on from there.
    Object.assign(source, server.source)
    await save('ONE\nmine\n')
    assert.equal(server.files['a.txt'], 'ONE\nmine\n')
    assert.deepEqual(server.clashes, ['a.txt'], 'the person whose line it was is told')
  })
}

test('typing on after a save that never landed keeps every line typed, also when the other edit was undone', async () => {
  const base = 'one\ntwo\nthree\n'
  const server = fakeServer('a.txt', base)
  const saves = openSaves()
  const source = { ...server.source }
  const save = text => saveTypedText(source, {
    path: 'a.txt', text, base, baseRevision: revisionOf(base), typedFrom: { revision: revisionOf(base), text: base }, since: 0, saves,
  })
  edit(server, 'one\nTHEIRS\nthree\n')
  // The save that combines both is lost on its way.
  source.readFile = path => {
    source.writeFile = async () => { throw new TypeError('Failed to fetch') }
    return server.source.readFile(path)
  }
  await assert.rejects(save('ONE\ntwo\nthree\nmy new line\n'), TypeError)
  Object.assign(source, server.source)
  edit(server, base)
  const { saved } = await save('ONE\nmine\nthree\nmy new line\n')
  assert.equal(saved, 'ONE\nmine\nthree\nmy new line\n')
  assert.equal(server.files['a.txt'], saved)
})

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

const hosts = [['a current host', false], ['a host that would save it twice', true]]
for (const [host, older] of hosts) {
  test(`${host}: what the changes say settles a lost answer, whatever the file holds since`, async () => {
    const lost = async (opened, text, lands = true) => {
      const server = fakeServer('a.txt', opened, { older })
      return [server, await loseSave(server, opened, text, lands)]
    }
    // Undone since: the file holds exactly what the save replaced.
    const [undone, again] = await lost('one\n', 'mine\n')
    edit(undone, 'one\n')
    assert.equal((await again('mine\n')).saved, 'one\n')
    assert.equal(undone.files['a.txt'], 'one\n')
    assert.equal(undone.writes.length, 1, 'nothing is sent again')
    // Undone, and another line edited.
    const [both, retry] = await lost('one\ntwo\nthree\n', 'mine\ntwo\nthree\n')
    edit(both, 'one\ntwo\ntheirs\n')
    assert.equal((await retry('mine\ntwo\nthree\n')).saved, 'one\ntwo\ntheirs\n')
    assert.equal(both.files['a.txt'], 'one\ntwo\ntheirs\n')
    // Typed on, on the same line, beside someone's edit of another one.
    const [typed, on] = await lost('one\ntwo\nthree\n', 'mine\ntwo\nthree\n')
    edit(typed, 'mine\ntwo\ntheirs\n')
    assert.equal((await on('mine, longer\ntwo\nthree\n')).saved, 'mine, longer\ntwo\ntheirs\n')
    assert.deepEqual(typed.clashes, [])
    // It never landed: saved now, beside what others did elsewhere.
    const [never, send] = await lost('one\n', 'mine\n', false)
    never.record({ path: 'b.txt', txn_id: 'someone-else' })
    assert.equal((await send('mine\n')).saved, 'mine\n')
    assert.equal(never.files['a.txt'], 'mine\n')
  })
}

test('changes that no longer reach back to the save leave a choice, never a second write', async () => {
  for (const now of ['one\n', 'theirs\n']) {
    const server = fakeServer('a.txt', 'one\n')
    const again = await loseSave(server, 'one\n', 'mine\n', true)
    edit(server, now)
    server.log.pruned = server.log.rows.length
    const cause = await again('mine\n').then(() => null, error => error)
    assert.deepEqual(cause?.choice, { content: now, revision: revisionOf(now), unsure: true })
    assert.equal(server.files['a.txt'], now)
    assert.equal(server.writes.length, 1)
  }
  // The file holds the save itself: nothing to choose, and typing goes on.
  const server = fakeServer('a.txt', 'one\n')
  const again = await loseSave(server, 'one\n', 'mine\n', true)
  server.log.pruned = server.log.rows.length
  assert.equal((await again('mine, longer\n')).saved, 'mine, longer\n')
})

test('a save is found many changes back, and at the name its file has now', async () => {
  const server = fakeServer('a.txt', 'one\n')
  const again = await loseSave(server, 'one\n', 'mine\n', true)
  for (let n = 0; n < 250; n += 1) server.record({ path: 'b.txt', txn_id: `other-${n}` })
  edit(server, 'one\n')
  assert.equal((await again('mine\n')).saved, 'one\n')
  server.record({ kind: 'path_moved', prior_path: 'a.txt', path: 'docs/a.txt' })
  const moved = await again('mine\n').then(() => null, error => error)
  assert.deepEqual([moved?.code, moved?.movedTo], ['file_moved', 'docs/a.txt'])
  assert.equal(again.saves.unsettled, true)
})

test('typing never goes into another file that took over the name', async () => {
  const other = { txn_id: 'someone-else' }
  // What became of the file typed in, and of its name, while no answer came.
  // The other file holds the same text, so its revision says nothing.
  const takeovers = {
    renamed: server => {
      server.files['b.txt'] = server.files['a.txt']
      server.record({ kind: 'path_moved', prior_path: 'a.txt', path: 'b.txt', ...other })
    },
    deleted: server => server.record({ kind: 'path_deleted', path: 'a.txt', ...other }),
  }
  const lose = async (happened, lands, text = 'one\n') => {
    const server = fakeServer('a.txt', 'one\n')
    const again = await loseSave(server, 'one\n', 'mine\n', lands)
    takeovers[happened](server)
    server.files['a.txt'] = text
    server.record({ path: 'a.txt', ...other })
    return [server, () => again('mine\n').then(() => null, error => error)]
  }
  for (const [happened, lands] of [['renamed', false], ['deleted', false], ['deleted', true]]) {
    const [server, retry] = await lose(happened, lands)
    assert.deepEqual((await retry())?.choice, { content: 'one\n', revision: revisionOf('one\n'), replaced: true }, `${happened}, ${lands}`)
    assert.equal(server.files['a.txt'], 'one\n', 'the other file is as it was')
    assert.equal(server.writes.length, Number(lands), 'nothing is sent again')
    delete server.files['a.txt']
    assert.deepEqual((await retry())?.choice, { deleted: true })
  }
  // The save's own change says which file it landed in: that one is followed.
  const [, retry] = await lose('renamed', true)
  assert.equal((await retry())?.movedTo, 'b.txt')
})

test('a file ends with the folder it was deleted in, and another folder can take its name', async () => {
  const typing = async lands => {
    const server = fakeServer('docs/a.txt', 'one\n')
    loseNext(server, { lands })
    const from = { path: 'docs/a.txt', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null, since: 0, text: 'mine\n', saves: openSaves() }
    await assert.rejects(saveTypedText(server.source, from), TypeError)
    return [server, () => saveTypedText(server.source, from).then(() => null, error => error)]
  }
  for (const lands of [true, false]) {
    const [server, retry] = await typing(lands)
    server.record({ kind: 'path_deleted', path: 'docs' })
    server.files['new/a.txt'] = 'one\n'
    server.record({ path: 'new/a.txt' })
    server.record({ kind: 'path_moved', prior_path: 'new', path: 'docs' })
    server.files['docs/a.txt'] = 'one\n'
    assert.equal((await retry())?.choice?.replaced, true)
    assert.equal(server.files['docs/a.txt'], 'one\n')
    assert.equal(server.writes.length, Number(lands))
  }
  // Its folder renamed and back again: still the same file.
  const [server, retry] = await typing(false)
  server.record({ kind: 'path_moved', prior_path: 'docs', path: 'old' })
  server.record({ kind: 'path_moved', prior_path: 'old', path: 'docs' })
  assert.equal(await retry(), null)
  assert.equal(server.files['docs/a.txt'], 'mine\n')
})

test('a rename from before the save is of another file: the save stays where it landed', async () => {
  // a.txt was renamed and a new a.txt made before this page heard of either.
  const reused = async (lands, { pruned = false } = {}) => {
    const server = fakeServer('a.txt', 'one\n')
    const since = server.log.rows.length
    server.files['b.txt'] = 'the first file\n'
    server.record({ kind: 'path_moved', prior_path: 'a.txt', path: 'b.txt', txn_id: 'someone-else' })
    server.record({ path: 'a.txt', txn_id: 'someone-else' })
    const from = { path: 'a.txt', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null, since, saves: openSaves() }
    loseNext(server, { lands })
    await assert.rejects(saveTypedText(server.source, { ...from, text: 'mine\n' }), TypeError)
    if (pruned) server.log.pruned = 1
    return [server, text => saveTypedText(server.source, { ...from, text })]
  }
  const [server, again] = await reused(true)
  assert.equal((await again('mine, longer\n')).saved, 'mine, longer\n')
  assert.deepEqual(server.files, { 'a.txt': 'mine, longer\n', 'b.txt': 'the first file\n' })
  // Found, although the log starts after the page last heard of it.
  const [landed, on] = await reused(true, { pruned: true })
  landed.record({ kind: 'path_moved', prior_path: 'a.txt', path: 'c.txt', txn_id: 'someone-else' })
  const moved = await on('mine\n').then(() => null, error => error)
  assert.equal(moved?.movedTo, 'c.txt', 'a rename after the save is followed')
  // It never landed: which file the typing started in is a choice, never a guess.
  for (const pruned of [false, true]) {
    const [lost, retry] = await reused(false, { pruned })
    const cause = await retry('mine\n').then(() => null, error => error)
    assert.equal(pruned ? cause?.choice?.unsure : cause?.choice?.replaced, true)
    assert.deepEqual(lost.files, { 'a.txt': 'one\n', 'b.txt': 'the first file\n' })
  }
})

test('a connection lost while settling keeps the save to settle; a refusal says its own reason', async () => {
  const server = fakeServer('a.txt', 'one\n')
  const again = await loseSave(server, 'one\n', 'mine\n', true)
  const { changes, readFile } = server.source
  for (const method of ['changes', 'readFile']) {
    server.source[method] = async () => { throw new TypeError('Failed to fetch') }
    const cut = await again('mine\n').then(() => null, error => error)
    assert.deepEqual(again.saves.all().map(save => [save.id, save.lost]), [[server.writes[0].saveId, true]])
    assert.equal(saveFailure(cut, true).offline, true)
    Object.assign(server.source, { changes, readFile })
  }
  server.source.changes = async () => json({ detail: 'Your access ended.' }, 403)
  const refused = await again('mine\n').then(() => null, error => error)
  assert.equal(again.saves.unsettled, true)
  assert.deepEqual(saveFailure(refused, true), { message: 'Your access ended.', offline: false })
})

test('a file that is no longer text is a choice, never written over', async () => {
  const binary = server => {
    server.source.readFile = async () => new Response(new Uint8Array([0xff, 0xfe]), { headers: { 'content-type': 'application/octet-stream' } })
    server.files['a.txt'] = 'the binary bytes'
  }
  const landed = fakeServer('a.txt', 'one\n')
  const again = await loseSave(landed, 'one\n', 'mine\n', true)
  binary(landed)
  await assert.rejects(again('mine, longer\n'), error => error.choice?.notText === true)
  assert.equal(landed.writes.length, 1)
  // Also a .json file that a host serves as it is.
  const asJson = fakeServer('a.txt', 'one\n')
  const retry = await loseSave(asJson, 'one\n', 'mine\n', true)
  asJson.source.readFile = async () => json({ not: 'an answer' })
  await assert.rejects(retry('mine\n'), error => error.choice?.notText === true)
  // An ordinary save finds it too.
  const ordinary = fakeServer('a.txt', 'one\n')
  binary(ordinary)
  const save = { path: 'a.txt', text: 'mine\n', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null }
  await assert.rejects(saveTypedText(ordinary.source, save), error => error.choice?.notText === true)
  // And a server that recognizes the save says so itself.
  ordinary.source.writeFile = async () => json({ ok: true, revision: 'r', not_text: true })
  await assert.rejects(saveTypedText(ordinary.source, save), error => error.choice?.notText === true)
  assert.equal(ordinary.files['a.txt'], 'the binary bytes')
})

test('a second lost answer is settled too, and so is one that breaks off', async () => {
  const server = fakeServer('a.txt', 'one\n')
  const again = await loseSave(server, 'one\n', 'mine\n', false)
  loseNext(server, { lands: true })
  await assert.rejects(again('mine\n'), TypeError)
  assert.deepEqual(again.saves.all().map(save => save.id), [server.writes[0].saveId], 'the same save, not a new one')
  assert.equal((await again('mine\n')).saved, 'mine\n')
  assert.equal(server.writes.length, 1)
  const cut = fakeServer('a.txt', 'one\n')
  const { writeFile } = cut.source
  cut.source.writeFile = async (...args) => { await writeFile(...args); return new Response('{"ok": tr', { status: 200 }) }
  const saves = openSaves()
  const broken = await saveTypedText(cut.source, { path: 'a.txt', text: 'mine\n', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null, saves })
    .then(() => null, error => error)
  assert.equal(saves.unsettled, true)
  assert.equal(saveFailure(broken, true).offline, true)
})

test('settling a lost save for typing a later save has overtaken neither saves nor asks', async () => {
  for (const [lands, removed] of [[true, false], [false, false], [true, true]]) {
    const server = fakeServer('a.txt', 'one\n')
    const from = { path: 'a.txt', base: 'one\n', baseRevision: revisionOf('one\n'), typedFrom: null, since: server.log.rows.length, saves: openSaves() }
    loseNext(server, { lands })
    await assert.rejects(saveTypedText(server.source, { ...from, text: 'mine\n' }), TypeError)
    const writes = server.writes.length
    if (removed) delete server.files['a.txt']
    else server.files['a.txt'] = 'the later typing\n'
    const older = await saveTypedText(server.source, { ...from, text: 'mine, longer\n', overtaken: () => true })
      .then(() => null, error => error)
    assert.equal(older?.code, 'overtaken')
    assert.equal(older.choice, undefined)
    assert.equal(server.writes.length, writes)
    assert.equal(server.files['a.txt'], removed ? undefined : 'the later typing\n')
  }
})

test('of several saves without an answer, the one that landed is gone on from, whatever became of the others', async () => {
  // Leaving a file saves it again while its first save is still on its way.
  // `first`, `second`: how each ends, in the order given.
  const twoSaves = async (first, second, { firstEndsLast }) => {
    const opened = 'one\ntwo\nthree\n'
    const server = fakeServer('a.txt', opened)
    const { writeFile } = server.source
    const saves = openSaves()
    const from = { path: 'a.txt', base: opened, baseRevision: revisionOf(opened), typedFrom: { revision: revisionOf(opened), text: opened }, since: 0, saves }
    const start = async ({ text, lands, answered }) => {
      let end
      const ending = new Promise(resolve => { end = resolve })
      const arrived = new Promise(resolve => {
        server.source.writeFile = async (...args) => {
          const answer = lands && await writeFile(...args)
          resolve()
          await ending
          if (!answered) throw new TypeError('Failed to fetch')
          return answer
        }
      })
      const done = saveTypedText(server.source, { ...from, text }).catch(() => {})
      await arrived
      return () => { end(); return done }
    }
    const ends = [await start(first), await start(second)]
    server.source.writeFile = writeFile
    for (const end of firstEndsLast ? ends.reverse() : ends) await end?.()
    return [server, text => saveTypedText(server.source, { ...from, text }), saves]
  }
  const mine = 'mine\ntwo\nthree\n'
  for (const firstEndsLast of [false, true]) {
    for (const answered of [false, true]) {
      for (const now of ['theirs\ntwo\nthree\n', 'one\ntwo\nthree\n']) {
        const lose = () => twoSaves({ text: mine, lands: true, answered }, { text: mine, lands: false }, { firstEndsLast })
        const [server, again] = await lose()
        edit(server, now)
        assert.equal((await again(mine)).saved, now)
        assert.equal(server.files['a.txt'], now, 'the newer edit, or the undo, stays')
        assert.equal(server.writes.length, 1, 'nothing is sent again')
        // Typed on since: only that is saved.
        const [typedOn, save] = await lose()
        edit(typedOn, now)
        await save('mine\ntwo\nthree, and more\n')
        assert.equal(typedOn.files['a.txt'], now.replace('three', 'three, and more'))
        assert.deepEqual(typedOn.clashes, [])
      }
    }
    // Neither landed: the newest is saved.
    const [server, again] = await twoSaves({ text: mine, lands: false }, { text: 'mine, longer\ntwo\nthree\n', lands: false }, { firstEndsLast })
    assert.equal((await again('mine, longer\ntwo\nthree\n')).saved, 'mine, longer\ntwo\nthree\n')
    assert.equal(server.writes.length, 1)
  }
})

test('a save that runs into an earlier one still on its way goes on from it', async () => {
  const server = fakeServer('a.txt', 'one\ntwo\n')
  const saves = openSaves()
  const from = { path: 'a.txt', base: 'one\ntwo\n', baseRevision: revisionOf('one\ntwo\n'), typedFrom: { revision: revisionOf('one\ntwo\n'), text: 'one\ntwo\n' }, since: 0, saves }
  const { writeFile } = server.source
  let lose
  const landed = new Promise(resolve => {
    server.source.writeFile = async (...args) => {
      await writeFile(...args)
      resolve()
      await new Promise((_, reject) => { lose = () => reject(new TypeError('Failed to fetch')) })
    }
  })
  const first = saveTypedText(server.source, { ...from, text: 'mine\ntwo\n' }).catch(() => {})
  await landed
  server.source.writeFile = writeFile
  edit(server, 'theirs\ntwo\n')
  const result = await saveTypedText(server.source, { ...from, text: 'mine\ntwo, and more\n' })
  assert.equal(result.saved, 'theirs\ntwo, and more\n')
  assert.equal(server.files['a.txt'], result.saved)
  lose()
  await first
  assert.deepEqual(server.clashes, [])
})
