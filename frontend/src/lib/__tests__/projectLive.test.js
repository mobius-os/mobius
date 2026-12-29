import { test } from 'node:test'
import assert from 'node:assert/strict'

globalThis.window ??= new EventTarget()
globalThis.CustomEvent ??= class CustomEvent extends Event {
  constructor(type, init) { super(type); this.detail = init?.detail }
}
globalThis.location ??= { protocol: 'https:', host: 'me.example' }

const { followProject, projectFeedUrl, applyProjectChanges } = await import('../projectLive.js')
const { refreshProjectKnowledge } = await import('../projectRefresh.js')

function fakeClient() {
  const invalidated = []
  return {
    invalidated,
    cancelQueries: () => Promise.resolve(),
    invalidateQueries: ({ queryKey }) => { invalidated.push(queryKey.join('/')); return Promise.resolve() },
  }
}

// A subscription's reads restart after cancelling any in flight.
function settle() {
  return new Promise(resolve => setImmediate(resolve))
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
  await settle()
  client.invalidated.length = 0

  socket.frame({ type: 'changes', cursor: 5, changes: [{ id: 5, kind: 'file_saved', path: 'a.tex' }], truncated: false })
  await settle()
  assert.ok(client.invalidated.includes('projects/files/remote-inv1'))
  assert.ok(client.invalidated.includes('projects/artifacts/remote-inv1'))

  client.invalidated.length = 0
  socket.frame({ type: 'touched', topics: ['chats', 'history', 'members'] })
  await settle()
  assert.ok(client.invalidated.includes('projects/history/remote-inv1'))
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

test('when the pass a stream said hello with runs out after the page renewed it, the stream follows on with the current pass from its cursor', async () => {
  const client = fakeClient()
  const { sockets, FakeSocket } = fakeSockets()
  const timers = []
  let pass = 'pass-1'
  const feed = followProject('p1', client, {
    WebSocketImpl: FakeSocket, token: () => pass, setTimer: fn => timers.push(fn), clearTimer: () => {},
  })
  await sockets[0].onopen()
  sockets[0].frame({ type: 'changes', cursor: 7, changes: [], truncated: false })
  await settle()

  // The page renewed its pass; the server ends the stream on the old one.
  pass = 'pass-2'
  sockets[0].frame({ type: 'ended' })
  await sockets[0].onclose({ code: 4403 })
  assert.equal(timers.length, 0, 'followed on at once, not after a back-off')
  assert.equal(sockets.length, 2)
  await sockets[1].onopen()
  assert.deepEqual(sockets[1].sent, [{ type: 'hello', token: 'pass-2', after: 7 }])

  // The current pass ending too means access ended: nothing follows.
  sockets[1].frame({ type: 'changes', cursor: 7, changes: [], truncated: false })
  sockets[1].frame({ type: 'ended' })
  await sockets[1].onclose({ code: 4403 })
  assert.equal(sockets.length, 2)
  assert.equal(timers.length, 0)
  feed.stop()
})

test('a member removed while the page held a renewed pass stops following when that pass is refused too', async () => {
  const { sockets, FakeSocket } = fakeSockets()
  const timers = []
  let pass = 'pass-1'
  const feed = followProject('p1', fakeClient(), {
    WebSocketImpl: FakeSocket, token: () => pass, setTimer: fn => timers.push(fn), clearTimer: () => {},
  })
  await sockets[0].onopen()
  pass = 'pass-2'
  await sockets[0].onclose({ code: 4403 })
  await sockets[1].onopen()
  await sockets[1].onclose({ code: 4401 })
  assert.equal(sockets.length, 2)
  assert.equal(timers.length, 0, 'a refused pass is not retried')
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
  await settle()
  client.invalidated.length = 0

  // A chat was unshared and a Result deleted while the socket was down; no file changed.
  sockets[0].onclose({ code: 1006 })
  timers[0]()
  await sockets[1].onopen()
  sockets[1].frame({ type: 'changes', cursor: 4, changes: [], truncated: false })
  await settle()
  assert.ok(client.invalidated.includes('projects/member-chats/p1'))
  assert.ok(client.invalidated.includes('projects/guest-chats/p1'))
  assert.ok(client.invalidated.includes('projects/collaboration/p1'))
  assert.ok(client.invalidated.includes('projects/artifacts/p1'))
  assert.ok(!client.invalidated.includes('projects/files/p1'), 'unchanged files are not read again')

  client.invalidated.length = 0
  sockets[1].frame({ type: 'changes', cursor: 4, changes: [], truncated: false })
  await settle()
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
  await settle()
  for (const key of ['projects/artifacts/p1', 'projects/member-chats/p1', 'projects/collaboration/p1', 'projects/files/p1']) {
    assert.ok(client.invalidated.includes(key), key)
  }
  client.invalidated.length = 0
  sockets[0].frame({ type: 'changes', cursor: 7, changes: [], truncated: false })
  await settle()
  assert.deepEqual(client.invalidated, [], 'later answers read only what they name')
  feed.stop()
})

test('a Results read still in flight when the stream registers is started over, not reused', async () => {
  // The screen's first read began before a Result was deleted, and the
  // deletion came before the host registered this follower.
  const { QueryClient, QueryObserver } = await import('@tanstack/query-core')
  const client = new QueryClient()
  const answers = [
    new Promise(resolve => setTimeout(() => resolve(['kept', 'deleted']), 50)),
    Promise.resolve(['kept']),
  ]
  let reads = 0
  const observer = new QueryObserver(client, {
    queryKey: ['projects', 'artifacts', 'p1'],
    queryFn: () => answers[reads++],
  })
  const unsubscribe = observer.subscribe(() => {})
  const { sockets, FakeSocket } = fakeSockets()
  const feed = followProject('p1', client, {
    WebSocketImpl: FakeSocket, token: () => 'my-login', setTimer: () => {}, clearTimer: () => {},
  })
  await sockets[0].onopen()
  sockets[0].frame({ type: 'changes', cursor: 3, changes: [], truncated: false })
  await new Promise(resolve => setTimeout(resolve, 120))
  assert.equal(reads, 2, 'a second read starts after registration')
  assert.deepEqual(client.getQueryData(['projects', 'artifacts', 'p1']), ['kept'])
  feed.stop()
  unsubscribe()
  client.clear()
})

test('a touch during a read that began before it starts another read, which is the one that lands', async () => {
  // The subscription's read takes its snapshot; then a Result is deleted and
  // its touch arrives while that read is still in flight.
  const { QueryClient, QueryObserver } = await import('@tanstack/query-core')
  const client = new QueryClient()
  const later = (value, ms) => new Promise(resolve => setTimeout(() => resolve(value), ms))
  const answers = [later(['kept', 'deleted'], 30), later(['kept', 'deleted'], 80), later(['kept'], 10)]
  let reads = 0
  const observer = new QueryObserver(client, {
    queryKey: ['projects', 'artifacts', 'p1'],
    queryFn: () => answers[reads++],
  })
  const unsubscribe = observer.subscribe(() => {})
  const { sockets, FakeSocket } = fakeSockets()
  const feed = followProject('p1', client, {
    WebSocketImpl: FakeSocket, token: () => 'my-login', setTimer: () => {}, clearTimer: () => {},
  })
  await sockets[0].onopen()
  sockets[0].frame({ type: 'changes', cursor: 3, changes: [], truncated: false })
  await new Promise(resolve => setTimeout(resolve, 40))  // the subscription's read is in flight
  sockets[0].frame({ type: 'touched', topics: ['results'] })
  await new Promise(resolve => setTimeout(resolve, 150))
  assert.equal(reads, 3)
  assert.deepEqual(client.getQueryData(['projects', 'artifacts', 'p1']), ['kept'])
  feed.stop()
  unsubscribe()
  client.clear()
})

test('a file change also refreshes open Knowledge files and the Knowledge manifest', async () => {
  const read = []
  const queryClient = {
    cancelQueries: async () => {},
    invalidateQueries: async filter => { read.push(JSON.stringify(filter.queryKey)) },
  }
  applyProjectChanges(queryClient, 'p1', [{ kind: 'file_saved', path: 'AGENTS.md' }])
  await new Promise(resolve => setTimeout(resolve, 0))
  assert.ok(read.includes(JSON.stringify(['projects', 'knowledge-file', 'p1'])))
  assert.ok(read.includes(JSON.stringify(['projects', 'knowledge', 'p1'])))
})

test('the owner’s change events refresh Knowledge the same way', async () => {
  const read = []
  const queryClient = { cancelQueries: async () => {}, invalidateQueries: async filter => { read.push(JSON.stringify(filter.queryKey)) } }
  refreshProjectKnowledge(queryClient, 7)
  await new Promise(resolve => setTimeout(resolve, 0))
  assert.deepEqual(read.sort(), [JSON.stringify(['projects', 'knowledge', '7']), JSON.stringify(['projects', 'knowledge-file', '7'])].sort())
})

test('hints that keep coming while a read is in flight let it land and share one read after them', async () => {
  // An agent's tool steps on a project too large to fingerprint each send a
  // change while the previous read is still on its way.
  const { QueryClient, QueryObserver } = await import('@tanstack/query-core')
  const client = new QueryClient()
  const started = []
  const observer = new QueryObserver(client, {
    queryKey: ['projects', 'artifacts', 'p1'],
    queryFn: () => {
      started.push(Date.now())
      const read = started.length
      return new Promise(resolve => setTimeout(() => resolve(read), 60))
    },
  })
  const unsubscribe = observer.subscribe(() => {})
  try {
    const hints = []
    for (let i = 0; i < 6; i++) {
      hints.push(Date.now())
      applyProjectChanges(client, 'p1', [{ kind: 'agent_edited', path: null }])
      await new Promise(resolve => setTimeout(resolve, 25))
    }
    assert.ok(client.getQueryData(['projects', 'artifacts', 'p1']) != null, 'a read landed while the hints kept coming')
    await new Promise(resolve => setTimeout(resolve, 300))
    const last = started.length
    // The screen's own first read and one per hint would be 7.
    assert.ok(last <= 5, `hints in flight share reads (${last} reads for 6 hints)`)
    assert.ok(started[last - 1] >= hints[hints.length - 1], 'the read that lands last started after the last hint')
    assert.equal(client.getQueryData(['projects', 'artifacts', 'p1']), last)
  } finally {
    unsubscribe()
    client.clear()
  }
})
