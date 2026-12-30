import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

import { blocksAttachmentSubmission, chatAttachmentPayload } from '../chatAttachmentPayload.js'
import { hasSendablePayload, queueAwaitsOwnerSend, turnRunsOrWaits } from '../composerSubmission.js'

test('plain text remains sendable without an attachment', () => {
  assert.equal(hasSendablePayload('hello', []), true)
})

test('a completed attachment is sendable without text', () => {
  assert.equal(hasSendablePayload('', [{
    name: 'photo.png',
    status: 'done',
  }]), true)
})

test('queued attachment metadata is sendable without a live upload status', () => {
  assert.equal(hasSendablePayload('   ', [{
    name: 'notes.pdf',
    mime_type: 'application/pdf',
  }]), true)
})

test('uploading, failed, and malformed attachment-only drafts are not sendable', () => {
  assert.equal(hasSendablePayload('', [{ name: 'photo.png', status: 'uploading' }]), false)
  assert.equal(hasSendablePayload('', [{ name: 'photo.png', status: 'error' }]), false)
  assert.equal(hasSendablePayload('', [{ status: 'done' }]), false)
})

test('an empty draft remains unsendable', () => {
  assert.equal(hasSendablePayload(' \n ', []), false)
})

test('sendability is decided before submit-time UI and scroll side effects', () => {
  const source = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
  const start = source.indexOf('const doSend = useCallback')
  const end = source.indexOf('\n  }, [', start)
  const doSend = source.slice(start, end)

  const validation = doSend.indexOf('if (!hasSendablePayload(text, attachments) && !stagesFiles) return')
  assert.ok(validation >= 0)
  for (const sideEffect of [
    'setSendFailure(null)',
    'stopVoiceRef.current?.()',
    'captureSendIntent({',
    'freezeQueuedSubmission()',
    'inputRef.current?.blur()',
  ]) {
    assert.ok(
      validation < doSend.indexOf(sideEffect),
      `payload validation must precede ${sideEffect}`,
    )
  }
})

test('failed recovery records the exact content passed by both send paths', () => {
  const source = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
  const start = source.indexOf('const doSend = useCallback')
  const end = source.indexOf('\n  }, [', start)
  const doSend = source.slice(start, end)
  const queueSend = doSend.indexOf('queueRequest = sendAfterSettingsSaved(\n          text,')
  const queueRecovery = doSend.indexOf('transportContent: text,', queueSend)
  const contextSend = doSend.indexOf('const result = await sendAfterSettingsSaved(\n        sendText,')
  const contextRecovery = doSend.indexOf('transportContent: sendText,', contextSend)

  assert.ok(queueSend >= 0 && queueRecovery > queueSend && queueRecovery < contextSend,
    'queued/raw recovery must record the raw content passed to transport')
  assert.ok(contextSend >= 0 && contextRecovery > contextSend,
    'fresh/context recovery must record the augmented content passed to transport')
})

test('a fresh send lands its pin once, at submit, not again on acknowledgement', () => {
  const source = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
  const start = source.indexOf('const doSend = useCallback')
  const end = source.indexOf('\n  }, [', start)
  const doSend = source.slice(start, end)
  const fresh = doSend.slice(doSend.indexOf('// FRESH SEND PATH'))
  const transport = fresh.indexOf('await sendAfterSettingsSaved(')
  const landings = [...fresh.matchAll(/landSentMessage\(cid, \{ intent: freshPinIntent \}\)/g)]
    .map(match => match.index)

  // A later commit of the same intent would replace a newer reader follow
  // (a no-scroll tail swipe) or the filled-reservation handoff with the pin.
  assert.equal(landings.length, 1, 'the fresh path commits its send intent exactly once')
  assert.ok(transport > 0 && landings[0] < transport,
    'the single landing happens at submit, before the POST is acknowledged')
})

test('a queue a Stop held waits for the owner\'s send only while no turn runs', () => {
  const held = [{ cid: 'a', content: 'first', held: true }, { cid: 'b', content: 'second', held: true }]
  assert.equal(queueAwaitsOwnerSend({ turnActive: false, pendingMessages: held }), true)
  assert.equal(queueAwaitsOwnerSend({ turnActive: true, pendingMessages: held }), false,
    'during a turn nothing can start the held rows, so no send is offered')
  assert.equal(queueAwaitsOwnerSend({ turnActive: false, pendingMessages: [{ cid: 'a' }] }), false,
    'an ordinary queue keeps its Stop')
  assert.equal(queueAwaitsOwnerSend({ turnActive: false, pendingMessages: [] }), false)
})

test('a turn is under way while one runs or the queue is about to start one, never for rows waiting on the owner', () => {
  const underway = (turnActive, ...pendingMessages) => turnRunsOrWaits({ turnActive, pendingMessages })
  assert.equal(underway(true), true)
  assert.equal(underway(false), false)
  assert.equal(underway(false, { cid: 'a' }), true, 'a queued message')
  assert.equal(underway(false, { cid: 'a', held: true }), false, 'held by a Stop')
  assert.equal(underway(false, { cid: 'a', recoveryAvailable: true }), false, 'rejected, kept for the owner')
  assert.equal(underway(false, { cid: 'a', recoveryAvailable: true }, { cid: 'b' }), true)
  const paused = turnActive => turnRunsOrWaits({ turnActive, pendingMessages: [{ cid: 'a' }], limitPaused: true })
  assert.equal(paused(false), false, 'queued until a provider limit resets')
  assert.equal(paused(true), true, 'the turn that resumes it')
})



test('an image in the browser is sendable on its own and is not serialized as an uploaded reference', () => {
  const blob = new Blob(['image'], { type: 'image/png' })
  const chips = [{ name: 'photo.png', status: 'deferred', sourceFile: blob }]
  assert.equal(hasSendablePayload('', chips), true)
  assert.equal(blocksAttachmentSubmission(chips), false)
  assert.deepEqual(chatAttachmentPayload(chips), { attachments: [], files: [{ name: 'photo.png', blob }] })
  assert.equal(blocksAttachmentSubmission([...chips, { name: 'failed.png', status: 'error' }]), true)
})
