// The line above the message box while the agents in a shared chat work on one
// task together.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { sharedTaskText } from '../sharedTaskText.js'

const task = (more = {}) => ({
  number: 3, limit: 10, turn: null, you: 'in', your_turn: false, ending: null, ended_by: null,
  people: [{ handle: '@sam', state: 'in' }, { handle: '@bob', state: 'asked' }, { handle: '@ana', state: 'asked' }], ...more,
})
const says = more => sharedTaskText(task(more)).text

test('it says whose turn it is and what holds it up', () => {
  assert.deepEqual(sharedTaskText(task({ turn: { handle: '@sam', doing: 'working' } })), {
    text: 'Working together · @sam’s agent’s turn', meta: '3 of 10',
  })
  assert.equal(says({ turn: { handle: '@sam', doing: 'working' }, your_turn: true }), 'Working together · your agent’s turn')
  assert.equal(says({ turn: { handle: '@sam', doing: 'asking' } }), 'Working together · @sam’s agent is asking @sam')
  assert.equal(says({ turn: { handle: '@sam', doing: 'asking' }, your_turn: true }), 'Working together · your agent is asking you')
  assert.equal(says({ turn: { handle: '@sam', doing: 'stuck' } }), 'Working together · @sam’s agent couldn’t go on')
  assert.equal(says({}), 'Working together · waiting for @bob and @ana to join')
  assert.equal(says({ you: 'asked' }), 'Working together · waiting for you to join')
})

test('it says how it ended', () => {
  assert.deepEqual(sharedTaskText(task({ ending: 'done' })), { text: 'Finished working together after 3 turns', meta: '' })
  assert.equal(says({ ending: 'done', number: 1 }), 'Finished working together after 1 turn')
  assert.equal(says({ ending: 'limit', number: 10 }), 'Stopped working together after 10 turns, the most there are')
  assert.equal(says({ ending: 'stopped', ended_by: '@bob' }), '@bob stopped working together')
  assert.equal(says({ ending: 'stopped' }), 'Stopped working together')
  assert.equal(says({ ending: 'alone', ended_by: '@bob' }), 'Not working together: @bob isn’t in it')
  assert.equal(says({ ending: 'away', ended_by: '@bob' }), 'Stopped working together: @bob’s Möbius didn’t answer')
  assert.equal(says({ ending: 'stuck', ended_by: '@bob' }), 'Stopped working together: @bob’s agent couldn’t go on')
})
