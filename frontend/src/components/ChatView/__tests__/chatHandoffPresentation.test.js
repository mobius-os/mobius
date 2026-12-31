import { test } from 'node:test'
import assert from 'node:assert/strict'
import { currentChatAnnouncement, currentProgressGoal, goalAwaitsChanges, goalContinuationHandoff } from '../chatHandoffPresentation.js'

const held = {
  id: 'goal-a', revision: 7, objective: 'Review the change', status: 'paused',
  pause_reason: 'deferred', hold_reason: 'Paid checks were deferred.',
  resumable: true, handoff: { kind: 'none' },
}

test('deferred work has a visible continuation without claiming new permission', () => {
  const handoff = goalContinuationHandoff(held)
  assert.equal(handoff.actionLabel, 'Continue this work')
  assert.equal(handoff.description, held.hold_reason)
  assert.match(handoff.boundary, /does not approve/)
  assert.deepEqual(held.handoff, { kind: 'none' })
})

test('saved questions, recovery controls and unrelated live work never get a competing Continue', () => {
  for (const state of [
    { turnActive: true }, { hasPendingQuestion: true }, { hasPendingResume: true },
    { chatHandoff: 'owner_input' }, { chatHandoff: 'automatic' },
  ]) assert.equal(goalContinuationHandoff(held, state), null)
  assert.equal(goalContinuationHandoff({ ...held, handoff: { kind: 'owner_input' } }), null)
  assert.equal(goalContinuationHandoff({ ...held, handoff: { kind: 'automatic' } }), null)
})

test('unknown interruption is not attributed to the owner or mistaken for deliberate deferral', () => {
  const handoff = goalContinuationHandoff({ ...held, pause_reason: 'unknown', hold_reason: null })
  assert.equal(handoff.actionLabel, 'Resume this work')
  assert.match(handoff.description, /not complete/)
})

test('terminal Goal receipts are history, never the next request’s progress', () => {
  for (const status of ['completed', 'cannot_complete', 'cancelled']) {
    const goal = { ...held, status }
    assert.equal(currentProgressGoal(goal), null)
    assert.equal(currentProgressGoal(goal, { turnActive: true }), null)
    assert.equal(goalContinuationHandoff(goal), null)
    assert.equal(currentChatAnnouncement({ goal, turnActive: true }), 'Assistant is working.')
    assert.equal(currentChatAnnouncement({ goal, hasAnswer: true }), 'Response ready.')
  }
  assert.equal(currentProgressGoal(held, { turnActive: true }), null)
  assert.equal(currentProgressGoal(held), held)
  const active = { ...held, status: 'active' }
  assert.equal(currentProgressGoal(active, { turnActive: true }), active)
})

test('current owner card and automatic wake take precedence over retained history', () => {
  assert.match(currentChatAnnouncement({ goal: held, turnActive: true, hasPendingQuestion: true }), /^Waiting for you/)
  assert.match(currentChatAnnouncement({ goal: held, chatHandoff: 'owner_input' }), /^Waiting for you/)
  assert.match(currentChatAnnouncement({ goal: held, chatHandoff: 'automatic' }), /continue automatically/)
  assert.match(currentChatAnnouncement({ goal: held, chatHandoff: 'on_hold' }), /^On hold/)
  assert.equal(currentChatAnnouncement({ goal: held, recoveryStatus: 'Connection lost.' }), 'Connection lost.')
})

test('a Goal waiting on someone else is announced without offering Resume', () => {
  const goal = { ...held, pause_reason: null, handoff: { kind: 'owner_input', waiting_for: [{ role: 'guest', handle: '@alice' }] } }
  assert.equal(currentChatAnnouncement({ goal, hasAnswer: true }), 'Waiting for @alice.')
  assert.equal(currentChatAnnouncement({ goal: { ...goal, handoff: { kind: 'none' } } }), 'Interrupted. Resume is available.')
})

test('an existing recovery surface owns continuation after a live turn settles', () => {
  for (const turnActive of [true, false]) {
    assert.equal(goalContinuationHandoff(held, { turnActive, hasPendingResume: true, chatHandoff: 'recovery' }), null)
  }
})

test('only an open Goal keeps an embedded chat listening for its changes', () => {
  // Active work and every hold (Stop, interruption, deferral, saved question)
  // can still be resumed, woken by a helper result or Wait, or replanned.
  for (const goal of [
    { ...held, status: 'active', pause_reason: undefined },
    held,
    { ...held, pause_reason: 'owner' },
    { ...held, pause_reason: 'unknown' },
    { ...held, status: 'active', handoff: { kind: 'owner_input' } },
  ]) assert.equal(goalAwaitsChanges(goal), true, goal.status + ':' + goal.pause_reason)
  // Settlement requires settled helpers and closes Goal Waits; it stays history.
  for (const status of ['completed', 'cannot_complete', 'cancelled']) {
    assert.equal(goalAwaitsChanges({ ...held, status }), false, status)
  }
  assert.equal(goalAwaitsChanges(null), false)
  assert.equal(goalAwaitsChanges({ ...held, id: null }), false)
})
