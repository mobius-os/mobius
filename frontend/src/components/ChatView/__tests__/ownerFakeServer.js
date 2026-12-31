// The server side the owner-block fixtures share (ownerBlock*.fixture.jsx):
// the shell's idle reads, the network's latency, and the server's own event
// order at a turn end and at an answer's commit. That order is recorded from
// the backend (ownerServerTrace.json, by backend/tests/test_owner_turn_trace.py;
// re-record it there), so every mounted test replays what the server sends
// rather than an order chosen per test.
import TRACE from './ownerServerTrace.json'

export const json = (value, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { 'Content-Type': 'application/json' },
})
export const encode = event => new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`)
export const eventStream = start => new Response(new ReadableStream({ start }), {
  headers: { 'Content-Type': 'text/event-stream' },
})
const wait = ms => new Promise(resolve => setTimeout(resolve, ms))

// A response the server builds when the request arrives and the client gets
// `latency` ms later: a read that crosses a commit returns the state before
// it, as a real read does (a stale snapshot).
// `window.ownerFetchesInFlight` counts them, for the harness's `settled`.
export async function respond(build, latency = 20) {
  window.ownerFetchesInFlight = (window.ownerFetchesInFlight || 0) + 1
  try {
    const response = await build()
    await wait(latency)
    return response
  } finally {
    window.ownerFetchesInFlight -= 1
  }
}

// A stream starts sending when it reaches the client, `latency` ms on.
export const respondStream = (open, latency = 20) => respond(async () => {
  await wait(latency)
  return open()
}, 0)

// The rest of the shell's reads, as an idle account answers them; null for
// a path the fixture serves itself.
export function shellRead(path) {
  if (/\/activity$/.test(path)) return json({ events: [], next_before: null })
  if (/\/compact-progress$/.test(path)) return json({ progress: null })
  if (path.startsWith('/api/apps/chat-artifacts/')) return json([])
  if (['/api/apps/', '/api/projects', '/api/projects/templates', '/api/shared-apps', '/api/apps/schedules'].includes(path)) return json([])
  if (path === '/api/notifications/unread-count' || path === '/api/notifications/new-count') return json({ count: 0 })
  if (path === '/api/version') return json({ version: 'test', serving_source: 'platform', frontend_source: 'platform' })
  if (path === '/api/ready') return json({ ready: true, boot_id: 'boot-1' })
  if (path === '/api/owner/walkthrough') return json({ completed: true })
  if (path === '/api/auth/providers/status') return json({ providers: [] })
  if (path === '/api/models') return json({ providers: [], models: [] })
  // Enough of Settings for it to paint over the chat panes.
  if (path === '/api/platform/auto-update') return json({ schedule: { enabled: false, timezone: 'UTC' }, next_run: null })
  return null
}

// The shell's system stream; `system.send(event)` publishes on it and
// `system.drop()` cuts it, as a platform restart does.
export function systemStream() {
  let controller = null
  // A subscription after a drop is a new one.
  let subscription = 1
  return {
    open: () => eventStream(stream => {
      controller = stream
      stream.enqueue(encode({ type: 'system_stream_open', subscriptionId: `sub-${subscription}` }))
    }),
    send: event => controller?.enqueue(encode(event)),
    drop() {
      try { controller?.error(new TypeError('network error')) } catch {}
      controller = null
      subscription += 1
    },
  }
}

// One recorded event, filled with the fixture's data. Events reach the page
// a task apart, so its reads and renders interleave as over two connections.
function emit(step, server) {
  const { chatId } = server
  if (step.type === 'chat_owner_input_changed') {
    const kind = server.projection().requests.some(entry => !entry.muted) ? 'question' : null
    server.system({ type: step.type, chatId, inputKind: kind })
  } else if (step.type === 'chat_wait_changed') {
    server.system({ type: step.type, chatId, chat_id: chatId, source: step.source })
  } else if (step.type === 'chat_run_started' || step.type === 'chat_run_finished') {
    server.system({ type: step.type, chatId, chat_id: chatId, run_id: server.runId })
  } else if (step.type === 'owner_requests_changed') {
    server.chat({ type: step.type, ...server.projection() })
  } else if (step.type === 'done') {
    server.chat({ type: 'done', run_ended_ts: server.endedAt })
    server.closeStream()
  }
}

/** Time between the server's events: none, or `window.eventLag` ms, which
 * holds each state between two of them on screen as a slow connection does. */
const eventLag = () => window.eventLag || 0

/** A turn ends, in the server's order. `server` is the fixture's side of it:
 * `shows` (the turn asked or reworded something the owner has not been
 * shown), `show()` (the show step's commit), `finish()` (the run's close: its
 * reply saved with its end time, the block site moved to it, and the
 * projection version bumped, since every site move bumps it), `projection()`, `chat(event)`
 * and `system(event)` (the two streams), `closeStream()`, `chatId`, `runId`
 * and `endedAt`. Resolves once every event is out. */
export async function replayTurnEnd(server) {
  const moment = server.shows ? 'turn_end_shows_new'
    : server.projection().requests.length ? 'turn_end_keeps_open' : 'turn_end_nothing_open'
  if (server.shows) server.show()
  let finished = false
  for (const step of TRACE[moment]) {
    if (step.at.reply_saved && !finished) {
      server.finish()
      finished = true
    }
    emit(step, server)
    await wait(eventLag())
  }
  if (!finished) server.finish()
}

/** An answer's commit publishes on the system stream before its 202. */
export async function replayAnswerCommit(server) {
  for (const step of TRACE.answer_commit) {
    if (step.channel === 'http') break
    emit(step, server)
    await wait(eventLag())
  }
}
