import assert from 'node:assert/strict'
import test from 'node:test'
import {
  channelWaitNote, comparedWith, hasLocalChanges, leftOutNote, localChangesKey, localChangesSummary,
  readLocalChanges, responseError, staleDetailsNote, versionSummary,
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

test('a release name never hides how far behind the chosen channel the code is', () => {
  // Main chosen while the code is still the Stable release: Main has more.
  const atRelease = { ...main, stable_release: stable.stable_release, running: { ...stable.running, behind: 1 } }
  assert.equal(versionSummary(atRelease), 'Main · v0.0.2, 1 change behind')
  assert.equal(versionSummary({ ...atRelease, running: { ...atRelease.running, behind: 0 } }), 'Main · v0.0.2')
})

test('a saved switch whose details were not read again shows only the saved channel', () => {
  const saved = { ...main, channel: 'stable', details_stale: true, waiting: 'no_finished_release',
    running: { ...main.running, behind: 3 } }
  assert.equal(versionSummary(saved), 'Stable')
  assert.equal(channelWaitNote(saved), '')
  assert.equal(staleDetailsNote(saved, false), '')
  assert.equal(staleDetailsNote(saved, true),
    'Saved: Stable. The details for it could not be read yet, so the rest of this section may be out of date.')
  assert.equal(staleDetailsNote(main, true), '')
})

test('a waiting channel says why it offers nothing', () => {
  assert.equal(channelWaitNote(main), '')
  assert.equal(channelWaitNote({ ...stable, waiting: 'installed_not_in_release' }),
    'This Möbius is newer than Stable v0.0.2. It stays as it is and updates when a Stable release includes it.')
  assert.match(channelWaitNote({ ...stable, stable_release: null, waiting: 'no_finished_release' }), /No Stable release is known yet/)
  assert.match(channelWaitNote({ ...stable, waiting: 'release_image_unknown' }), /could not be verified/)
  assert.match(channelWaitNote({ ...main, channel: null, waiting: 'channel_record_unreadable' }), /Choose Main or Stable again/)
})

test('local changes read as changes in files, or none, then the saved sets', () => {
  assert.equal(localChangesSummary(main), 'No local changes')
  assert.equal(localChangesSummary({ ...main, local: local(1, 1) }), '1 local change in 1 file')
  assert.equal(localChangesSummary({ ...main, local: local(3, 5) }), '3 local changes in 5 files')
  // Uncommitted files are one more change: Return saves them as one.
  assert.equal(localChangesSummary({ ...main, local: { ...local(3, 6), uncommitted: true } }), '4 local changes in 6 files')
  assert.equal(localChangesSummary({ ...main, local: local(0, 2) }), '1 local change in 2 files')
  // Changes that cancel out leave the running code equal to the official one.
  assert.equal(localChangesSummary({ ...main, local: local(2, 0) }), 'No local changes')
  assert.equal(localChangesSummary({ ...main, saved: 2 }), 'No local changes · 2 saved')
  assert.equal(localChangesSummary({ ...main, local: local(3, 5), saved: 1 }), '3 local changes in 5 files · 1 saved')
  assert.equal(localChangesSummary({ ...main, local: null }), 'Local changes unknown until Möbius checks for updates')
  assert.equal(localChangesSummary({ ...main, local: null, local_unavailable: 'no_comparison' }), 'Local changes unknown until Möbius checks for updates')
  assert.equal(localChangesSummary({ ...main, local: null, local_unavailable: 'unreadable' }),
    'Local changes could not be read. Check for updates to try again.')
})

test('nested checkouts with no commit are counted apart from the files', () => {
  const nested = (commits, files, left_out) => ({ ...main, local: { ...local(commits, files), left_out } })
  assert.equal(localChangesSummary(nested(0, 0, ['child/'])), '1 folder left out')
  assert.equal(localChangesSummary(nested(2, 3, ['a/', 'b/'])), '2 local changes in 3 files, 2 folders left out')
  assert.equal(localChangesSummary(nested(0, 1, [])), '1 local change in 1 file')
  assert.equal(hasLocalChanges(nested(0, 0, ['child/'])), true)
  assert.equal(hasLocalChanges(nested(0, 0, [])), false)
  assert.equal(hasLocalChanges({ ...main, local: null }), false)
  assert.equal(leftOutNote([]), '')
  assert.equal(leftOutNote(['a/', 'b/']),
    'Left out: a/, b/. Each is a separate Git checkout with no commit yet, so their files cannot be compared.')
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

const changed = () => json(409, { detail: { code: 'version_changed', message: 'Möbius changed since these changes were read.' } })

test('the changes view asks for exactly the summary it shows and keeps the answer with it', async () => {
  const summary = local(1, 1)
  const asked = []
  const shown = { files: [], diff: '' }
  const answer = await readLocalChanges(summary, {
    fetchDiff: async pair => { asked.push(pair); return json(200, shown) },
    readSummary: () => assert.fail('nothing changed'),
  })
  assert.deepEqual(asked, [{ head: summary.head_sha, comparison: sha, tree: summary.tree_sha }])
  assert.deepEqual(answer, { key: localChangesKey(summary), shown })
})

test('code that changed since the summary reads the summary again and gives way to it', async () => {
  const before = local(1, 1)
  const after = { ...before, tree_sha: 'd'.repeat(40) }
  let reads = 0
  const answer = await readLocalChanges(before, {
    fetchDiff: async () => changed(),
    readSummary: async () => { reads += 1; return { ...main, local: after } },
  })
  // The view now shows the new summary and asks for its diff itself.
  assert.equal(reads, 1)
  assert.deepEqual(answer, { key: localChangesKey(before), moved: true })
})

test('a summary that could not be read again is an error with a retry, not a dead end', async () => {
  const before = local(1, 1)
  const failed = await readLocalChanges(before, {
    fetchDiff: async () => changed(),
    readSummary: async () => { throw new Error('platform version fetch failed: 503') },
  })
  assert.deepEqual(failed, { key: localChangesKey(before), error: 'Could not read the local changes again. Try again.', retry: true })
  const offline = await readLocalChanges(before, {
    fetchDiff: async () => changed(),
    readSummary: async () => { throw new TypeError('Failed to fetch') },
  })
  assert.equal(offline.error, 'Couldn’t reach Möbius. Try again.')
  assert.equal(offline.retry, true)
})

test('a retry reads the summary before the diff', async () => {
  const before = local(1, 1)
  const order = []
  const shown = { files: [], diff: '' }
  const same = await readLocalChanges(before, {
    fetchDiff: async () => { order.push('diff'); return json(200, shown) },
    readSummary: async () => { order.push('summary'); return { ...main, local: before } },
    refreshFirst: true,
  })
  assert.deepEqual(order, ['summary', 'diff'])
  assert.deepEqual(same, { key: localChangesKey(before), shown })
  const moved = await readLocalChanges(before, {
    fetchDiff: () => assert.fail('the new summary asks for its own diff'),
    readSummary: async () => ({ ...main, local: { ...before, head_sha: 'e'.repeat(40) } }),
    refreshFirst: true,
  })
  assert.deepEqual(moved, { key: localChangesKey(before), moved: true })
})

test('code that keeps changing stops at an error with a retry instead of looping', async () => {
  const before = local(1, 1)
  let reads = 0
  const options = { fetchDiff: async () => changed(), readSummary: async () => { reads += 1; return { ...main, local: before } } }
  // The summary read again is the same one, and the diff is refused again.
  const again = await readLocalChanges(before, options)
  assert.equal(reads, 1)
  assert.deepEqual(again, { key: localChangesKey(before), error: 'Möbius changed again while its changes were read. Try again.', retry: true })
  // After one automatic read already moved the view on, the next refusal waits for the owner.
  const spent = await readLocalChanges(before, { ...options, refreshOnChange: false })
  assert.equal(reads, 1)
  assert.equal(spent.retry, true)
})

test('other failures are errors with a retry', async () => {
  for (const failure of [json(503, { detail: { code: 'platform_version_unavailable', message: 'Try again.' } }), new Response('oops', { status: 500 })]) {
    const other = await readLocalChanges(local(1, 1), { fetchDiff: async () => failure, readSummary: () => assert.fail('no change') })
    assert.ok(other.error)
    assert.equal(other.retry, true)
  }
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
