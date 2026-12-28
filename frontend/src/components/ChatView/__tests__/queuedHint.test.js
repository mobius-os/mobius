import test from 'node:test'
import assert from 'node:assert/strict'

import { queuedHint, queuedHintMatters } from '../queuedHint.js'

test('a live turn says the message sends after it', () => {
  assert.equal(
    queuedHint({ turnActive: true, online: true, restarting: false }),
    'Sends after this turn',
  )
  // turnActive dominates even while offline/restarting — a real turn IS running.
  assert.equal(
    queuedHint({ turnActive: true, online: false, restarting: true }),
    'Sends after this turn',
  )
})

test('no turn while restarting or offline promises delivery on reconnect, not a phantom turn', () => {
  assert.equal(
    queuedHint({ turnActive: false, online: true, restarting: true }),
    'Will send when you reconnect',
  )
  assert.equal(
    queuedHint({ turnActive: false, online: false, restarting: false }),
    'Will send when you reconnect',
  )
})

test('idle + online + no turn is neutral, never the misleading turn copy', () => {
  assert.equal(
    queuedHint({ turnActive: false, online: true, restarting: false }),
    'Queued to send',
  )
})

test('a queue a Stop held waits for the owner, during a turn too', () => {
  assert.equal(queuedHint({ turnActive: false, held: 2, total: 2 }), 'Waiting for you — sends when you send')
  assert.equal(queuedHint({ turnActive: true, held: 2, total: 2 }), 'Waiting for you — sends when you send')
})


test('with held and new rows the caption tells them apart', () => {
  assert.equal(queuedHint({ turnActive: true, held: 1, total: 2 }),
    '1 waiting for you; the rest send after this turn')
  assert.equal(queuedHint({ turnActive: false, held: 1, total: 2 }), '1 waiting for you')
})


test('a shared-browser guest is told the owner sends the held rows', () => {
  assert.equal(queuedHint({ turnActive: false, held: 2, total: 2, sharedGuest: true }),
    'Waiting for the owner to send')
  assert.equal(queuedHint({ turnActive: true, held: 1, total: 2, sharedGuest: true }),
    '1 waiting for the owner; the rest send after this turn')
})


test('only a wait the owner could mistake for stuck must stay on screen', () => {
  assert.equal(queuedHintMatters({ turnActive: true }), false, 'it simply follows the turn')
  assert.equal(queuedHintMatters({ turnActive: true, online: false }), false)
  assert.equal(queuedHintMatters({ turnActive: false }), false, 'about to send')
  assert.equal(queuedHintMatters({ turnActive: false, online: false }), true)
  assert.equal(queuedHintMatters({ turnActive: false, restarting: true }), true)
  assert.equal(queuedHintMatters({ turnActive: true, held: 1 }), true)
})
