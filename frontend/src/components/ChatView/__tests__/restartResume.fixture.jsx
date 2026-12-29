// The real App over an in-page fake backend, opened on a chat whose reply is
// streaming when the platform restarts. `window.restart()` replays what the
// server does: it announces the restart on the system stream, ends the reply
// with its "Paused for a platform update" marker, drops both streams, is down
// for `?down=<ms>`, then comes back on a new boot with the interrupted reply
// saved (ending in that marker) and, `?resumeAfter=<ms>` later, the resumed
// run streaming as its own reply (the server's auto-retry row, whose `ts`
// precedes the interrupted reply's end, as it does on the server). With
// `?helper=1` the reply's last step launches a helper that the same restart
// interrupts, and the resumed run starts after both. All content is invented.
import { json, encode, eventStream, respond, respondStream, shellRead, systemStream } from './fakeShellServer.js'

const params = new URLSearchParams(location.search)
const downMs = Number(params.get('down') || 1500)
const resumeAfter = Number(params.get('resumeAfter') || 0)
const withHelper = params.get('helper') === '1'
const CHAT = 'restart'
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chats = [{ id: CHAT, title: 'Field guide', created_at: iso(3600000), updated_at: iso(60000), running: true, has_messages: true, provider: 'claude', model: null }]
const para = 'The field guide lists every bird seen on the marsh this spring, grouped by family, with a short note on where each one nests and what it eats. '
const messages = []
for (let i = 0; i < 4; i += 1) {
  messages.push({ role: 'user', id: `u${i}`, cid: `c${i}`, ts: now - 3000000 + i * 60000, content: `Write part ${i + 1} of the guide.` })
  messages.push({ role: 'assistant', id: `a${i}`, ts: now - 2990000 + i * 60000, run_ended_ts: now - 2980000 + i * 60000, blocks: [{ type: 'text', content: para + para }] })
}
messages.push({ role: 'user', id: 'u-run', cid: 'c-run', ts: now - 120000, content: 'Now describe the rare ones, one at a time.' })

// The interrupted reply: three long paragraphs and a command between them.
export const OLD = [
  'The Copperwing Lantern-Finch is a small songbird whose wing feathers shine like polished copper at dusk, and it nests in hollow reeds beside slow rivers. ',
  'The Mossback Heron stands motionless in shallow water for hours, its grey-green back so like the bank that walkers pass within a stride of it without noticing. ',
  'The Ember-throated Wren sings from the tops of gorse bushes at first light, a rising trill that carries across the whole marsh on still mornings. ',
]
window.OLD_MARK = 'Ember-throated Wren'
const OLD_ID = 'rt-old'
const NEW_ID = 'auto-retry-new'
const oldStart = now - 110000

let phase = 'running' // running | down | back | resumed | finished
let oldItems = [] // what the interrupted run has streamed so far
let newSent = []
let live = null
const system = systemStream()

const oldBlocks = () => oldItems.filter(event => event.type === 'text').map(event => ({ type: 'text', content: event.content }))
const pauseBlock = { type: 'error', message: 'Paused for a platform update.', resumable: true, pause: { kind: 'restart' } }
let oldEndedAt = 0
let helperStartedAt = 0
let resumedAt = 0
let newEndedAt = 0
// The helper is drawn after everything the interrupted reply had streamed.
const activity = () => ({ next_before: null, events: !helperStartedAt ? [] : [{
  id: 'helper:nests', type: 'helper_result', title: 'Check the nesting notes', delegation_id: 'nests', child_chat_id: 'nests-chat',
  provider: 'claude', model: null, activity: null, created_at: new Date(helperStartedAt).toISOString(), started_at: new Date(helperStartedAt).toISOString(),
  ...(phase === 'running' ? { status: 'running', duration_ms: null }
    : { status: 'interrupted', duration_ms: 42000, restart_interrupted_at: new Date(oldEndedAt).toISOString() }),
  display_position: { assistant_message_id: OLD_ID, block_index: oldBlocks().length },
}] })
const saved = () => {
  if (phase === 'running') return [...messages, { role: 'assistant', id: OLD_ID, ts: oldStart, blocks: oldBlocks() }]
  const rows = [...messages, { role: 'assistant', id: OLD_ID, ts: oldStart, run_ended_ts: oldEndedAt, restart_paused_ts: oldEndedAt, blocks: [...oldBlocks(), pauseBlock] }]
  if (['resumed', 'finished'].includes(phase) && newSent.length) {
    rows.push({ role: 'assistant', id: NEW_ID, ts: withHelper ? resumedAt : oldEndedAt - 300, continuation_reason: 'restart',
      ...(phase === 'finished' ? { run_ended_ts: newEndedAt } : {}),
      blocks: newSent.filter(event => event.type === 'text').map(event => ({ type: 'text', content: event.content })) })
  }
  return rows
}
const runningNow = () => phase === 'running' || phase === 'resumed'
const activeId = () => (phase === 'running' ? OLD_ID : phase === 'resumed' ? NEW_ID : null)
const detail = () => ({
  ...chats[0], messages: saved(), offset: 0, total: saved().length, running: runningNow(),
  run_id: activeId(), run_status: runningNow() ? 'running' : 'completed', runtime_revision: { running: 3, down: 3, back: 4, resumed: 5, finished: 6 }[phase],
  active_assistant_message_id: activeId(), goal: null, handoff: null, pending_messages: [], pending_question_id: null,
  waits: [], background_helpers: [], owner_requests: [], owner_block_run_id: null, owner_requests_version: 1,
})
const runtime = () => {
  const { messages: _m, offset: _o, total: _t, ...rest } = detail()
  return rest
}

const stream = (id, sent) => eventStream(controller => {
  live = controller
  controller.enqueue(encode({ type: 'stream_snapshot', items: [], assistant_message_id: id }))
  for (const event of sent) controller.enqueue(encode(event))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
})
const send = (event, list) => {
  list.push(event)
  live?.enqueue(encode(event))
}

// The interrupted run streams its paragraphs and a command.
window.streamOld = () => {
  send({ type: 'text', content: OLD[0], text_item_id: 'o1', assistant_message_id: OLD_ID }, oldItems)
  send({ type: 'tool_start', tool: 'Bash', tool_use_id: 'ot1', input: { command: 'ls notes', description: 'List the notes' } }, oldItems)
  send({ type: 'tool_end', tool_use_id: 'ot1', output: 'notes.md' }, oldItems)
  send({ type: 'text', content: OLD[1], text_item_id: 'o2' }, oldItems)
  send({ type: 'text', content: OLD[2], text_item_id: 'o3' }, oldItems)
  if (withHelper) helperStartedAt = Date.now()
}

window.restart = async () => {
  system.send({ type: 'server_restarting', boot_id: 'boot-1' })
  await new Promise(resolve => setTimeout(resolve, 50))
  oldEndedAt = Date.now()
  live?.enqueue(encode({ type: 'error', ...pauseBlock }))
  try { live?.error(new TypeError('network error')) } catch {}
  live = null
  system.drop()
  phase = 'down'
  await new Promise(resolve => setTimeout(resolve, downMs))
  phase = 'back'
  bootId = 'boot-2'
  await new Promise(resolve => setTimeout(resolve, resumeAfter))
  phase = 'resumed'
  resumedAt = Date.now()
  system.send({ type: 'chat_run_started', chatId: CHAT, chat_id: CHAT, run_id: NEW_ID })
}
window.streamNew = () => {
  send({ type: 'text', content: 'Picking up after the restart with the next rare bird. ', text_item_id: 'n1', assistant_message_id: NEW_ID }, newSent)
}
// The resumed run finishes, so its saved reply replaces the live one.
window.finishNew = () => {
  newEndedAt = Date.now()
  phase = 'finished'
  live?.enqueue(encode({ type: 'done', run_ended_ts: newEndedAt }))
  live?.close()
  live = null
  system.send({ type: 'chat_run_finished', chatId: CHAT, chat_id: CHAT, run_id: NEW_ID })
}

let bootId = 'boot-1'
const nativeFetch = window.fetch.bind(window)
window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  const path = parsed.pathname
  if (phase === 'down') {
    return respond(() => { throw new TypeError('Failed to fetch') }, 20)
  }
  if (path === '/api/ready') return respond(() => json({ ready: true, boot_id: bootId }), 20)
  if (path === `/api/chats/${CHAT}/stream`) {
    return respondStream(() => {
      if (phase === 'running') return stream(OLD_ID, oldItems)
      if (phase === 'resumed') {
        window.resumedStreamOpen = true
        return stream(NEW_ID, newSent)
      }
      return new Response(null, { status: 204 })
    }, 20)
  }
  return respond(() => serve(path), 20)
}

function serve(path) {
  if (path === '/api/events/system') return system.open()
  if (path === '/api/chats') return json(chats.map(chat => ({ ...chat, running: runningNow() })))
  if (path === `/api/chats/${CHAT}`) return json(detail())
  if (path === `/api/chats/${CHAT}/runtime`) return json(runtime())
  if (path === `/api/chats/${CHAT}/activity`) return json(activity())
  return shellRead(path) || json({})
}

localStorage.setItem('token', 'fixture-token')

// How many times each interrupted paragraph is drawn in the transcript, and
// where: the reply rows that contain it.
window.copies = () => {
  const list = [...document.querySelectorAll('.chat__list')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
  const replies = [...(list?.querySelectorAll('.chat__reply') || [])]
  const count = text => (list?.textContent || '').split(text).length - 1
  return {
    marks: OLD.map(text => count(text.trim().slice(0, 40))),
    replies: replies.filter(node => node.textContent.includes(window.OLD_MARK)).map(node => ({
      live: node.getAttribute('data-current-response') === 'true',
      keys: [...node.querySelectorAll('[data-key]')].slice(0, 3).map(row => row.dataset.key),
    })),
    resumed: (list?.textContent || '').includes('Picking up after the restart'),
  }
}

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
