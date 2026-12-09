// Co-editing one file: this editor and everyone else's type into the
// server's session for it (`/api/projects/<id>/document`), through
// CodeMirror's collaboration protocol (@codemirror/collab).
//
// The server orders every change and stores it before confirming it, so
// typing is safe once confirmed (`pending` false). Unconfirmed typing stays
// in the editor and is sent again after a dropped connection; changes others
// made meanwhile are rebased under it. A change the server accepted but whose
// confirmation was lost comes back with this editor's own label and counts as
// confirmed, never as a second change. If co-editing cannot continue (the
// file cannot be co-edited, access ended, the connection stays down), `onEnd`
// hands back the text and what it was typed on, and the caller saves it the
// ordinary way, which combines it with the file line by line.
//
// Presence: this editor's cursor goes to the server as it moves (at the
// version it has, its own unconfirmed typing taken out), and everyone else's
// arrives as `peers` (`onPeers`), with positions in this editor's text.

import { collab, getSyncedVersion, receiveUpdates, sendableUpdates } from '@codemirror/collab'
import { ChangeSet, EditorState, Text, Transaction } from '@codemirror/state'
import { exactLines } from './lineBreaks.js'
import { mergeText } from './textMerge.js'

export const LIVE_RETRY_MIN_MS = 500
export const LIVE_RETRY_MAX_MS = 10_000
// Connections refused this many times in a row before the first document
// arrived mean the server does not offer co-editing.
const GIVE_UP_AFTER = 4
// Closed for good, and why, as the caller learns it. 4400: a message the
// server could not take; 4401/4403: access ended; 4404: this file is edited
// the ordinary way; 4410: the file was deleted.
const FINAL_REASONS = { 4400: 'unavailable', 4401: 'ended', 4403: 'ended', 4404: 'unavailable', 4410: 'deleted' }
// How long a closed editor keeps its connection to get unconfirmed typing confirmed.
const FLUSH_MS = 15_000
// Typing unconfirmed this long means the connection is not working even if
// it looks open: start a fresh one (it catches up and sends the typing again).
export const STALL_RECONNECT_MS = 15_000
// Still unconfirmed after this long: stop co-editing this file and hand the
// typing to the ordinary save, so the editor never stays on "Typing…".
export const STALL_HANDOFF_MS = 60_000
const STALL_CHECK_MS = 5_000
// A moving cursor is sent at most this often.
const CURSOR_MS = 120

function textOf(value) { return Text.of(value.split('\n')) }

/**
 * Follow one file's session.
 *
 * `host` is the editor: `{ state(), dispatch(spec), enable(extension),
 * replace(text, extension, lineBreak), lineBreakChanges?(lineBreak) }`,
 * where `enable` adds the collaboration extension in place and `replace`
 * starts a fresh state with it. `opened` is the text the editor was opened
 * with (what typing before the session answered was based on).
 */
export function openLiveDocument({
  url, token, path, host, opened,
  onUp = () => {}, onPending = () => {}, onEnd = () => {}, onPeers = () => {},
  WebSocketImpl = globalThis.WebSocket,
  setTimer = (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimer = id => globalThis.clearTimeout(id),
  now = () => Date.now(),
}) {
  let editor = host
  let socket = null
  let open = false
  let enabled = false
  let mirror = null // the server's text at the synced version
  let inFlight = false
  let awaiting = null // the version to reach before pushing again
  let pushedOn = null
  let retryTimer = null
  let retryMs = LIVE_RETRY_MIN_MS
  let refused = 0
  let timer = null
  let finished = false
  let flushTimer = null
  let lastPending = null
  let pendingSince = null
  let lastFreshStart = null
  let stallTimer = null
  let you = null
  let lastCursor = null
  let cursorTimer = null

  const state = () => editor.state()
  const currentText = () => state().doc.toString()
  const pending = () => (enabled ? sendableUpdates(state()).length > 0 : currentText() !== opened)
  const report = () => {
    const waiting = pending()
    if (waiting !== lastPending) { lastPending = waiting; onPending(waiting) }
    if (waiting && pendingSince === null) {
      pendingSince = now()
      watchStall()
    } else if (!waiting) {
      pendingSince = null
    }
    if (!waiting && flushTimer !== null) finish('closed')
  }
  const watchStall = () => {
    if (stallTimer !== null || finished) return
    stallTimer = setTimer(() => {
      stallTimer = null
      if (finished || pendingSince === null) return
      const waited = now() - pendingSince
      if (waited >= STALL_HANDOFF_MS) { finish('stalled'); return }
      if (waited >= STALL_RECONNECT_MS && (lastFreshStart === null || now() - lastFreshStart >= STALL_RECONNECT_MS)) {
        freshStart()
      }
      watchStall()
    }, STALL_CHECK_MS)
  }
  const send = message => { if (open) socket.send(JSON.stringify(message)) }

  // This editor's own typing not yet confirmed, as one change set (or null).
  const unconfirmedChanges = () => sendableUpdates(state())
    .reduce((all, update) => (all ? all.compose(update.changes) : update.changes), null)
  const sendCursor = () => {
    if (!enabled || !open) return
    let { anchor, head } = state().selection.main
    const unconfirmed = unconfirmedChanges()
    if (unconfirmed) {
      // At the synced version: without the typing the server has not seen.
      const back = unconfirmed.invertedDesc
      anchor = back.mapPos(anchor)
      head = back.mapPos(head)
    }
    const version = getSyncedVersion(state())
    const key = `${version}:${anchor}:${head}`
    if (key === lastCursor) return
    lastCursor = key
    send({ type: 'cursor', version, anchor, head })
  }
  const cursorSoon = () => {
    if (cursorTimer !== null || finished) return
    cursorTimer = setTimer(() => { cursorTimer = null; sendCursor() }, CURSOR_MS)
  }
  // Everyone else here, with positions carried from the synced version over
  // this editor's unconfirmed typing. A list from another version keeps its
  // names only (its positions arrive again with the next move).
  const showPeers = message => {
    const current = message.version === getSyncedVersion(state())
    const unconfirmed = current ? unconfirmedChanges() : null
    const at = position => (unconfirmed ? unconfirmed.mapPos(position) : position)
    onPeers(message.peers.filter(peer => peer.id !== you).map(({ id, actor, name, anchor, head }) => (
      current && Number.isInteger(anchor) && Number.isInteger(head)
        ? { id, actor, name, anchor: at(anchor), head: at(head) }
        : { id, actor, name }
    )))
  }

  // `override`: what to hand back instead of the editor's own state.
  const finish = (reason, override = null) => {
    if (finished) return
    finished = true
    clearTimer(timer)
    clearTimer(retryTimer)
    if (stallTimer !== null) clearTimer(stallTimer)
    if (flushTimer !== null) clearTimer(flushTimer)
    if (cursorTimer !== null) clearTimer(cursorTimer)
    onPeers([])
    const handoff = override ? { reason, pending: true, ...override } : {
      reason,
      pending: pending(),
      // What the typing not yet confirmed was made on, and the text with it.
      base: mirror ? mirror.toString() : opened,
      text: currentText(),
    }
    if (socket) {
      const closing = socket
      socket = null
      open = false
      try { closing.close() } catch { /* already closed */ }
    }
    onEnd(handoff)
  }

  const push = () => {
    if (!enabled || !open || inFlight || awaiting !== null) return
    const updates = sendableUpdates(state())
    if (!updates.length) return
    const version = getSyncedVersion(state())
    inFlight = true
    pushedOn = version
    awaiting = version + updates.length
    send({
      type: 'push',
      version,
      updates: updates.map(update => ({ clientID: update.clientID, changes: update.changes.toJSON() })),
    })
  }

  const collabFor = version => collab({ startVersion: version })

  // The first document: co-editing starts from the server's text and
  // version, never from the possibly older text this editor opened with.
  // Typing made before it arrived is put on top; typing that changed the
  // same lines as someone else meanwhile goes to an ordinary save instead,
  // which keeps both versions and tells the person replaced.
  // `lineBreak`: the file's line-break style as the server keeps it
  // (lineBreaks.js); the editor follows it.
  const join = (text, version, lineBreak) => {
    const mine = currentText()
    const merge = mine === text ? null : mergeText(opened, mine, text)
    if (merge && merge.clashes.length) {
      finish('conflict', { base: opened, text: mine })
      return
    }
    mirror = textOf(text)
    const newLines = editor.lineBreakChanges?.(lineBreak) ?? false
    if (!merge && !newLines) {
      editor.enable(collabFor(version))
    } else {
      editor.replace(text, collabFor(version), lineBreak)
      if (merge && merge.text !== text) editor.dispatch({ changes: { from: 0, to: text.length, insert: merge.text } })
    }
    enabled = true
    onUp(currentText())
    cursorSoon()
  }

  // Too far behind: start again from the server's text and put unconfirmed typing on top.
  const reset = (text, version, lineBreak) => {
    const mine = currentText()
    const base = mirror ? mirror.toString() : opened
    const unconfirmed = pending()
    mirror = textOf(text)
    editor.replace(text, collabFor(version), lineBreak)
    if (unconfirmed) {
      const merged = mergeText(base, mine, text).text
      if (merged !== text) editor.dispatch({ changes: { from: 0, to: text.length, insert: merged } })
    }
    awaiting = null
  }

  const receive = message => {
    const synced = getSyncedVersion(state())
    const start = message.version - message.updates.length
    if (message.version <= synced) return
    if (start > synced) { send({ type: 'pull', version: synced }); return }
    const updates = message.updates.slice(synced - start).map(update => ({
      clientID: update.clientID,
      changes: ChangeSet.fromJSON(update.changes),
    }))
    for (const update of updates) mirror = update.changes.apply(mirror)
    const waiting = sendableUpdates(state()).length
    editor.dispatch(receiveUpdates(state(), updates))
    if (awaiting !== null && getSyncedVersion(state()) >= awaiting) awaiting = null
    // Own typing confirmed: others now see the cursor after it.
    if (sendableUpdates(state()).length < waiting) cursorSoon()
  }

  const onMessage = event => {
    let message = null
    try { message = JSON.parse(event.data) } catch { return }
    switch (message?.type) {
      case 'doc':
        refused = 0
        retryMs = LIVE_RETRY_MIN_MS
        you = message.you ?? null
        lastCursor = null
        if (!enabled) join(message.text, message.version, message.line_break)
        else send({ type: 'pull', version: getSyncedVersion(state()) })
        break
      case 'updates':
        if (enabled) receive(message)
        break
      case 'reset':
        if (enabled) reset(message.text, message.version, message.line_break)
        break
      case 'peers':
        if (enabled) showPeers(message)
        return
      case 'push-result':
        inFlight = false
        if (!message.ok && message.refused) {
          // Refused for good (too large, or a label someone else uses): the
          // ordinary save takes the typing.
          finish('refused')
          return
        }
        if (!message.ok) {
          if (message.version > pushedOn) {
            // Others' changes it was missing are on their way: send again after them.
            awaiting = getSyncedVersion(state()) >= message.version ? null : message.version
          } else {
            // Refused as it was: try again later rather than at once.
            awaiting = message.version
            clearTimer(retryTimer)
            retryTimer = setTimer(() => { awaiting = null; push(); report() }, LIVE_RETRY_MAX_MS)
          }
        }
        break
      case 'unavailable':
        finish('unavailable')
        return
      case 'ended':
        finish('ended')
        return
      default:
        return
    }
    push()
    report()
  }

  // Leave a connection that is not delivering and open a new one at once.
  const freshStart = () => {
    lastFreshStart = now()
    const stale = socket
    socket = null
    open = false
    inFlight = false
    awaiting = null
    if (stale) { try { stale.close() } catch { /* already closed */ } }
    clearTimer(timer)
    connect()
  }

  const connect = () => {
    if (finished || typeof WebSocketImpl !== 'function') { finish('unavailable'); return }
    const current = new WebSocketImpl(url)
    socket = current
    current.onopen = () => {
      if (socket !== current) return
      open = true
      current.send(JSON.stringify({ type: 'hello', token: token(), path }))
    }
    current.onmessage = event => { if (socket === current) onMessage(event) }
    current.onclose = event => {
      if (socket !== current) return
      socket = null
      open = false
      inFlight = false
      awaiting = null
      if (finished) return
      if (FINAL_REASONS[event?.code]) { finish(FINAL_REASONS[event.code]); return }
      if (!enabled && ++refused >= GIVE_UP_AFTER) { finish('unavailable'); return }
      if (flushTimer !== null && !enabled) { finish('closed'); return }
      timer = setTimer(connect, retryMs)
      retryMs = Math.min(retryMs * 2, LIVE_RETRY_MAX_MS)
    }
  }

  connect()
  return {
    // The editor changed: send its typing, update the pending state, and
    // share where its cursor went (not for changes that came from others).
    changed(update) {
      push()
      report()
      if (update?.transactions.some(tr => !tr.annotation(Transaction.remote) && (tr.selection || tr.docChanged))) cursorSoon()
    },
    pending,
    // The editor is closing: keep the connection only until its typing is
    // confirmed, then end (handing back anything that never was).
    detach() {
      if (finished) return
      let detached = state()
      editor = {
        state: () => detached,
        dispatch: spec => { detached = detached.update(spec).state },
        enable: extension => { detached = EditorState.create({ doc: detached.doc, extensions: [extension] }) },
        replace: (text, extension, lineBreak) => {
          detached = EditorState.create({ doc: text, extensions: [extension, ...(exactLines(lineBreak) ? [EditorState.lineSeparator.of('\n')] : [])] })
        },
      }
      if (!pending()) { finish('closed'); return }
      flushTimer = setTimer(() => finish('closed'), FLUSH_MS)
      push()
    },
  }
}
