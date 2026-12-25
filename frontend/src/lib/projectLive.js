// Keeping a project's screens current as it changes, whoever changed it.
//
// The owner's screens hear about their own projects on the system event
// stream (Shell.jsx). A member (MemberProject) follows the project's change
// stream instead (routes/project_change_stream), relayed through their own
// Möbius for a remote project (routes/remote_projects `changes/stream`).
// Both name the same things: file changes from the change log, and
// `touched` topics for what is not a file (backend project_feed.TOPICS).
import { BASE, getToken, remoteProjectInvite } from '../api/client.js'
import { projectQueries } from '../hooks/queries.js'
import { guestChatsKey, memberChatsKey } from './projectGuestChats.js'

const RETRY_MIN_MS = 1_000
const RETRY_MAX_MS = 30_000
// Close codes (routes/project_change_stream): the access a connection said
// hello with ended, or a hello was refused.
const ACCESS_ENDED = 4403
const HELLO_REFUSED = 4401

// Read again, so that the read that lands starts after what was observed.
// TanStack would reuse a read already in flight that has no data yet, and
// that read may have taken its snapshot before the change: it is cancelled
// and started over instead. Hints that arrive while one of these reads is in
// flight do not cancel it (a steady stream of them would keep any read from
// ever landing): they wait for it and then share one more read, which starts
// after all of them.
const rereads = new WeakMap()

function readAfter(queryClient, filter) {
  let running = rereads.get(queryClient)
  if (!running) rereads.set(queryClient, running = new Map())
  const key = JSON.stringify([filter.queryKey, !!filter.exact])
  const current = running.get(key)
  if (current) { current.again = true; return }
  const read = { again: false }
  running.set(key, read)
  void queryClient.cancelQueries(filter)
    .then(() => queryClient.invalidateQueries(filter))
    .finally(() => {
      running.delete(key)
      if (read.again) readAfter(queryClient, filter)
    })
}

function topicFilters(id, topic) {
  if (topic === 'chats') {
    return [
      { queryKey: guestChatsKey(id) },
      { queryKey: memberChatsKey(id) },
      { queryKey: projectQueries.keys.chats(id), exact: true },
    ]
  }
  if (topic === 'members') return [{ queryKey: ['projects', 'collaboration', id] }]
  if (topic === 'history') return [{ queryKey: ['projects', 'history', id] }]
  if (topic === 'results') return [{ queryKey: projectQueries.keys.artifacts(id) }]
  return []
}

// What a stream cannot replay: only files have a durable cursor.
const UNVERSIONED_TOPICS = ['chats', 'history', 'members', 'results']

// Read again what `topics` name (backend project_feed.TOPICS).
export function refreshProjectTopics(queryClient, projectId, topics) {
  const id = String(projectId)
  for (const topic of Array.isArray(topics) ? topics : []) {
    for (const filter of topicFilters(id, topic)) readAfter(queryClient, filter)
  }
}

// Knowledge files and their manifest are project files too: after anyone's
// change, an open Knowledge editor learns of it before its own Save would be
// refused (a draft stays on the revision it was typed on). The owner's
// change events (Shell) and a member's change stream both call this.
export function refreshProjectKnowledge(queryClient, projectId) {
  const id = String(projectId)
  readAfter(queryClient, { queryKey: ['projects', 'knowledge-file', id] })
  readAfter(queryClient, { queryKey: ['projects', 'knowledge', id] })
}

// Read again, from now, what a stream that just registered cannot replay
// (and, on its very first answer, the files read before it registered).
function rereadSince(queryClient, projectId, { files = false } = {}) {
  refreshProjectTopics(queryClient, projectId, UNVERSIONED_TOPICS)
  if (files) readAfter(queryClient, { queryKey: ['projects', 'files', String(projectId)] })
}

// Read the project's files again after `changes` (change-log entries), and
// tell an open editor (ProjectFinder listens for `mobius:project-change`).
// `truncated`: too much changed to list, so everything is read again.
export function applyProjectChanges(queryClient, projectId, changes, { truncated = false } = {}) {
  const id = String(projectId)
  const list = Array.isArray(changes) ? changes : []
  if (!truncated && list.length === 0) return
  readAfter(queryClient, { queryKey: ['projects', 'files', id] })
  refreshProjectKnowledge(queryClient, id)
  readAfter(queryClient, { queryKey: ['projects', 'git', id] })
  readAfter(queryClient, { queryKey: ['projects', 'artwork', id] })
  // A result's "out of date" follows its files.
  readAfter(queryClient, { queryKey: projectQueries.keys.artifacts(id) })
  // A finished agent turn may have retitled its chat.
  if (truncated || list.some(change => change?.kind === 'agent_run_completed')) {
    refreshProjectTopics(queryClient, id, ['chats'])
  }
  const events = truncated ? [null] : list
  for (const change of events) {
    window.dispatchEvent(new CustomEvent('mobius:project-change', {
      detail: { type: 'project_file_changed', projectId: id, change },
    }))
  }
}

// The change stream a member follows: a remote project's through this
// Möbius's relay, a project of this Möbius (a link member's tab) directly.
export function projectFeedUrl(projectId, location = globalThis.location, base = BASE) {
  const invite = remoteProjectInvite(projectId)
  const scheme = location?.protocol === 'https:' ? 'wss:' : 'ws:'
  const path = invite
    ? `/api/remote-projects/${encodeURIComponent(invite)}/changes/stream`
    : `/api/projects/${encodeURIComponent(String(projectId))}/changes/stream`
  return `${scheme}//${location?.host}${base}${path}`
}

// Follow a project as a member until `stop()`: reconnects after a drop (files
// from the last cursor, chats, members and Results read again, so nothing is
// missed), and stops for good once access ended. A connection holds the pass
// it said hello with, so when that pass runs out after the page renewed it
// (ProjectShare), it follows on at once with the current one from the same
// cursor; only that pass being refused too means access ended. The owner's own
// screens use the system event stream instead.
export function followProject(projectId, queryClient, {
  WebSocketImpl = globalThis.WebSocket,
  token = getToken,
  setTimer = (fn, ms) => window.setTimeout(fn, ms),
  clearTimer = handle => window.clearTimeout(handle),
} = {}) {
  const url = projectFeedUrl(projectId)
  if (typeof WebSocketImpl !== 'function') return { stop() {} }
  let socket = null
  let timer = null
  let stopped = false
  let cursor = null
  let retryMs = RETRY_MIN_MS

  const onFrame = (raw, connection) => {
    let frame
    try { frame = JSON.parse(raw) } catch { return }
    if (!frame || typeof frame !== 'object') return
    if (frame.type === 'changes') {
      const first = cursor === null
      const subscribed = !connection.answered
      connection.answered = true
      const next = Number(frame.cursor)
      if (Number.isFinite(next)) cursor = Math.max(cursor ?? 0, next)
      retryMs = RETRY_MIN_MS
      // Touches are not replayed: one sent before this connection was
      // registered (since the screen first loaded, or while it was away)
      // would be lost, so each connection's first answer reads them again.
      // The first answer sets where this screen starts reading from: files
      // changed between the screen's first load and it are read again too.
      if (subscribed) rereadSince(queryClient, projectId, { files: first })
      if (!first) applyProjectChanges(queryClient, projectId, frame.changes, { truncated: !!frame.truncated })
    } else if (frame.type === 'touched') {
      refreshProjectTopics(queryClient, projectId, frame.topics)
    } else if (frame.type === 'ended') {
      connection.ended = true
    }
  }

  const currentBearer = async () => {
    try { return await token() } catch { return null }
  }

  // `renewing`: this connection follows on from one whose pass ran out.
  const connect = (renewing = false) => {
    if (stopped) return
    const current = new WebSocketImpl(url)
    const connection = { answered: false, ended: false, bearer: null }
    socket = current
    current.onopen = async () => {
      const bearer = await currentBearer()
      if (socket !== current) return
      if (!bearer) { current.close(); return }
      connection.bearer = bearer
      current.send(JSON.stringify({ type: 'hello', token: bearer, after: cursor }))
    }
    current.onmessage = event => { if (socket === current) onFrame(event.data, connection) }
    current.onclose = async event => {
      if (socket !== current) return
      socket = null
      if (stopped) return
      if (renewing && !connection.answered && event?.code === HELLO_REFUSED) { stopped = true; return }
      if (connection.ended || event?.code === ACCESS_ENDED) {
        const bearer = await currentBearer()
        if (stopped || !bearer || bearer === connection.bearer) { stopped = true; return }
        connect(true)
        return
      }
      timer = setTimer(() => connect(), retryMs)
      retryMs = Math.min(retryMs * 2, RETRY_MAX_MS)
    }
  }

  connect()
  return {
    stop() {
      stopped = true
      clearTimer(timer)
      const current = socket
      socket = null
      try { current?.close() } catch { /* already closed */ }
    },
  }
}
