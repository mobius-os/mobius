// The real App over an in-page fake backend, on an idle chat long enough to
// scroll whose last reply waits on an Unlock card for a locked key, with an
// answered key request card and an edit step with its diff earlier on. Both
// cards and the diff viewer download on demand (LazyKeyQuestionCard.jsx,
// ToolBlock.jsx); the test holds or fails those downloads. `window.vault`
// records the vault's unlock calls and the card answers sent. All content is
// invented.
import { json, respond, shellRead, systemStream } from './fakeShellServer.js'
import '../../ui/Button.css'
import '../../../index.css'

const CHAT = 'keys'
const KEY = 'forecast_api'
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chat = {
  id: CHAT, title: 'Weather station', created_at: iso(3660000), updated_at: iso(60000),
  has_messages: true, provider: 'claude', model: null,
}
const para = 'The station now reads the rain gauge every ten minutes, keeps a week of readings on the device, and sends a daily summary so the garden plan can skip watering after a wet night. '
const SITES = [{ host: 'api.forecast.example', methods: ['GET'], paths: ['/v1/*'] }]
const ANSWERED_CARD = {
  type: 'question', question_id: 'q-old',
  questions: [{
    id: 'key', header: 'Key request', question: `Let your agent use **${KEY}** on api.forecast.example?`,
    options: [
      { id: 'allow', label: 'Allow', description: 'Your agent may send the key there, but never read it.' },
      { id: 'deny', label: 'Not now', description: 'Your agent carries on without it.' },
    ],
  }],
  key_request: { id: `7-${KEY}`, key: KEY, reason: 'To fetch tomorrow’s rain forecast.', sites: SITES },
  answers: { [`Let your agent use **${KEY}** on api.forecast.example?`]: 'Not now' },
}
const UNLOCK_QUESTION = `Unlock **${KEY}** for your agent?`
const UNLOCK_CARD = {
  type: 'question', question_id: 'q-unlock',
  questions: [{
    id: 'key', header: 'Unlock', question: UNLOCK_QUESTION,
    options: [
      { id: 'allow', label: 'Unlock', description: `Enter your vault password. Your agent may use ${KEY} for the next hour, but never read it.` },
      { id: 'deny', label: 'Not now', description: `${KEY} stays locked and your agent carries on without it.` },
    ],
  }],
  key_request: { unlock: true, id: `unlock:${KEY}`, key: KEY, reason: 'To check tonight’s frost warning.', sites: SITES },
}
const EDIT = {
  type: 'tool', tool: 'Edit', tool_use_id: 'edit-units', input: 'src/station.js', output: 'Updated src/station.js', status: 'done',
  edit_preview: {
    diff: [
      'diff --git a/src/station.js b/src/station.js',
      '--- a/src/station.js',
      '+++ b/src/station.js',
      '@@ -1,4 +1,4 @@',
      ' export const station = {',
      "-  units: 'imperial',",
      "+  units: 'metric',",
      '   intervalMinutes: 10,',
      ' }',
    ].join('\n'),
    truncated: false,
  },
}

const messages = []
for (let i = 0; i < 10; i += 1) {
  messages.push({ role: 'user', id: `u${i}`, cid: `c${i}`, ts: now - 3000000 + i * 60000, content: `Station step ${i + 1}, please.` })
  const blocks = [{ type: 'text', content: `Reply ${i + 1}. ${para}${para}` }]
  if (i === 2) blocks.push(ANSWERED_CARD, { type: 'text', content: 'Fine, I will use the free forecast instead.' })
  if (i === 4) blocks.unshift(EDIT)
  messages.push({ role: 'assistant', id: `a${i}`, ts: now - 2990000 + i * 60000, run_ended_ts: now - 2980000 + i * 60000, blocks })
}
messages.push({ role: 'user', id: 'u-last', cid: 'c-last', ts: now - 120000, content: 'Warn me about frost tonight.' })
messages.push({
  role: 'assistant', id: 'a-last', ts: now - 110000, run_ended_ts: now - 100000,
  blocks: [{ type: 'text', content: 'The frost warning needs the forecast key, which is locked.' }, UNLOCK_CARD],
})

let openQuestion = 'q-unlock'
let unlockedUntil = null
window.vault = { unlocks: [], sends: [] }
const runtime = () => ({
  ...chat, running: false, run_id: null, run_status: 'completed', runtime_revision: 4,
  active_assistant_message_id: null, goal: null, handoff: null, pending_messages: [], pending_question_id: openQuestion,
  waits: [], background_helpers: [], owner_requests: [], owner_block_run_id: null, owner_requests_version: 0,
})
const keys = () => ({
  available: true,
  keys: [{ name: KEY, locked: true, unlocked_until: unlockedUntil, grants: { agents: true, sites: SITES } }],
  requests: [],
  lock: { password_set: true, unlock_minutes: 60 },
})

const system = systemStream()
async function serve(path, options) {
  const method = (options.method || 'GET').toUpperCase()
  if (path === '/api/events/system') return system.open()
  if (path === '/api/keys') return json(keys())
  if (path === `/api/keys/${KEY}/unlock` && method === 'POST') {
    window.vault.unlocks.push(JSON.parse(options.body))
    unlockedUntil = new Date(Date.now() + 3600000).toISOString()
    return json({ name: KEY, unlocked_until: unlockedUntil })
  }
  if (path === `/api/chats/${CHAT}/messages` && method === 'POST') {
    const body = JSON.parse(options.body)
    window.vault.sends.push(body)
    openQuestion = null
    messages.push({ role: 'user', id: 'answer', cid: body.cid, ts: Date.now(), content: body.content })
    return json({ status: 'started' }, 202)
  }
  if (path === '/api/chats') return json([{ ...chat, running: false }])
  if (path === `/api/chats/${CHAT}`) return json({ ...runtime(), messages, offset: 0, total: messages.length })
  if (path === `/api/chats/${CHAT}/runtime`) return json(runtime())
  if (path === `/api/chats/${CHAT}/stream`) return new Response(null, { status: 204 })
  return shellRead(path) || json({})
}

const nativeFetch = window.fetch.bind(window)
window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  return respond(() => serve(parsed.pathname, options))
}

localStorage.setItem('token', 'fixture-token')
localStorage.setItem('mobius-active-chat', CHAT)

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
