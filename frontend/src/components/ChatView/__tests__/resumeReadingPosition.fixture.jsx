// The real App over an in-page fake backend, opened on a chat whose long
// reply was interrupted and offers Resume, with an unrelated draft and a
// queued message behind it. The Resume request is held until
// `window.acknowledge()`, which records the manual continuation row and
// starts the resumed run, as the server does. All content is invented.
import { json, encode, eventStream, respond, respondStream, shellRead, systemStream } from './fakeShellServer.js'

const CHAT = 'resume-reading'
const answer = Array.from({ length: 28 }, (_, i) => `Paragraph ${i + 1}: A is still answering the original question. ${'Saved partial response. '.repeat(6)}`).join('\n\n')
const messages = [
  { role: 'user', content: 'Original question A', cid: 'original-a', ts: 1788800000100 },
  { id: 'assistant-a', role: 'assistant', ts: 1788800000200, content: answer, blocks: [
    { type: 'text', content: answer },
    { type: 'error', message: 'Interrupted work is ready to resume.', resumable: true },
  ] },
]
const queued = { role: 'user', content: 'Queued B stays behind A', cid: 'queued-b', ts: 1788800000500 }
const chat = { id: CHAT, title: 'Recovery fixture', provider: 'claude', model: null, created_at: '2026-09-08T16:00:00Z', updated_at: '2026-09-08T17:00:00Z', has_messages: true }
let resumed = false
let release = null
window.resumeRequested = false
window.acknowledge = () => release?.()

const detail = () => ({
  ...chat, messages, total: messages.length, offset: 0,
  running: resumed, runtime_revision: resumed ? 2 : 1, pending_messages: [queued], pending_revision: 1,
  pending_question_id: null, active_goal_objective: null,
  recovery_run_id: resumed ? null : 'interrupted-a',
  active_assistant_message_id: resumed ? 'assistant-resumed-a' : null,
  run_id: resumed ? 'resumed-a' : null, run_status: resumed ? 'running' : 'completed',
  goal: null, handoff: null, waits: [], background_helpers: [], owner_requests: [], owner_requests_version: 1,
})
const runtime = () => {
  const { messages: _m, offset: _o, total: _t, ...rest } = detail()
  return rest
}
const system = systemStream()

const nativeFetch = window.fetch.bind(window)
window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  const path = parsed.pathname
  const method = (options.method || input?.method || 'GET').toUpperCase()
  if (path === `/api/chats/${CHAT}/stream`) {
    // As the browser test's stream: an empty snapshot of the resumed reply.
    return respondStream(() => eventStream(controller => {
      controller.enqueue(encode({ type: 'stream_snapshot', assistant_message_id: 'assistant-resumed-a', items: [] }))
      controller.enqueue(encode({ type: 'catch_up_done' }))
    }))
  }
  if (path === `/api/chats/${CHAT}/messages` && method === 'POST') {
    const body = JSON.parse(options.body)
    window.resumeRequested = true
    await new Promise(resolve => { release = resolve })
    resumed = true
    const message = { role: 'user', kind: 'continuation', continuation_reason: 'manual', content: 'continue', cid: body.cid, ts: 1788800000600 }
    messages.push(message)
    return json({ status: 'started', message, run_id: 'resumed-a' }, 202)
  }
  if (method !== 'GET' && method !== 'HEAD') {
    if (path.includes('upload')) return json([{ name: 'draft-note.txt', filename: 'draft-note.txt', size: 16, mime_type: 'text/plain', url: `/api/chats/${CHAT}/uploads/draft-note.txt` }])
    return json({})
  }
  return respond(() => serve(path))
}

function serve(path) {
  if (path === '/api/events/system') return system.open()
  if (path === '/api/chats') return json([{ ...chat, running: resumed }])
  if (path === `/api/chats/${CHAT}`) return json(detail())
  if (path === `/api/chats/${CHAT}/runtime`) return json(runtime())
  if (path === `/api/chats/${CHAT}/upload-limits`) return json({ max_bytes: 50 * 1024 * 1024 })
  if (path === '/api/auth/providers/status') return json({ claude: { name: 'Claude Code', configured: true, authenticated: true, error: null } })
  return shellRead(path) || json({})
}

localStorage.setItem('token', 'fixture-token')

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
