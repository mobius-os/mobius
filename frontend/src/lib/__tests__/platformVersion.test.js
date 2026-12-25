import assert from 'node:assert/strict'
import test from 'node:test'
import { channelSavedNote, channelWaitNote, responseError, runningRelease, staleDetailsNote } from '../platformVersion.js'

const sha = 'a'.repeat(40)
const main = { channel: 'main', stable_available: true, waiting: null, stable_release: null,
  running: { sha, committed_at: null, version: null, behind: 0 }, local: null }
const stable = { ...main, channel: 'stable', stable_release: { sha, version: 'v0.0.2' },
  running: { sha, committed_at: null, version: 'v0.0.2', behind: 0 } }

test('the Version row names the release the running code is, when it is one', () => {
  assert.equal(runningRelease(null), '')
  assert.equal(runningRelease(main), '')
  assert.equal(runningRelease(stable), 'v0.0.2')
})

test('a saved switch says when it takes effect', () => {
  assert.equal(channelSavedNote('main'), 'Saved. The next update follows Latest.')
})

test('a saved switch whose details were not read again claims nothing about them', () => {
  const saved = { ...stable, details_stale: true, waiting: 'no_finished_release' }
  assert.equal(runningRelease(saved), '')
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
  // The same state before the first check and after one that found nothing.
  assert.equal(channelWaitNote({ ...stable, stable_release: null, waiting: 'no_finished_release' }),
    'Check for updates to find the newest Stable release, or choose Latest to get every change.')
  assert.match(channelWaitNote({ ...stable, waiting: 'release_image_unknown' }), /could not be verified/)
  assert.match(channelWaitNote({ ...main, channel: null, waiting: 'channel_record_unreadable' }), /Choose Latest or Stable again/)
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
