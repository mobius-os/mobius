import assert from 'node:assert/strict'
import test from 'node:test'

import {
  createChatOpenNotes, noteChatPageRestored, noteChatRouteChanged, noteChatShellRequested,
} from '../chatOpenNotes.js'

const settle = () => new Promise(resolve => setTimeout(resolve, 0))

test('calls made before the timer arrives are replayed in order, each at its own moment', async () => {
  let clock = 100
  let arrive
  const calls = []
  const timer = {
    replay(held) { held.forEach(({ method, args, at }) => calls.push(['held', method, args, at])) },
    routeChanged(...args) { calls.push(['live', 'routeChanged', args]) },
    viewStarted() { throw new Error('timer bug') },
  }
  const note = createChatOpenNotes(() => new Promise(resolve => { arrive = resolve }), () => clock)
  note('pageRestored', ['a'])
  clock = 250
  note('routeChanged', 'p1', 'b')
  await Promise.resolve()
  arrive(timer)
  await settle()
  clock = 900
  note('routeChanged', 'p2', 'c')
  assert.deepEqual(calls, [
    ['held', 'pageRestored', [['a']], 100],
    ['held', 'routeChanged', ['p1', 'b'], 250],
    ['live', 'routeChanged', ['p2', 'c']],
  ])
  // A failing timer never reaches the shell.
  assert.doesNotThrow(() => note('viewStarted', 'c'))
})

test('a timer that never arrives drops what was held without disturbing the shell', async () => {
  const loads = [
    () => Promise.reject(new Error('chunk failed to load')),
    () => { throw new Error('import refused') },
    () => null,
  ]
  for (const load of loads) {
    const note = createChatOpenNotes(load, () => 0)
    note('routeChanged', 'p1', 'a')
    await settle()
    assert.doesNotThrow(() => note('routeChanged', 'p1', 'b'))
  }
})

test('a call made while held calls are replayed is replayed after them', async () => {
  let clock = 100
  let arrive
  const calls = []
  let note
  const timer = {
    replay(held) {
      held.forEach(({ method, args, at }) => {
        calls.push([method, args, at])
        // Something the replay set off calls back in at once.
        if (method === 'viewStarted' && args[0] === 'a') { clock = 400; note('transcriptGone', 'a') }
      })
    },
    routeChanged(...args) { calls.push(['live', args]) },
  }
  note = createChatOpenNotes(() => new Promise(resolve => { arrive = resolve }), () => clock)
  note('viewStarted', 'a')
  clock = 200
  note('viewStarted', 'b')
  await Promise.resolve()
  arrive(timer)
  await settle()
  note('routeChanged', 'p1', 'c')
  assert.deepEqual(calls, [
    ['viewStarted', ['a'], 100],
    ['viewStarted', ['b'], 200],
    ['transcriptGone', ['a'], 400],
    ['live', ['p1', 'c']],
  ])
})

test('a timer that takes too long to arrive stops calls piling up and is never used', async () => {
  let arrive
  const calls = []
  const timer = {
    replay(held) { calls.push(['replay', held.length]) },
    routeChanged(...args) { calls.push(['live', args]) },
  }
  const note = createChatOpenNotes(() => new Promise(resolve => { arrive = resolve }), () => 0)
  for (let i = 0; i < 1000; i += 1) note('routeChanged', 'p1', `chat-${i}`)
  await Promise.resolve()
  arrive(timer)
  await settle()
  note('routeChanged', 'p1', 'later')
  assert.deepEqual(calls, [])
})

test('outside a browser the calls do nothing', () => {
  assert.doesNotThrow(() => {
    noteChatShellRequested()
    noteChatPageRestored(() => { throw new Error('never read') })
    noteChatRouteChanged('p1', 'a')
  })
})
