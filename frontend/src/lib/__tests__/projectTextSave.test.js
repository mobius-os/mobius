import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'

import { saveTypedText } from '../projectTextSave.js'

const revisionOf = text => createHash('sha256').update(text, 'utf8').digest('hex')
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

// A project file on a server that checks the revision a save replaces, as
// PUT /projects/<id>/file does, and keeps the versions it was handed.
function fakeServer(path, text) {
  const files = { [path]: text }
  const versions = new Set([revisionOf(text)])
  const writes = []
  const source = {
    async writeFile(target, content, expected, { openedRevision } = {}) {
      writes.push({ target, content, expected, openedRevision })
      if (!(target in files)) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      if (revisionOf(files[target]) !== expected) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      if (openedRevision && !versions.has(openedRevision)) return json({ detail: { code: 'opened_revision_unavailable' } }, 409)
      files[target] = content
      versions.add(revisionOf(content))
      return json({ ok: true, path: target, revision: revisionOf(content) })
    },
    async readFile(target) {
      if (!(target in files)) return json({ detail: 'Not found' }, 404)
      return json({ content: files[target], revision: revisionOf(files[target]) })
    },
    async keepVersion(revision, content) {
      assert.equal(revisionOf(content), revision)
      versions.add(revision)
      return new Response(null, { status: 204 })
    },
  }
  return { files, versions, writes, source }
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
  // The retry still names what the typing started from, so the server can
  // check the combination against it.
  assert.equal(server.writes.at(-1).openedRevision, typedFrom.revision)
  assert.equal(server.writes.at(-1).expected, revisionOf('ONE\ntwo\nthree\n'))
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
  server.versions.add(revisionOf('one\n'))
  const typedFrom = { revision: revisionOf('zero\n'), text: 'zero\n' }
  await saveTypedText(server.source, { path: 'a.txt', text: 'one!\n', base: opened, baseRevision: revisionOf(opened), typedFrom })
  assert.ok(server.versions.has(typedFrom.revision))
  assert.equal(server.files['a.txt'], 'one!\n')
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
