// The server side a mounted shell fixture shares: the shell's idle reads, the
// network's latency, and the system stream a platform restart cuts.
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
