import { test } from 'node:test'
import assert from 'node:assert/strict'

import { ChangeSet, EditorState, Text } from '@codemirror/state'
import { exactLines } from '../lineBreaks.js'
import { openLiveDocument, STALL_HANDOFF_MS, STALL_RECONNECT_MS } from '../liveDocument.js'
import { remoteProjectId } from '../../api/client.js'
import { projectDocumentUrl } from '../../api/projectFiles.js'

// A stand-in for the server's session (text_sessions.py): it orders pushes,
// answers each, and sends accepted changes to every editor. Frames travel
// through a queue so tests choose when the network delivers them.
function fakeServer(initial = 'one\ntwo\n') {
  const server = {
    text: Text.of(initial.split('\n')),
    log: [],
    sockets: [],
    queue: [],
    forceReset: false,
    refuseAll: false,
    mode: 'live',
    hellos: [],
    get version() { return server.log.length },
    deliver(socket, message) { server.queue.push(() => socket.receive(message)) },
    flush() { let n = 0; while (server.queue.length && n++ < 10_000) server.queue.shift()() },
    handle(socket, message) {
      if (message.type === 'hello') {
        server.hellos.push(message.token)
        if (server.mode === 'refused' || (server.mode === 'expired' && message.token === server.expired)) {
          server.queue.push(() => socket.drop(4401))
          return
        }
        if (server.mode === 'unavailable') {
          server.deliver(socket, { type: 'unavailable', reason: 'no' })
          return
        }
        server.deliver(socket, { type: 'doc', version: server.version, text: server.text.toString() })
      } else if (message.type === 'push') {
        if (server.blackhole) return
        if (server.refuseAll || message.version !== server.version) {
          server.deliver(socket, { type: 'push-result', ok: false, version: server.version })
          return
        }
        for (const update of message.updates) {
          server.text = ChangeSet.fromJSON(update.changes).apply(server.text)
          server.log.push(update)
        }
        server.deliver(socket, { type: 'push-result', ok: true, version: server.version })
        for (const other of server.sockets) {
          if (!other.closed) server.deliver(other, { type: 'updates', version: server.version, updates: message.updates })
        }
      } else if (message.type === 'pull') {
        if (server.forceReset) {
          server.deliver(socket, { type: 'reset', version: server.version, text: server.text.toString() })
          return
        }
        server.deliver(socket, { type: 'updates', version: server.version, updates: server.log.slice(message.version) })
      }
    },
  }
  class FakeSocket {
    constructor(url) {
      this.url = url
      server.sockets.push(this)
      server.queue.push(() => this.onopen?.())
    }
    send(data) { if (!this.closed) server.queue.push(() => server.handle(this, JSON.parse(data))) }
    receive(message) { if (!this.closed) this.onmessage?.({ data: JSON.stringify(message) }) }
    close() { this.closed = true }
    drop(code = 1006) { this.closed = true; this.onclose?.({ code }) }
  }
  return { server, FakeSocket }
}

function manualTimers() {
  const pending = []
  return {
    pending,
    setTimer: (fn, ms) => { const entry = { fn, ms }; pending.push(entry); return entry },
    clearTimer: entry => { const at = pending.indexOf(entry); if (at >= 0) pending.splice(at, 1) },
    // One round: the timers due now. A timer that re-arms (the stall watch)
    // waits for the next round instead of spinning here.
    runAll: () => { for (const entry of pending.splice(0)) entry.fn() },
  }
}

// An editor without a view: the same state transitions a browser's would make.
function editor(server, FakeSocket, { opened = 'one\ntwo\n', timers = manualTimers(), events = [], now, tokens = {} } = {}) {
  let state = EditorState.create({ doc: opened })
  const peers = []
  const host = {
    state: () => state,
    dispatch: spec => { state = state.update(spec).state },
    enable: extension => { state = EditorState.create({ doc: state.doc, extensions: [extension] }) },
    replace: (text, extension) => { state = EditorState.create({ doc: text, extensions: [extension] }) },
  }
  const doc = openLiveDocument({
    url: 'ws://x/api/projects/p/document', token: () => 'secret', path: 'n.txt', host, opened,
    onUp: text => events.push(['up', text]),
    onPending: pending => events.push(['pending', pending]),
    onEnd: handoff => events.push(['end', handoff]),
    onPeers: list => peers.push(list),
    WebSocketImpl: FakeSocket, setTimer: timers.setTimer, clearTimer: timers.clearTimer,
    ...(now ? { now } : {}),
    ...tokens,
  })
  return {
    doc, events, timers, peers,
    text: () => state.doc.toString(),
    // Typing: a local transaction (the caret after it), then the editor's update notice.
    type(from, insert, to = from) {
      state = state.update({ changes: { from, to, insert }, selection: { anchor: from + insert.length } }).state
      doc.changed({ transactions: [{ selection: true, docChanged: true, annotation: () => undefined }] })
    },
  }
}

test('the document URL follows the page scheme and host', () => {
  assert.equal(projectDocumentUrl('p 1', { protocol: 'https:', host: 'me.example' }, ''),
    'wss://me.example/api/projects/p%201/document')
})

test('a project on another Möbius offers no co-editing session, since only its change stream is forwarded', () => {
  const location = { protocol: 'https:', host: 'me.example' }
  assert.equal(projectDocumentUrl(remoteProjectId('invite-1'), location, ''), null)
  // Only a remote project's own id form is routed away.
  assert.equal(projectDocumentUrl('p-remote', location, ''), 'wss://me.example/api/projects/p-remote/document')
})

test('hello names the file and carries the token', () => {
  const { server, FakeSocket } = fakeServer()
  const sent = []
  const original = server.handle
  server.handle = (socket, message) => { sent.push(message); original(socket, message) }
  const a = editor(server, FakeSocket)
  server.flush()
  assert.deepEqual(sent[0], { type: 'hello', token: 'secret', path: 'n.txt' })
  assert.deepEqual(a.events[0], ['up', 'one\ntwo\n'])
})

test('two editors typing at the same moment end with the same text', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  const b = editor(server, FakeSocket)
  server.flush()
  a.type(0, 'A')
  b.type(8, 'B')
  a.type(1, 'a')
  server.flush()
  assert.equal(a.text(), 'Aaone\ntwo\nB')
  assert.equal(b.text(), a.text())
  assert.equal(server.text.toString(), a.text())
  assert.equal(a.doc.pending(), false)
  assert.equal(b.doc.pending(), false)
})

test('typing before the session answered is kept, combined with its text', () => {
  const { server, FakeSocket } = fakeServer('one\ntwo\nthree\n')
  server.text = Text.of('one\ntwo\nTHREE\n'.split('\n')) // someone changed it since the file was opened
  const a = editor(server, FakeSocket, { opened: 'one\ntwo\nthree\n' })
  a.type(0, 'X') // before any frame arrived
  server.flush()
  assert.equal(a.text(), 'Xone\ntwo\nTHREE\n')
  assert.equal(server.text.toString(), 'Xone\ntwo\nTHREE\n')
})

test('typing while disconnected is sent after reconnecting, on top of what others typed', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  const b = editor(server, FakeSocket)
  server.flush()
  server.sockets[0].drop()
  a.type(0, 'A') // offline
  b.type(8, 'B')
  server.flush()
  assert.equal(a.doc.pending(), true)
  a.timers.runAll() // reconnect
  server.flush()
  assert.equal(a.text(), 'Aone\ntwo\nB')
  assert.equal(server.text.toString(), 'Aone\ntwo\nB')
  assert.equal(a.doc.pending(), false)
})

test('an editor too far behind starts again from the server text and keeps its typing', () => {
  const { server, FakeSocket } = fakeServer('one\ntwo\nthree\n')
  const a = editor(server, FakeSocket, { opened: 'one\ntwo\nthree\n' })
  const b = editor(server, FakeSocket, { opened: 'one\ntwo\nthree\n' })
  server.flush()
  server.sockets[0].drop()
  a.type(0, 'A')
  b.type(8, 'THREE', 13)
  server.flush()
  server.forceReset = true
  a.timers.runAll()
  server.flush()
  server.forceReset = false
  server.flush()
  assert.equal(a.text(), 'Aone\ntwo\nTHREE\n')
  assert.equal(server.text.toString(), a.text())
  assert.equal(b.text(), a.text())
})

test('a file that cannot be co-edited hands everything back', () => {
  const { server, FakeSocket } = fakeServer()
  server.mode = 'unavailable'
  const a = editor(server, FakeSocket)
  a.type(0, 'X')
  server.flush()
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.equal(handoff.reason, 'unavailable')
  assert.equal(handoff.base, 'one\ntwo\n')
  assert.equal(handoff.text, 'Xone\ntwo\n')
  assert.equal(handoff.pending, true)
})

test('a connection the browser refuses to open ends co-editing instead of throwing, at first or on reconnecting', () => {
  const { server, FakeSocket } = fakeServer()
  let refuse = true
  class RefusingSocket extends FakeSocket {
    constructor(url) {
      if (refuse) throw new SyntaxError('bad URL')
      super(url)
    }
  }
  const first = editor(server, RefusingSocket)
  assert.equal(first.events.find(([kind]) => kind === 'end')?.[1].reason, 'unavailable')

  // Joined and typing, then the reconnect is refused: the typing is handed back.
  refuse = false
  const joined = editor(server, RefusingSocket)
  server.flush()
  joined.type(0, 'X')
  server.queue.length = 0
  refuse = true
  server.sockets.at(-1).drop()
  joined.timers.runAll()
  const [, handoff] = joined.events.find(([kind]) => kind === 'end')
  assert.equal(handoff.reason, 'unavailable')
  assert.equal(handoff.text, 'Xone\ntwo\n')
  assert.equal(handoff.pending, true)
})

test('a server without co-editing is given up on after a few refused connections', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  for (let attempt = 0; attempt < 4; attempt += 1) {
    server.queue.length = 0
    server.sockets.at(-1).drop()
    a.timers.runAll()
  }
  const ended = a.events.find(([kind]) => kind === 'end')
  assert.equal(ended?.[1].reason, 'unavailable')
})

const settle = () => new Promise(resolve => setTimeout(resolve, 0))

test('removed access ends co-editing once a renewed bearer is refused too, handing back its typing', async () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  a.type(0, 'A')
  server.queue.length = 0 // the push never got through
  server.mode = 'refused'
  server.sockets[0].receive({ type: 'ended' })
  server.sockets[0].drop(4403)
  await settle()
  server.flush()
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.deepEqual([handoff.reason, handoff.pending, handoff.text], ['ended', true, 'Aone\ntwo\n'])
  assert.equal(server.hellos.length, 2) // tried once more, with a renewed bearer
  assert.equal(a.timers.pending.filter(entry => entry.ms !== 5_000).length, 0)
})

test('an expired bearer is renewed and the editor reconnects, keeping its typing', async () => {
  const { server, FakeSocket } = fakeServer()
  let renewals = 0
  const a = editor(server, FakeSocket, { tokens: {
    token: () => Promise.resolve(`bearer-${renewals}`),
    renewToken: async () => { renewals += 1 },
  } })
  const expire = async () => {
    server.mode = 'expired'
    server.expired = `bearer-${renewals}`
    server.sockets.at(-1).receive({ type: 'ended' }) // the server's re-check found it expired
    server.sockets.at(-1).drop(4403)
    for (let round = 0; round < 3; round += 1) { await settle(); server.flush() }
  }
  server.flush()
  await settle()
  server.flush()
  a.type(0, 'A')
  server.queue.length = 0 // the push never got through
  await expire()
  assert.deepEqual(server.hellos, ['bearer-0', 'bearer-1'])
  assert.equal(a.events.some(([kind]) => kind === 'end'), false)
  assert.equal(server.text.toString(), 'Aone\ntwo\n')
  assert.equal(a.doc.pending(), false)
  // A later expiry is renewed again: the one retry is per document.
  await expire()
  assert.deepEqual(server.hellos, ['bearer-0', 'bearer-1', 'bearer-2'])
  assert.equal(a.events.some(([kind]) => kind === 'end'), false)
})

test('closing an editor waits for its typing to be confirmed', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  a.type(0, 'A')
  a.doc.detach()
  assert.equal(a.events.some(([kind]) => kind === 'end'), false)
  server.flush()
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.deepEqual([handoff.reason, handoff.pending], ['closed', false])
  assert.equal(server.text.toString(), 'Aone\ntwo\n')
})

test('a closed editor whose typing could not be confirmed hands it back', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  server.sockets[0].drop()
  a.type(0, 'A')
  a.doc.detach()
  a.timers.pending.find(entry => entry.ms === 15_000).fn()
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.deepEqual([handoff.reason, handoff.pending, handoff.base, handoff.text],
    ['closed', true, 'one\ntwo\n', 'Aone\ntwo\n'])
})

test('a push refused as it stands is retried later, not at once', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  server.refuseAll = true
  let pushes = 0
  const original = server.handle
  server.handle = (socket, message) => { if (message.type === 'push') pushes += 1; original(socket, message) }
  a.type(0, 'A')
  server.flush()
  assert.equal(pushes, 1)
  server.refuseAll = false
  a.timers.pending.find(entry => entry.ms === 10_000).fn()
  server.flush()
  assert.equal(pushes, 2)
  assert.equal(server.text.toString(), 'Aone\ntwo\n')
})


test('typing stored just before the connection dropped is neither lost nor sent twice', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  const b = editor(server, FakeSocket)
  server.flush()
  a.type(0, 'A')
  server.queue.shift()() // the server receives and stores the push...
  server.sockets[0].drop() // ...and the connection drops before any answer arrives
  server.queue.length = 0
  b.type(8, 'B')
  server.flush()
  a.type(1, 'a') // more typing while disconnected
  a.timers.runAll() // reconnect
  server.flush()
  assert.equal(server.text.toString(), 'Aaone\ntwo\nB')
  assert.equal(a.text(), server.text.toString())
  assert.equal(b.text(), server.text.toString())
  assert.equal(a.doc.pending(), false)
})

test('typing not yet confirmed survives a change from elsewhere arriving first', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  a.type(0, 'mine ')
  // Before the push reaches the server, an agent's change is taken in there.
  const pending = server.queue.splice(0)
  server.text = ChangeSet.fromJSON([8, [0, 'agent\n']]).apply(server.text)
  server.log.push({ clientID: 'server', changes: [8, [0, 'agent\n']] })
  server.sockets.forEach(s => server.deliver(s, { type: 'updates', version: server.version, updates: [server.log.at(-1)] }))
  server.flush()
  pending.forEach(run => run())
  server.flush()
  assert.equal(a.text(), 'mine one\ntwo\nagent\n')
  assert.equal(server.text.toString(), a.text())
  assert.equal(a.doc.pending(), false)
})


for (const [code, why] of [[4408, 'fell too far behind'], [4409, 'its session ended']]) {
  test(`an editor disconnected because ${why} reconnects, catches up and keeps its typing`, () => {
    const { server, FakeSocket } = fakeServer()
    const a = editor(server, FakeSocket)
    const b = editor(server, FakeSocket)
    server.flush()
    a.type(0, 'A')
    server.queue.length = 0 // the push never got through
    server.sockets[0].drop(code)
    b.type(8, 'B')
    server.flush()
    assert.equal(a.events.some(([kind]) => kind === 'end'), false)
    a.timers.runAll() // reconnect
    server.flush()
    assert.equal(server.text.toString(), 'Aone\ntwo\nB')
    assert.equal(a.text(), server.text.toString())
    assert.equal(a.doc.pending(), false)
  })
}

test('typing never confirmed on a connection that looks open is resent on a fresh one', () => {
  const { server, FakeSocket } = fakeServer()
  let clock = 0
  const a = editor(server, FakeSocket, { now: () => clock })
  server.flush()
  server.blackhole = true // pushes vanish: the connection is not working
  a.type(0, 'A')
  server.flush()
  const stall = () => a.timers.pending.find(entry => entry.ms === 5_000)
  clock = STALL_RECONNECT_MS
  stall().fn()
  a.timers.pending.splice(a.timers.pending.indexOf(stall()), 1)
  assert.equal(server.sockets.length, 2) // a fresh connection
  assert.equal(server.sockets[0].closed, true)
  server.blackhole = false
  server.flush()
  assert.equal(server.text.toString(), 'Aone\ntwo\n')
  assert.equal(a.doc.pending(), false)
  assert.equal(a.events.some(([kind]) => kind === 'end'), false)
})

test('typing unconfirmed for a minute is handed to the ordinary save, never left on Typing', () => {
  const { server, FakeSocket } = fakeServer()
  let clock = 0
  const a = editor(server, FakeSocket, { now: () => clock })
  server.flush()
  server.blackhole = true
  a.type(0, 'A')
  server.flush()
  for (clock = 5_000; clock <= STALL_HANDOFF_MS; clock += 5_000) {
    const stall = a.timers.pending.find(entry => entry.ms === 5_000)
    a.timers.pending.splice(a.timers.pending.indexOf(stall), 1)
    stall.fn()
    server.flush()
  }
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.deepEqual([handoff.reason, handoff.pending, handoff.base, handoff.text],
    ['stalled', true, 'one\ntwo\n', 'Aone\ntwo\n'])
  assert.equal(a.events.filter(([kind]) => kind === 'pending').at(-1)[1], true) // the caller saves it from here
})

test('typing before the first document keeps its place when someone types at the same moment', () => {
  const { server, FakeSocket } = fakeServer('one\ntwo\nthree\n')
  const a = editor(server, FakeSocket, { opened: 'one\ntwo\nthree\n' })
  server.flush()
  const b = editor(server, FakeSocket, { opened: 'one\ntwo\nthree\n' })
  b.type(8, 'THREE', 13) // before its session answered
  server.queue.shift()() // b's connection opens...
  server.queue.shift()() // ...and its document is on the way
  a.type(4, 'X ') // as b joins, a types on line 2
  server.flush()
  assert.equal(server.text.toString(), 'one\nX two\nTHREE\n')
  assert.equal(a.text(), server.text.toString())
  assert.equal(b.text(), server.text.toString())
})

test('an editor too far behind whose typing clashes with the server text hands it to the ordinary save', () => {
  const { server, FakeSocket } = fakeServer('one\ntwo\n')
  const a = editor(server, FakeSocket)
  const b = editor(server, FakeSocket)
  server.flush()
  server.sockets[0].drop()
  a.type(0, 'my ', 3) // replaces "one" offline
  b.type(0, 'ONE', 3) // and so does someone else
  server.flush()
  server.forceReset = true
  a.timers.runAll()
  server.flush()
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.deepEqual([handoff.reason, handoff.base, handoff.text], ['conflict', 'one\ntwo\n', 'my \ntwo\n'])
  assert.equal(server.text.toString(), 'ONE\ntwo\n') // nothing overwritten live
})

test('typing before the first document that clashes with it is handed to the ordinary save', () => {
  const { server, FakeSocket } = fakeServer('one\ntwo\n')
  server.text = Text.of('ONE (theirs)\ntwo\n'.split('\n'))
  const a = editor(server, FakeSocket, { opened: 'one\ntwo\n' })
  a.type(0, 'my ', 3) // replaces "one" before the document arrives
  server.flush()
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.deepEqual([handoff.reason, handoff.base, handoff.text], ['conflict', 'one\ntwo\n', 'my \ntwo\n'])
  assert.equal(server.text.toString(), 'ONE (theirs)\ntwo\n') // nothing overwritten live
})

test('a push refused for good hands its typing to the ordinary save', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  server.blackhole = true
  a.type(0, 'x')
  server.flush()
  server.sockets[0].receive({ type: 'push-result', ok: false, version: 0, refused: 'too_large' })
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.deepEqual([handoff.reason, handoff.pending, handoff.base, handoff.text], ['refused', true, 'one\ntwo\n', 'xone\ntwo\n'])
})

test('a held session keeps the typing it took: only this editor\'s unsent typing is handed back as its own', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  a.type(0, 'x')
  server.flush()
  assert.equal(server.text.toString(), 'xone\ntwo\n') // confirmed, but the file never took it
  a.type(0, 'y') // not sent yet
  server.sockets[0].receive({ type: 'held', code: 'storage_low', message: 'No room.' })
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  // The shared text is the base, so an ordinary save writes only "y", as this person.
  assert.deepEqual(
    [handoff.reason, handoff.pending, handoff.base, handoff.text, handoff.message],
    ['held', true, 'xone\ntwo\n', 'yxone\ntwo\n', 'No room.'],
  )
})

test('a held session with nothing unsent leaves this editor nothing of its own to save', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  a.type(0, 'x')
  server.flush()
  server.sockets[0].receive({ type: 'held', code: 'storage_low', message: 'No room.' })
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.equal(handoff.text, handoff.base)
})

test('a push refused because the session is held ends as held, never as an ordinary refusal', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  a.type(0, 'x')
  server.flush()
  a.type(0, 'y')
  // The push-result can arrive before the session's own notice.
  server.sockets[0].receive({ type: 'push-result', ok: false, version: server.version, refused: 'held', message: 'No room.' })
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.deepEqual(
    [handoff.reason, handoff.base, handoff.text, handoff.message],
    ['held', 'xone\ntwo\n', 'yxone\ntwo\n', 'No room.'],
  )
})

test('an editor told the session is held before its text does not join it', () => {
  const { server, FakeSocket } = fakeServer()
  server.handle = (socket, message) => {
    if (message.type === 'hello') server.deliver(socket, { type: 'held', code: 'storage_low', message: 'No room.' })
  }
  const a = editor(server, FakeSocket, { opened: 'one\ntwo\n' })
  a.type(0, 'x')
  server.flush()
  assert.equal(a.events.some(([kind]) => kind === 'up'), false)
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  // What it opened with is the base: only its own typing is on top.
  assert.deepEqual([handoff.reason, handoff.base, handoff.text], ['held', 'one\ntwo\n', 'xone\ntwo\n'])
})

test('a deleted file ends co-editing, handing back its typing', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  server.sockets[0].drop(4410)
  const [, handoff] = a.events.find(([kind]) => kind === 'end')
  assert.equal(handoff.reason, 'deleted')
  assert.equal(a.timers.pending.length, 0)
})

test('a co-editing editor follows the session to exact lines and keeps them', () => {
  // The server holds a mixed file exactly and says so.
  const text = 'one\r\ntwo\n'
  let socket = null
  class FakeSocket {
    constructor() { socket = this; queueMicrotask(() => this.onopen?.()) }
    send() {}
    close() { this.closed = true }
  }
  let state = EditorState.create({ doc: 'one\ntwo\n' }) // opened normalized, an older page's view
  let style = 'lf'
  const replaced = []
  const host = {
    state: () => state,
    dispatch: spec => { state = state.update(spec).state },
    enable: extension => { state = EditorState.create({ doc: state.doc, extensions: [extension] }) },
    lineBreakChanges: next => exactLines(next) !== exactLines(style),
    replace: (doc, extension, next) => {
      style = next
      replaced.push(next)
      state = EditorState.create({ doc, extensions: [extension, ...(exactLines(next) ? [EditorState.lineSeparator.of('\n')] : [])] })
    },
  }
  openLiveDocument({ url: 'ws://x/api/projects/p/document', token: () => 't', path: 'n.txt', host, opened: 'one\ntwo\n',
    WebSocketImpl: FakeSocket, setTimer: () => null, clearTimer: () => {} })
  return new Promise(resolve => queueMicrotask(() => {
    socket.onmessage({ data: JSON.stringify({ type: 'doc', version: 0, text, line_break: 'mixed' }) })
    assert.deepEqual(replaced, ['mixed'])
    assert.equal(state.doc.toString(), text)
    resolve()
  }))
})

// -- presence -------------------------------------------------------------------------

test('the cursor goes out at the synced version, without typing the server has not seen', () => {
  const { server, FakeSocket } = fakeServer()
  const sent = []
  const original = server.handle
  server.handle = (socket, message) => { sent.push(message); original(socket, message) }
  const a = editor(server, FakeSocket)
  server.flush()
  a.timers.runAll()
  server.flush()
  assert.deepEqual(sent.filter(m => m.type === 'cursor').at(-1), { type: 'cursor', version: 0, anchor: 0, head: 0 })
  server.blackhole = true // the next push is not answered yet
  a.type(0, 'AB') // the caret ends after "AB" in this editor
  a.timers.pending.filter(entry => entry.ms === 120).forEach(entry => entry.fn())
  server.flush()
  // The server has not seen "AB": the caret is where it was typed.
  assert.deepEqual(sent.filter(m => m.type === 'cursor').at(-1), { type: 'cursor', version: 0, anchor: 0, head: 0 })
})

test('others appear with their cursors carried over this editor’s unconfirmed typing, itself left out', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  const socket = server.sockets[0]
  socket.receive({ type: 'doc', version: 0, text: 'one\ntwo\n', you: 7 })
  server.blackhole = true
  a.type(0, 'AB')
  server.flush()
  socket.receive({ type: 'peers', version: 0, peers: [
    { id: 7, actor: 'owner', name: 'Me' },
    { id: 9, actor: 'member:1', name: 'Mo', anchor: 4, head: 7 },
  ] })
  assert.deepEqual(a.peers.at(-1), [{ id: 9, actor: 'member:1', name: 'Mo', anchor: 6, head: 9 }])
})

test('a list from another version keeps names but not positions', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  server.sockets[0].receive({ type: 'peers', version: 5, peers: [{ id: 9, actor: 'member:1', name: 'Mo', anchor: 1, head: 1 }] })
  assert.deepEqual(a.peers.at(-1), [{ id: 9, actor: 'member:1', name: 'Mo' }])
})

test('changes from others do not send this editor’s cursor again', () => {
  const { server, FakeSocket } = fakeServer()
  const sent = []
  const original = server.handle
  server.handle = (socket, message) => { if (socket === server.sockets[0]) sent.push(message); original(socket, message) }
  const a = editor(server, FakeSocket)
  const b = editor(server, FakeSocket)
  server.flush()
  a.timers.runAll()
  server.flush()
  const before = sent.filter(m => m.type === 'cursor').length
  b.type(8, 'B')
  server.flush()
  a.timers.runAll()
  server.flush()
  assert.equal(sent.filter(m => m.type === 'cursor').length, before)
})

test('the same person’s other tabs are not listed as others', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  const socket = server.sockets[0]
  socket.receive({ type: 'doc', version: 0, text: 'one\ntwo\n', you: 7, actor: 'owner' })
  socket.receive({ type: 'peers', version: 0, peers: [
    { id: 7, actor: 'owner', name: 'Me' },
    { id: 8, actor: 'owner', name: 'Me', anchor: 0, head: 0 }, // another tab of mine
    { id: 9, actor: 'member:1', name: 'Mo', anchor: 1, head: 1 },
  ] })
  assert.deepEqual(a.peers.at(-1), [{ id: 9, actor: 'member:1', name: 'Mo', anchor: 1, head: 1 }])
})

// A server that answers every cursor with the list, as text_sessions.py does.
function countingCursors(server) {
  const cursors = []
  const original = server.handle
  server.handle = (socket, message) => {
    if (message.type === 'cursor') {
      cursors.push({ socket, ...message })
      server.deliver(socket, { type: 'peers', version: server.version, peers: [
        { id: 9, actor: 'member:1', name: 'Mo', anchor: 1, head: 1 },
      ] })
    }
    original(socket, message)
  }
  return cursors
}

test('after a reconnect the cursor goes out again on the new connection', () => {
  const { server, FakeSocket } = fakeServer()
  const cursors = countingCursors(server)
  const a = editor(server, FakeSocket)
  server.flush()
  a.timers.runAll()
  server.flush()
  assert.equal(cursors.filter(c => c.socket === server.sockets[0]).length, 1)
  server.sockets[0].drop(4409) // its session ended
  a.timers.runAll() // reconnect
  server.flush()
  a.timers.runAll()
  server.flush()
  assert.equal(cursors.filter(c => c.socket === server.sockets[1]).length, 1)
})

test('an editor reset from far behind sends its cursor again, and everyone shows again', () => {
  const { server, FakeSocket } = fakeServer()
  const cursors = countingCursors(server)
  const a = editor(server, FakeSocket)
  const b = editor(server, FakeSocket)
  server.flush()
  a.timers.runAll()
  server.flush()
  const before = cursors.filter(c => c.socket === server.sockets[0]).length
  b.type(0, 'B')
  server.flush()
  a.peers.length = 0
  server.sockets[0].receive({ type: 'reset', version: server.version, text: server.text.toString() })
  a.timers.runAll()
  server.flush()
  const after = cursors.filter(c => c.socket === server.sockets[0])
  assert.equal(after.length, before + 1)
  assert.equal(after.at(-1).version, server.version)
  assert.deepEqual(a.peers.at(-1), [{ id: 9, actor: 'member:1', name: 'Mo', anchor: 1, head: 1 }])
})

// The editor builds openLiveDocument's options itself, so a connection option
// the page supplies (ProjectFinder's `live`) must be forwarded by name, or it
// silently falls back to a default: renewToken once fell back to `token`.
test('the code editor forwards every connection option the page gives it', async () => {
  const { readFileSync } = await import('node:fs')
  const editor = readFileSync(new URL('../../components/Projects/CodeEditor.jsx', import.meta.url), 'utf8')
  const call = editor.slice(editor.indexOf('openLiveDocument({'), editor.indexOf('host: editorRef.current.liveHost'))
  for (const option of ['url', 'token', 'renewToken', 'path']) {
    assert.match(call, new RegExp(`\\b${option}: options\\.${option},`), option)
  }
})

test('typing from before the session answered is reported unconfirmed again once it is up', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  a.type(0, 'early\n')
  assert.deepEqual(a.events, [['pending', true]])
  while (!a.events.some(([what]) => what === 'up')) server.queue.shift()()
  assert.deepEqual(a.events.slice(1), [['up', 'early\none\ntwo\n'], ['pending', true]])
  server.flush()
  assert.deepEqual(a.events.at(-1), ['pending', false])
})

test('an editor that closed can end its session at once, handing back what was not confirmed', () => {
  const { server, FakeSocket } = fakeServer()
  const a = editor(server, FakeSocket)
  server.flush()
  a.type(0, 'mine\n')
  assert.equal(a.doc.confirmed(), 'one\ntwo\n')
  a.doc.detach()
  a.doc.stop()
  a.doc.stop()
  assert.deepEqual(a.events.filter(([what]) => what === 'end'), [
    ['end', { reason: 'closed', pending: true, base: 'one\ntwo\n', text: 'mine\none\ntwo\n' }],
  ])
  assert.equal(server.sockets[0].closed, true)
})

test('a newer version reaching the editor before its session is what typing is based on', () => {
  const { server, FakeSocket } = fakeServer('one\ntwo\nthree\n')
  let opened = 'one\ntwo\nthree\n'
  const a = editor(server, FakeSocket, { opened, tokens: { opened: () => opened } })
  // The file as it was read again, before the session wrote its last line.
  opened = 'one\ntwo\n'
  a.type(8, '', 14)
  server.flush()
  assert.equal(a.text(), 'one\ntwo\nthree\n')
  assert.equal(server.text.toString(), 'one\ntwo\nthree\n', 'not taken for a deletion')
})
