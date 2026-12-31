// The real App over an in-page fake backend, on a chat whose last reply did
// work between the owner's messages: thinking, file reads, a Memory lookup, a
// progress message, edits and commands (one harmless failure), a viewed
// image, and the final reply (`?long=1` adds checks, so it outgrows the
// screen). `?state=done` opens it finished; `?state=live`
// opens it while that reply is still running, streamed up to its answer (or
// `?upto=N` steps, `window.next()` sending each next one; `?ask=1` ends the
// stream on a question to the owner); `window.answer()` streams the answer
// (`?cut=N`: a message arrived after N steps and the reply goes on below it;
// the owner's, or with `&by=helper` a helper's result, which shows no row, or
// with `&by=agent` another agent's, which the chat's activity places; that read
// answers after `?activity=MS`, 20 unless set; `window.steerNow()` sends the
// owner's message now, as the server cuts a running reply)
// and `window.finish()` ends the run the way the server does (`done`, then
// the saved reply). The test serves the picture. All content is invented.
import { json, encode, eventStream, respond, respondStream, shellRead, systemStream } from './fakeShellServer.js'
import '../../ui/Button.css'
import '../../../index.css'

const params = new URLSearchParams(location.search)
const CHAT = 'quiet'
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chats = [{ id: CHAT, title: 'Recipes dark mode', created_at: iso(3600000), updated_at: iso(60000), running: false, has_messages: true, provider: 'claude', model: null }]
const para = 'The shopping list now groups items by aisle, keeps quantities next to each name, and remembers what you ticked off last week so the next trip starts from what is still missing. '
const messages = []
for (let i = 0; i < 3; i += 1) {
  messages.push({ role: 'user', id: `u${i}`, cid: `c${i}`, ts: now - 3000000 + i * 60000, content: `Tidy part ${i + 1} of the Recipes app.` })
  messages.push({ role: 'assistant', id: `a${i}`, ts: now - 2990000 + i * 60000, run_ended_ts: now - 2980000 + i * 60000, blocks: [{ type: 'text', content: para + para }] })
}
messages.push({ role: 'user', id: 'u-run', cid: 'c-run', ts: now - 125000, content: 'Add a dark mode switch to my Recipes app.' })

export const PROGRESS = 'The app already uses theme colours, so this is mostly wiring. Adding the switch now.'
export const LEAD = 'Looking at how the header reads its colours first.'
export const FINAL = 'Done. A **Dark mode** switch now sits in the Recipes header and remembers your choice.\n\nIt follows your Möbius theme until you flip it. I checked both themes on a phone-width screen.'
const SHOT = '/data/chats/quiet/media/recipes-header.png'

// One reply's work, as the stream sends it and as the server saves it.
const tool = (id, name, input, output, extra = {}) => ({ id, name, input, output, extra })
const STEPS = [
  // `?lead=1`: a note before the first step, which folds only when the run ends.
  ...(params.get('lead') ? [{ text: LEAD }] : []),
  { thinking: 'The header already reads theme colours from the shell, so a local override only needs one stored value and a class on the root. Check whether anything else reads darkMode before adding it.', ms: 6000 },
  { tool: tool('t1', 'Read', 'src/App.jsx', 'export default function App() { … }') },
  { tool: tool('t2', 'Read', 'src/Header.jsx', 'export function Header() { … }') },
  { tool: tool('t3', 'Read', 'src/theme.css', ':root { --bg: #fff; }') },
  { tool: tool('m1', 'Bash', 'mobius-memory search "recipes app"', '3 notes', {
    recall: { status: 'hit', display: { label: 'Searched Memory for recipe app notes', detail: 'Found 3 relevant notes.' } },
  }) },
  { text: PROGRESS },
  { tool: tool('t4', 'Edit', 'src/App.jsx', 'Updated src/App.jsx') },
  { tool: tool('t5', 'Edit', 'src/theme.css', 'Updated src/theme.css') },
  { tool: tool('t6', 'Bash', 'grep -rn darkMode src', '', { output_exit_code: 1 }) },
  { tool: tool('t7', 'Bash', 'npm run build', 'built in 2.1s') },
  { thinking: 'Build passed. Check the header at phone width in both themes.', ms: 4000 },
  // `?middle=1`: an answer fuller than the last one, which stays on screen between the steps.
  ...(params.get('middle') ? [{ text: para + para }] : []),
  { tool: tool('t8', 'Read', SHOT, 'Viewed image') },
  // `?long=1`: a reply taller than the screen, more checks before the answer.
  ...(params.get('long') ? Array.from({ length: 8 }, (_, i) => [
    { text: `Check ${i + 1} of 8: the switch label, its focus ring and the stored choice all behave in both themes; moving on to the next screen size.` },
    { tool: tool(`l${i}a`, 'Bash', `npm test -- header-${i + 1}`, 'ok') },
    { tool: tool(`l${i}b`, 'Read', `src/screens/screen-${i + 1}.jsx`, '…') },
  ]).flat() : []),
  // The reader can see both work and the opening of a still-streaming answer.
  { text: params.get('report') ? FINAL + ('\n\n' + para).repeat(22) + '\n\nEnd of report.' : FINAL },
]

const plainBlocks = () => STEPS.map(step => {
  if (step.thinking) return { type: 'thinking', content: step.thinking, duration_ms: step.ms }
  if (step.text) return { type: 'text', content: step.text }
  const { id, name, input, output, extra } = step.tool
  return { type: 'tool', tool: name, tool_use_id: id, input, output, status: 'done', ...extra }
})
// `?compact=1`: the edits and commands saved as one run, as the server keeps
// a finished reply; opening it reads its steps.
const savedRun = () => {
  const blocks = plainBlocks()
  const start = blocks.findIndex(block => block.tool_use_id === 't4')
  return { start, entries: blocks.slice(start, start + 4).map((item, at) => ({ item, idx: start + at })) }
}
// `?picture=1`: the build step also made a picture, shown right after it.
const madePicture = { type: 'generated_files', files: [{
  name: 'header.png', size: 900, mime_type: 'image/png', previewable: true, source_tool_use_id: 't7', width: 1536, height: 1024,
}] }
const savedBlocks = () => {
  const blocks = plainBlocks()
  if (params.get('picture')) blocks.push(madePicture)
  if (!params.get('compact')) return blocks
  const { start, entries } = savedRun()
  return [...blocks.slice(0, start), {
    type: 'activity', activity_id: 'run-saved', message_index: 7, start, end: start + 4,
    tool_count: 4, entries,
  }, ...blocks.slice(start + 4)]
}
const stepEvents = (step, index) => {
  if (step.thinking) return [{ type: 'thinking', content: step.thinking, segment_id: `th${index}` }]
  if (step.text) return [{ type: 'text', content: step.text, text_item_id: `x${index}` }]
  const { id, name, input, output, extra } = step.tool
  return [
    { type: 'tool_start', tool: name, tool_use_id: id, input, ...(extra.recall ? { recall: extra.recall } : {}) },
    { type: 'tool_output', tool_use_id: id, content: output },
    { type: 'tool_end', tool_use_id: id, ...(extra.output_exit_code != null ? { output_exit_code: extra.output_exit_code } : {}) },
  ]
}
// Where the stream stands: `?upto=N` opens with the first N steps sent
// (default: all but the answer); `window.next()` sends the next step, and
// `window.next(true)` only its start, so a tool is still running.
let sentSteps = Math.min(Number(params.get('upto')) || STEPS.length - 1, STEPS.length - 1)
let sentEvents = 0
const ASK = { type: 'question', question_id: 'q-header', questions: [{ question: 'Keep the switch in the header, or move it to Settings?', options: [{ label: 'Header' }, { label: 'Settings' }] }] }

const RUN = 'run-quiet'
let cut = Number(params.get('cut')) || 0
const section = () => (cut ? `${RUN}:assistant:1` : RUN)
export const STEER = 'Keep the switch small, please.'
const MAIL = { id: 'mail-1', sender_name: 'Garden plan', sender_chat_id: 'garden', body: 'The recipe pictures are ready.', kind: 'note', created_at: iso(60000) }
const steer = params.get('by') === 'agent'
  ? { role: 'user', id: 'u-steer', cid: 'c-steer', steered: true, hidden: true, kind: 'peer_message',
      content: `<agent_coordination>${JSON.stringify({ messages: [MAIL] })}</agent_coordination>` }
  : params.get('by') === 'helper'
  ? { role: 'user', id: 'u-steer', cid: 'c-steer', content: 'Helper finished.', steered: true, hidden: true, kind: 'delegation_result' }
  : { role: 'user', id: 'u-steer', cid: 'c-steer', content: STEER, steered: true, steered_owner: true }
const replyStart = now - 120000
let phase = params.get('state') === 'live' ? 'live' : 'done'
let endedAt = now
let live = null
const system = systemStream()

const saved = () => {
  const blocks = phase === 'live' ? savedBlocks().slice(0, sentSteps) : savedBlocks()
  const ended = phase === 'live' ? {} : { run_ended_ts: endedAt }
  const row = (id, blocks) => ({ role: 'assistant', id, ts: replyStart, ...ended, blocks })
  return [...messages, ...(cut
    ? [row(RUN, blocks.slice(0, cut)), { ...steer, ts: now - 60000 }, row(section(), blocks.slice(cut))]
    : [row(RUN, blocks)])]
}
// The activity read places the mail in the reply, and a helper's result before it.
const activity = () => json({ next_before: null, events: params.get('by') !== 'agent' ? [] : [
  { ...MAIL, type: 'peer_message', id: 'peer:mail-1', message_id: 'mail-1', recipient_chat_id: CHAT,
    display_position: { assistant_message_id: RUN, block_index: cut } },
  { type: 'helper_result', id: 'helper-1', status: 'completed', helper_name: 'review', name: 'review',
    title: 'Checking the header', created_at: iso(126000) },
] })
const running = () => phase === 'live'
const detail = () => ({
  ...chats[0], messages: saved(), offset: 0, total: saved().length, running: running(),
  run_id: running() ? RUN : null, run_status: running() ? 'running' : 'completed', runtime_revision: running() ? 3 : 4,
  active_assistant_message_id: running() ? section() : null, goal: null, handoff: null, pending_messages: [], pending_question_id: null,
  waits: [], background_helpers: [], owner_requests: [], owner_block_run_id: null, owner_requests_version: 1,
})
const runtime = () => {
  const { messages: _m, offset: _o, total: _t, ...rest } = detail()
  return rest
}

window.streamOpens = 0
const stream = () => eventStream(controller => {
  live = controller
  window.streamOpens += 1
  controller.enqueue(encode({ type: 'stream_snapshot', items: [], assistant_message_id: section() }))
  // The final reply has not arrived yet: the run is still working.
  for (const event of STEPS.slice(cut, sentSteps).flatMap(stepEvents)) controller.enqueue(encode(event))
  // `?ask=1`: the run now waits on the owner's answer.
  if (params.get('ask')) controller.enqueue(encode(ASK))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
})

// The run writes its final reply (`answer`), then ends (`finish`), as the
// server does.
let answered = false
window.next = (half = false) => {
  const events = stepEvents(STEPS[sentSteps], sentSteps)
  const end = half ? 1 : events.length
  for (const event of events.slice(sentEvents, end)) live?.enqueue(encode(event))
  if (half) sentEvents = end
  else { sentSteps += 1; sentEvents = 0 }
}
window.steerNow = () => {
  cut = sentSteps
  live?.enqueue(encode({ type: 'steered_into_turn', pending_revision: 1, messages: [{ ...steer, ts: now - 60000 }],
    assistant_message_id: RUN, sealed_items: savedBlocks().slice(0, cut), next_assistant_message_id: section(), items: [] }))
}
// The stream drops; the client reconnects and the server replays the run.
window.drop = () => {
  try { live?.close() } catch {}
  live = null
}
window.answer = () => {
  if (answered) return
  answered = true
  while (sentSteps < STEPS.length) window.next()
}
window.finish = async () => {
  window.answer()
  await new Promise(resolve => setTimeout(resolve, 300))
  endedAt = Date.now()
  phase = 'done'
  live?.enqueue(encode({ type: 'done', run_ended_ts: endedAt }))
  try { live?.close() } catch {}
  live = null
  system.send({ type: 'chat_run_finished', chatId: CHAT, chat_id: CHAT, run_id: RUN })
}

const nativeFetch = window.fetch.bind(window)
window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  const path = parsed.pathname
  if (path === `/api/chats/${CHAT}/stream`) {
    return respondStream(() => (running() ? stream() : new Response(null, { status: 204 })), 20)
  }
  if (path === `/api/chats/${CHAT}/activity`) return respond(activity, Number(params.get('activity')) || 20)
  return respond(() => serve(path), 20)
}

function serve(path) {
  if (path === '/api/events/system') return system.open()
  if (path === '/api/chats') return json(chats.map(chat => ({ ...chat, running: running() })))
  if (path === `/api/chats/${CHAT}`) return json(detail())
  if (path === `/api/chats/${CHAT}/activity-detail`) return json({ entries: savedRun().entries })
  if (path === `/api/chats/${CHAT}/runtime`) return json(runtime())
  if (path === `/api/chats/${CHAT}/media-token`) return json({ token: 'media-fixture' })
  // A picture run passes the server's theme for its mode.
  if (path === '/api/theme' && window.fixtureTheme) return json(window.fixtureTheme)
  return shellRead(path) || json({})
}

localStorage.setItem('token', 'fixture-token')
localStorage.setItem('mobius-active-chat', CHAT)

const [{ default: App }, { createRoot }, { requestChatSearchReveal }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
  import('../../../lib/chatSearchReveal.js'),
])
// A search drawer result for this reply's words.
window.reveal = terms => requestChatSearchReveal(CHAT, { anchorKey: RUN, terms })
createRoot(document.getElementById('root')).render(<App />)
