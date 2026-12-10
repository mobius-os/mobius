import { test } from 'node:test'
import assert from 'node:assert/strict'

globalThis.window ??= new EventTarget()
globalThis.CustomEvent ??= class CustomEvent extends Event {
  constructor(type, init) { super(type); this.detail = init?.detail }
}
globalThis.location ??= { protocol: 'https:', host: 'me.example' }

const { followProject, projectFeedUrl } = await import('../projectLive.js')

function fakeClient() {
  const invalidated = []
  return { invalidated, invalidateQueries: ({ queryKey }) => { invalidated.push(queryKey.join('/')); return Promise.resolve() } }
}

function fakeSockets() {
  const sockets = []
  class FakeSocket {
    constructor(url) { this.url = url; this.sent = []; sockets.push(this) }
    send(text) { this.sent.push(JSON.parse(text)) }
    close() {}
    frame(body) { this.onmessage({ data: JSON.stringify(body) }) }
  }
  return { sockets, FakeSocket }
}

test('a remote project follows its change stream through this Möbius, a link member directly', () => {
  const here = { protocol: 'https:', host: 'me.example' }
  assert.equal(projectFeedUrl('remote-inv1', here, ''), 'wss://me.example/api/remote-projects/inv1/changes/stream')
  assert.equal(projectFeedUrl('p1', here, ''), 'wss://me.example/api/projects/p1/changes/stream')
})

test('changes and touches after the first answer refresh what they name, and a drop resumes from the cursor', async () => {
  const client = fakeClient()
  const { sockets, FakeSocket } = fakeSockets()
  const timers = []
  const feed = followProject('remote-inv1', client, {
    WebSocketImpl: FakeSocket, token: () => 'my-login', setTimer: fn => timers.push(fn), clearTimer: () => {},
  })
  const [socket] = sockets
  await socket.onopen()
  assert.deepEqual(socket.sent, [{ type: 'hello', token: 'my-login', after: null }])

  socket.frame({ type: 'changes', cursor: 4, changes: [], truncated: false })
  client.invalidated.length = 0

  socket.frame({ type: 'changes', cursor: 5, changes: [{ id: 5, kind: 'file_saved', path: 'a.tex' }], truncated: false })
  assert.ok(client.invalidated.includes('projects/files/remote-inv1'))
  assert.ok(client.invalidated.includes('projects/artifacts/remote-inv1'))

  client.invalidated.length = 0
  socket.frame({ type: 'touched', topics: ['chats', 'members'] })
  assert.ok(client.invalidated.includes('projects/guest-chats/remote-inv1'))
  assert.ok(client.invalidated.includes('projects/collaboration/remote-inv1'))

  socket.onclose({ code: 1006 })
  assert.equal(timers.length, 1)
  timers[0]()
  await sockets[1].onopen()
  assert.deepEqual(sockets[1].sent, [{ type: 'hello', token: 'my-login', after: 5 }])

  sockets[1].onclose({ code: 4403 })
  assert.equal(timers.length, 1, 'access that ended is not retried')
  feed.stop()
})

test('a reconnect reads chats, members and Results again, since only files resume from the cursor', async () => {
  const client = fakeClient()
  const { sockets, FakeSocket } = fakeSockets()
  const timers = []
  const feed = followProject('p1', client, {
    WebSocketImpl: FakeSocket, token: () => 'my-login', setTimer: fn => timers.push(fn), clearTimer: () => {},
  })
  await sockets[0].onopen()
  sockets[0].frame({ type: 'changes', cursor: 4, changes: [], truncated: false })
  client.invalidated.length = 0

  // A chat was unshared and a Result deleted while the socket was down; no file changed.
  sockets[0].onclose({ code: 1006 })
  timers[0]()
  await sockets[1].onopen()
  sockets[1].frame({ type: 'changes', cursor: 4, changes: [], truncated: false })
  assert.ok(client.invalidated.includes('projects/member-chats/p1'))
  assert.ok(client.invalidated.includes('projects/guest-chats/p1'))
  assert.ok(client.invalidated.includes('projects/collaboration/p1'))
  assert.ok(client.invalidated.includes('projects/artifacts/p1'))
  assert.ok(!client.invalidated.includes('projects/files/p1'), 'unchanged files are not read again')

  client.invalidated.length = 0
  sockets[1].frame({ type: 'changes', cursor: 4, changes: [], truncated: false })
  assert.deepEqual(client.invalidated, [], 'only the answer to a reconnect reads them again')
  feed.stop()
})

test('the first subscription reads again what changed between the screen loading and the stream registering it', async () => {
  // The screen fetched its Results, then one was deleted (its touch sent)
  // before the host registered this follower: nothing will replay it.
  const client = fakeClient()
  const { sockets, FakeSocket } = fakeSockets()
  const feed = followProject('p1', client, {
    WebSocketImpl: FakeSocket, token: () => 'my-login', setTimer: () => {}, clearTimer: () => {},
  })
  await sockets[0].onopen()
  sockets[0].frame({ type: 'changes', cursor: 7, changes: [], truncated: false })
  for (const key of ['projects/artifacts/p1', 'projects/member-chats/p1', 'projects/collaboration/p1', 'projects/files/p1']) {
    assert.ok(client.invalidated.includes(key), key)
  }
  client.invalidated.length = 0
  sockets[0].frame({ type: 'changes', cursor: 7, changes: [], truncated: false })
  assert.deepEqual(client.invalidated, [], 'later answers read only what they name')
  feed.stop()
})
