/** Browser fixture: two real Projects editors co-editing one file through
 * liveDocument.js, with a small in-page stand-in for the server's session
 * (`/api/projects/<id>/document`) instead of a network. Messages to an editor
 * can be held and then delivered at a chosen moment. */
import { ChangeSet, Text } from '@codemirror/state'
import { createCodeEditor } from '../../components/Projects/codeEditorSetup.js'
import { openLiveDocument } from '../liveDocument.js'

const session = { doc: Text.of(['']), updates: [], cursors: new Map(), sockets: new Set() }
const version = () => session.updates.length
const mapPos = (pos, from) => {
  for (const update of session.updates.slice(from)) pos = update.changes.mapPos(pos)
  return pos
}
const peers = () => ({
  type: 'peers',
  version: version(),
  peers: [...session.sockets].map(socket => {
    const cursor = session.cursors.get(socket)
    return { id: socket.id, actor: socket.name, name: socket.name, ...(cursor ? { anchor: mapPos(cursor.anchor, cursor.version), head: mapPos(cursor.head, cursor.version) } : {}) }
  }),
})
const broadcast = message => { for (const socket of session.sockets) socket.receive(message) }
const toJSON = update => ({ clientID: update.clientID, changes: update.changes.toJSON() })

function serve(socket, message) {
  switch (message.type) {
    case 'hello':
      session.sockets.add(socket)
      socket.receive({ type: 'doc', text: session.doc.toString(), version: version(), you: socket.id, actor: socket.name, line_break: 'lf' })
      broadcast(peers())
      break
    case 'pull':
      socket.receive({ type: 'updates', version: version(), updates: session.updates.slice(message.version).map(toJSON) })
      break
    case 'push': {
      if (message.version !== version()) { socket.receive({ type: 'push-result', ok: false, version: version() }); break }
      const updates = message.updates.map(({ clientID, changes }) => ({ clientID, changes: ChangeSet.fromJSON(changes) }))
      for (const update of updates) { session.doc = update.changes.apply(session.doc); session.updates.push(update) }
      socket.receive({ type: 'push-result', ok: true, version: version() })
      broadcast({ type: 'updates', version: version(), updates: updates.map(toJSON) })
      break
    }
    case 'cursor':
      session.cursors.set(socket, message)
      broadcast(peers())
      break
    default:
  }
}

const sockets = {}
let nextId = 1
// Each editor's connection, named after its person. Messages arrive a task
// later, as from a real socket; `hold()` keeps them until `deliver()`.
function socketFor(name) {
  return class FakeSocket {
    constructor() {
      this.id = nextId++
      this.name = name
      this.held = null
      sockets[name] = this
      setTimeout(() => this.onopen?.())
    }
    send(data) { setTimeout(() => serve(this, JSON.parse(data))) }
    receive(message) {
      const data = JSON.stringify(message)
      if (this.held) this.held.push(data)
      else setTimeout(() => this.onmessage?.({ data }))
    }
    close() { session.sockets.delete(this); session.cursors.delete(this); broadcast(peers()) }
  }
}

const editors = {}
function open(name) {
  const parent = document.createElement('div')
  parent.className = 'editor'
  document.getElementById('root').append(parent)
  const editor = createCodeEditor({ parent, doc: session.doc.toString(), ext: 'txt', label: `${name} edits notes.txt`, languageFor: async () => [], onUpdate: update => live.changed(update) })
  const live = openLiveDocument({
    url: 'ws://fixture.test/document', token: () => 'token', path: 'notes.txt', host: editor.liveHost,
    opened: () => session.doc.toString(), onPeers: list => editor.liveHost.showPeers(list), WebSocketImpl: socketFor(name),
  })
  editors[name] = editor
}

session.doc = Text.of(['Alice shared save'])
open('Alice')
open('Bob')

window.liveFixture = {
  text: name => editors[name].view.state.doc.toString(),
  server: () => session.doc.toString(),
  peerCarets: name => editors[name].view.contentDOM.querySelectorAll('.cm-peer-caret').length,
  // Move this person's caret in their editor, as an arrow key would.
  moveCaret: (name, pos) => editors[name].view.dispatch({ selection: { anchor: pos }, userEvent: 'select' }),
  hold: name => { sockets[name].held = [] },
  waiting: name => sockets[name].held?.map(data => JSON.parse(data).type) ?? [],
  // Hand over what was held, all at once and right now.
  deliver: name => {
    const socket = sockets[name]
    const held = socket.held ?? []
    socket.held = null
    for (const data of held) socket.onmessage?.({ data })
  },
}
