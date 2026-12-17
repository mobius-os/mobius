import assert from 'node:assert/strict'
import test from 'node:test'
import {
  channelWaitNote, comparedWith, localChangesKey, localChangesSummary, readLocalChanges,
  responseError, versionSummary,
} from '../platformVersion.js'

const sha = 'a'.repeat(40)
const local = (commits, files) => ({ head_sha: 'b'.repeat(40), comparison_sha: sha, tree_sha: 'c'.repeat(40),
  commits, files, insertions: 1, deletions: 0 })
const main = { channel: 'main', stable_available: true, waiting: null, stable_release: null,
  running: { sha, committed_at: null, version: null, behind: 0 }, local: local(0, 0) }
const stable = { ...main, channel: 'stable', stable_release: { sha, version: 'v0.0.2' },
  running: { sha, committed_at: null, version: 'v0.0.2', behind: 0 } }

test('the Version row names the channel and where the running code stands on it', () => {
  assert.equal(versionSummary(null), '')
  assert.equal(versionSummary(main), 'Main')
  assert.equal(versionSummary({ ...main, running: { ...main.running, behind: 1 } }), 'Main · 1 change behind')
  assert.equal(versionSummary({ ...main, running: { ...main.running, behind: 4 } }), 'Main · 4 changes behind')
  assert.equal(versionSummary(stable), 'Stable · v0.0.2')
  const newer = { ...stable, waiting: 'installed_not_in_release', running: { sha: 'c'.repeat(40), version: null, behind: null } }
  assert.equal(versionSummary(newer), 'Stable · newer than v0.0.2')
  assert.equal(versionSummary({ ...main, channel: null }), 'Not set')
})

test('a waiting channel says why it offers nothing', () => {
  assert.equal(channelWaitNote(main), '')
  assert.equal(channelWaitNote({ ...stable, waiting: 'installed_not_in_release' }),
    'This Möbius is newer than Stable v0.0.2. It stays as it is and updates when a Stable release includes it.')
  assert.match(channelWaitNote({ ...stable, stable_release: null, waiting: 'no_finished_release' }), /No Stable release is known yet/)
  assert.match(channelWaitNote({ ...stable, waiting: 'release_image_unknown' }), /could not be verified/)
  assert.match(channelWaitNote({ ...main, channel: null, waiting: 'channel_record_unreadable' }), /Choose Main or Stable again/)
})

test('local changes read as changes in files, or none', () => {
  assert.equal(localChangesSummary(main), 'None')
  assert.equal(localChangesSummary({ ...main, local: local(1, 1) }), '1 change in 1 file')
  assert.equal(localChangesSummary({ ...main, local: local(3, 5) }), '3 changes in 5 files')
  assert.equal(localChangesSummary({ ...main, local: local(0, 2) }), 'Edits in 2 files')
  // Changes that cancel out leave the running code equal to the official one.
  assert.equal(localChangesSummary({ ...main, local: local(2, 0) }), 'None')
  assert.equal(localChangesSummary({ ...main, local: null }), 'Unknown until Möbius checks for updates')
})

test('the changes view says what it compares with', () => {
  assert.equal(comparedWith({ ...stable, local: local(1, 1) }),
    'How the code this Möbius runs differs from Stable v0.0.2, the release it is based on. Viewing it changes nothing.')
  assert.equal(comparedWith({ ...main, local: local(1, 1) }),
    'How the code this Möbius runs differs from aaaaaaa, the official version it is based on. Viewing it changes nothing.')
})

test('a refused switch shows the server’s reason', async () => {
  const refused = new Response(JSON.stringify({ detail: {
    code: 'channel_switch_update_in_progress',
    message: 'An update is in progress. Finish or cancel it before changing the release channel.',
  } }), { status: 409, headers: { 'Content-Type': 'application/json' } })
  assert.equal(await responseError(refused, 'fallback'),
    'An update is in progress. Finish or cancel it before changing the release channel.')
  assert.equal(await responseError(new Response('oops', { status: 500 }), 'fallback'), 'fallback')
})

const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

test('the changes view asks for exactly the summary it shows and keeps the answer with it', async () => {
  const summary = local(1, 1)
  const asked = []
  const shown = { files: [], diff: '' }
  const answer = await readLocalChanges(summary, {
    fetchDiff: async pair => { asked.push(pair); return json(200, shown) },
    onVersionChanged: () => assert.fail('nothing changed'),
  })
  assert.deepEqual(asked, [{ head: summary.head_sha, comparison: sha, tree: summary.tree_sha }])
  assert.deepEqual(answer, { key: localChangesKey(summary), shown })
})

test('code that changed since the summary asks for a new summary and says so', async () => {
  let refreshed = 0
  const answer = await readLocalChanges(local(1, 1), {
    fetchDiff: async () => json(409, { detail: { code: 'version_changed', message: 'Möbius changed since this was shown.' } }),
    onVersionChanged: () => { refreshed += 1 },
  })
  assert.equal(refreshed, 1)
  assert.deepEqual(answer, { key: localChangesKey(local(1, 1)), error: 'Möbius changed since this was shown.' })
  for (const failure of [json(503, { detail: { code: 'platform_version_unavailable', message: 'Try again.' } }), new Response('oops', { status: 500 })]) {
    const other = await readLocalChanges(local(1, 1), { fetchDiff: async () => failure, onVersionChanged: () => { refreshed += 1 } })
    assert.ok(other.error)
  }
  assert.equal(refreshed, 1)
  const offline = await readLocalChanges(local(1, 1), { fetchDiff: async () => { throw new TypeError('Failed to fetch') } })
  assert.equal(offline.error, 'Couldn’t reach Möbius. Try again.')
})

test('an answer for an earlier summary never stands in for a newer one', () => {
  // The view shows an answer only when its key matches the summary on
  // screen, so an old patch or error cannot cover a refreshed summary, even
  // when only uncommitted files changed.
  const before = local(1, 1)
  assert.equal(localChangesKey(before), localChangesKey({ ...before }))
  assert.notEqual(localChangesKey(before), localChangesKey({ ...before, tree_sha: 'd'.repeat(40) }))
  assert.notEqual(localChangesKey(before), localChangesKey({ ...before, head_sha: 'e'.repeat(40) }))
  assert.notEqual(localChangesKey(before), localChangesKey({ ...before, comparison_sha: 'f'.repeat(40) }))
})
