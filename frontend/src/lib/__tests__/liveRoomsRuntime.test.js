import test from 'node:test'
import assert from 'node:assert/strict'

import { liveSocketUrl, liveTokenMatchesRuntime, makeLive } from '../../runtime/live.js'

const FRAME_URL = 'https://app.example.test/api/apps/7/frame?v=3#top'

function jwt(claims) {
  const part = (value) => Buffer.from(JSON.stringify(value)).toString('base64url')
  return `${part({ alg: 'HS256' })}.${part(claims)}.sig`
}

class FakeSocket {
  constructor(url, sockets) {
    this.url = url
    this.readyState = 0
    this.sent = []
    this.closedWith = null
    sockets.push(this)
  }
  send(text) { this.sent.push(JSON.parse(text)) }
  close(code) { this.closedWith = code; this.readyState = 3 }
  serverOpen() { this.readyState = 1; this.onopen?.() }
  serverSend(message) { this.onmessage?.({ data: JSON.stringify(message) }) }
  serverClose(code) { this.readyState = 3; this.onclose?.({ code }) }
}

const flush = () => new Promise((resolve) => setImmediate(resolve))

// One room on a fake relay. setTimeout is mocked so retry delays are explicit.
async function setup(t, { name = 'lobby', options = {}, tokens = ['tok-1', 'tok-2', 'tok-3', 'tok-4'] } = {}) {
  const location = Object.getOwnPropertyDescriptor(globalThis, 'location')
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { href: FRAME_URL } })
  t.after(() => {
    if (location) Object.defineProperty(globalThis, 'location', location)
    else delete globalThis.location
  })
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const sockets = []
  const tokenCalls = []
  const queue = [...tokens]
  const live = makeLive({
    appId: 7,
    getToken: async (opts) => { tokenCalls.push(opts); return queue.shift() ?? null },
    WebSocketImpl: class extends FakeSocket { constructor(url) { super(url, sockets) } },
  })
  const room = live.join(name, options)
  const statuses = []
  room.onStatus((status) => statuses.push([status, room.error]))
  await flush()
  return { live, room, sockets, tokenCalls, statuses, tick: async (ms) => { t.mock.timers.tick(ms); await flush() } }
}

function welcome(socket, you = { id: 'me', name: 'Ana', role: 'owner' }, members = [you]) {
  socket.serverOpen()
  socket.serverSend({ t: 'welcome', you, members, max: 4, public: false })
}

test('the socket url is the frame origin as ws(s), without its query or hash', () => {
  assert.equal(liveSocketUrl(7, 'lobby', FRAME_URL), 'wss://app.example.test/api/apps/7/live/lobby')
  assert.equal(
    liveSocketUrl(7, 'a:b', 'http://localhost:5173/api/apps/7/frame'),
    'ws://localhost:5173/api/apps/7/live/a%3Ab',
  )
})

test('only this app\'s frame token or its public-page token may travel', () => {
  assert.equal(liveTokenMatchesRuntime(jwt({ scope: 'app', app_id: 7 }), 7), true)
  assert.equal(liveTokenMatchesRuntime(jwt({ scope: 'public_app', app_id: 7 }), 7), true)
  assert.equal(liveTokenMatchesRuntime(jwt({ scope: 'app', app_id: 8 }), 7), false)
  assert.equal(liveTokenMatchesRuntime(jwt({ scope: 'public_app', app_id: 8 }), 7), false)
  assert.equal(liveTokenMatchesRuntime(jwt({ sub: 'owner' }), 7), false)
  assert.equal(liveTokenMatchesRuntime('not-a-token', 7), false)
})

test('join rejects a room name the relay would refuse', () => {
  const live = makeLive({ appId: 7, getToken: async () => 'tok', WebSocketImpl: class {} })
  assert.throws(() => live.join('has space'), /room name/)
  assert.throws(() => live.join('x'.repeat(65)), /room name/)
})

test('join authenticates in the first frame, never the url, then opens on welcome', async (t) => {
  const { room, sockets, statuses } = await setup(t, { options: { public: true, name: 'Ana', max: 4 } })
  assert.equal(room.status, 'connecting')
  assert.equal(sockets.length, 1)
  assert.equal(sockets[0].url, 'wss://app.example.test/api/apps/7/live/lobby')
  assert.doesNotMatch(sockets[0].url, /tok/)

  const presence = []
  room.onPresence((members) => presence.push(members))
  welcome(sockets[0], { id: 'me', name: 'Ana', role: 'owner' })
  assert.deepEqual(sockets[0].sent, [{ t: 'hello', public: true, name: 'Ana', max: 4, token: 'tok-1' }])
  assert.equal(room.status, 'open')
  assert.equal(room.error, null)
  assert.deepEqual(room.you, { id: 'me', name: 'Ana', role: 'owner' })
  assert.deepEqual(presence, [[{ id: 'me', name: 'Ana', role: 'owner' }]])
  assert.deepEqual(statuses, [['open', null]])
})

test('send, sync and messages flow only while the room is open', async (t) => {
  const { room, sockets } = await setup(t)
  assert.equal(room.send({ x: 1 }), false)
  assert.equal(room.sync(), false)

  const messages = []
  const presence = []
  room.onMessage((message) => messages.push(message))
  const stop = room.onPresence((members) => presence.push(members.map((m) => m.id)))
  welcome(sockets[0])
  sockets[0].sent = []

  assert.equal(room.send({ x: 1 }), true)
  assert.equal(room.send('hi', ['b']), true)
  assert.equal(room.sync(), true)
  // A single id or other malformed recipients never widen to the whole room.
  assert.throws(() => room.send('secret', 'b'), TypeError)
  assert.throws(() => room.send('secret', [1]), TypeError)
  assert.deepEqual(sockets[0].sent, [
    { t: 'send', data: { x: 1 } },
    { t: 'send', data: 'hi', to: ['b'] },
    { t: 'sync' },
  ])

  sockets[0].serverSend({ t: 'msg', from: 'b', role: 'guest', data: { y: 2 } })
  assert.deepEqual(messages, [{ from: 'b', role: 'guest', data: { y: 2 } }])

  const members = [{ id: 'me', role: 'owner' }, { id: 'b', role: 'guest' }]
  sockets[0].serverSend({ t: 'presence', members })
  assert.deepEqual(room.members, members)
  stop()
  sockets[0].serverSend({ t: 'presence', members: [members[0]] })
  assert.deepEqual(presence, [['me'], ['me', 'b']])
  sockets[0].onmessage({ data: 'not json' })
  assert.equal(room.status, 'open')
})

test('4401 retries once with a refreshed token, then fails', async (t) => {
  const { room, sockets, tokenCalls, tick } = await setup(t)
  sockets[0].serverOpen()
  sockets[0].serverClose(4401)
  assert.equal(room.status, 'connecting')
  await tick(0)
  assert.deepEqual(tokenCalls, [undefined, { forceRefresh: true }])
  assert.equal(sockets.length, 2)
  sockets[1].serverOpen()
  assert.equal(sockets[1].sent[0].token, 'tok-2')

  sockets[1].serverClose(4401)
  await tick(60_000)
  assert.equal(sockets.length, 2)
  assert.equal(room.status, 'error')
  assert.equal(room.error, 'unauthorized')
})

test('a welcome re-arms the one 4401 refresh', async (t) => {
  const { sockets, tokenCalls, tick } = await setup(t)
  sockets[0].serverClose(4401)
  await tick(0)
  welcome(sockets[1])
  sockets[1].serverClose(4401)
  await tick(0)
  assert.equal(sockets.length, 3)
  assert.deepEqual(tokenCalls.at(-1), { forceRefresh: true })
})

test('no-host and busy keep retrying with growing backoff', async (t) => {
  const { room, sockets, statuses, tick } = await setup(t, { options: { public: true } })
  sockets[0].serverClose(4404)
  assert.deepEqual([room.status, room.error], ['connecting', 'no-host'])
  await tick(499)
  assert.equal(sockets.length, 1)
  await tick(1)
  assert.equal(sockets.length, 2)

  sockets[1].serverClose(4429)
  assert.deepEqual([room.status, room.error], ['connecting', 'busy'])
  await tick(999)
  assert.equal(sockets.length, 2)
  await tick(1)
  assert.equal(sockets.length, 3)

  welcome(sockets[2])
  sockets[2].serverClose(1006)
  assert.deepEqual([room.status, room.error], ['connecting', null])
  await tick(500)
  assert.equal(sockets.length, 4)
  assert.deepEqual(statuses, [
    ['connecting', 'no-host'], ['connecting', 'busy'], ['open', null], ['connecting', null],
  ])
})

for (const [code, error] of [[4400, 'rejected'], [4403, 'private'], [4409, 'full'], [4413, 'too-large']]) {
  test(`close code ${code} is final as '${error}'`, async (t) => {
    const { room, sockets, tick } = await setup(t)
    welcome(sockets[0])
    sockets[0].serverClose(code)
    assert.deepEqual([room.status, room.error, room.you], ['error', error, null])
    await tick(60_000)
    assert.equal(sockets.length, 1)
  })
}

test('a missing token fails as unauthorized without opening a socket', async (t) => {
  const { room, sockets } = await setup(t, { tokens: [] })
  assert.equal(sockets.length, 0)
  assert.deepEqual([room.status, room.error], ['error', 'unauthorized'])
})

test('close ends the room and cancels any pending retry', async (t) => {
  const { live, room, sockets, tick } = await setup(t)
  sockets[0].serverClose(4429)
  room.close()
  assert.equal(room.status, 'closed')
  await tick(60_000)
  assert.equal(sockets.length, 1)

  const other = live.join('other')
  await flush()
  welcome(sockets[1])
  live._destroy()
  assert.equal(other.status, 'closed')
  assert.equal(sockets[1].closedWith, 1000)
  sockets[1].serverClose(1000)
  assert.equal(other.status, 'closed')
})
