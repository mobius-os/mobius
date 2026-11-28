/* A request-list card the agent carried on past with nothing answered leaves
 * an "Asked a question" activity row where it was, rendered and grouped like
 * any other tool call; a card with answers stays a card. */
import { after, beforeEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

globalThis.location = { origin: 'http://localhost' }
globalThis.window = { location: globalThis.location, innerHeight: 800 }
const values = new Map()
globalThis.sessionStorage = {
  getItem: key => values.get(key) ?? null,
  setItem: (key, value) => values.set(key, String(value)),
  removeItem: key => values.delete(key),
}

const vite = await createSsrRenderServer({
  noExternal: ['dompurify'],
  plugins: [{
    name: 'dompurify-ssr-passthrough', enforce: 'pre',
    resolveId: id => id === 'dompurify' ? '\0dompurify-passthrough' : null,
    load: id => id === '\0dompurify-passthrough' ? 'export default { sanitize: value => String(value) }' : null,
  }],
})
after(() => vite.close())
const { default: MsgContent } = await vite.ssrLoadModule('/src/components/ChatView/MsgContent.jsx')
const {
  askedQuestionsActivity, askedQuestionsLabel, cardLeavesActivityRow,
} = await vite.ssrLoadModule('/src/components/ChatView/askedQuestionsActivity.js')
const { groupActivityRuns } = await vite.ssrLoadModule('/src/components/ChatView/activityGrouping.js')
const { _resetDisclosureStateForTests } = await vite.ssrLoadModule('/src/components/ChatView/disclosureState.js')

beforeEach(() => { values.clear(); _resetDisclosureStateForTests() })

const tone = { id: 'r-tone', kind: 'question', header: 'Protected folder', question: 'How formal?', options: [] }
const publish = {
  id: 'r-publish', kind: 'approval', header: 'Approval', question: 'Publish the notes?',
  options: [{ id: '0', label: 'Publish', description: 'Post them now.' }, { id: '1', label: 'Not now' }],
}
const secret = {
  id: 'r-secret', kind: 'secret', question: 'Mail key', options: [],
  secure_input: { title: 'Connect the mail service', fields: [{ name: 'api_key', label: 'API key' }] },
}
const listCard = (extra = {}) => ({
  type: 'question', question_id: 'card-1', input_requests: true, questions: [tone, publish, secret], ...extra,
})
const reply = card => ({ role: 'assistant', id: 'reply', blocks: [{ type: 'text', content: 'Three things need you.' }, card] })
const render = (msg, extra = {}) => renderToStaticMarkup(createElement(MsgContent, {
  msg, chatId: 'chat-1', messageKey: 'reply', isLastMsg: true, liveQuestionId: null,
  onQuestionAnswer: () => true, ...extra,
}))

test('an unanswered card the owner can no longer answer becomes a folded, read-only activity row in its place', () => {
  assert.equal(cardLeavesActivityRow(listCard()), true)
  assert.equal(cardLeavesActivityRow(listCard(), { answerable: true }), false)
  assert.equal(cardLeavesActivityRow(listCard(), { locallyAnswered: true }), false, 'an answer on its way keeps the card')
  assert.equal(cardLeavesActivityRow({ ...listCard(), input_requests: undefined }), false, 'a legacy card is never traced')

  const html = render(reply(listCard()))
  assert.doesNotMatch(html, /class="qcard/)
  const prose = html.indexOf('Three things need you.')
  const row = html.indexOf('Asked questions')
  assert.ok(prose >= 0 && row > prose, 'where the card was, after the reply text')
  assert.match(html, /aria-expanded="false"[^>]*>[\s\S]*Asked questions/, 'folded until opened')
  assert.doesNotMatch(html, /not answered|<textarea|<input|<form|role="radio"|Submit/, 'read-only')
  // What it lists when opened: each prompt, never what went unanswered.
  const asked = askedQuestionsActivity(listCard())
  assert.deepEqual(asked.asked.map(entry => entry.prompt), ['How formal?', 'Publish the notes?', 'Connect the mail service'])
  assert.doesNotMatch(JSON.stringify(asked), /not answered|unanswered|api_key/)
  assert.equal(askedQuestionsLabel(askedQuestionsActivity(listCard({ questions: [tone] }))), 'Asked a question')
  // It folds into the activity run beside other tool calls.
  const nodes = groupActivityRuns([
    { item: { type: 'tool', tool: 'Bash', tool_use_id: 'b1', input: 'npm test', status: 'done' }, idx: 0 },
    { item: asked, idx: 1 },
  ])
  assert.equal(nodes.length, 1)
  assert.equal(nodes[0].group.length, 2)
})

test('an answerable card, an answered card and a card with a settled entry stay cards', () => {
  assert.match(render(reply(listCard()), { liveQuestionId: 'card-1' }), /aria-label="3 requests"/)
  const answered = render(reply(listCard({ answers: { 'How formal?': 'Casual' } })))
  assert.match(answered, /How formal\?[\s\S]*Casual/)
  assert.doesNotMatch(answered, /Asked a question|Asked questions|not answered/, 'nothing about the entries left')
  assert.doesNotMatch(answered, /Publish the notes\?/, 'unanswered entries are not listed on the card')
  const settled = render(reply(listCard({ request_states: { 'r-secret': { status: 'completed' } } })))
  assert.match(settled, /Connect the mail service/)
  assert.doesNotMatch(settled, /Asked a question|Asked questions/)
})

test('an old card naming one request by input_request_id renders as ordinary history', () => {
  const approval = { id: 'approval', header: 'Approval', question: 'Publish?', options: [{ id: '0', label: 'Publish' }, { id: '1', label: 'Not now' }] }
  const ordinary = extra => ({ type: 'question', question_id: 'old-card', response_mode: 'continuation', questions: [approval], ...extra })
  const old = extra => ordinary({ input_request_id: 'request-1', input_request_revision: 1, ...extra })
  const answered = { answers: { 'Publish?': 'Not now' }, selected_options: { approval: ['1'] } }

  const answeredHtml = render(reply(old(answered)))
  assert.equal(answeredHtml, render(reply(ordinary(answered))))
  assert.match(answeredHtml, /aria-checked="true"[^>]*>[\s\S]*?Not now/)

  // Superseded before it was answered: a closed card, never an activity row.
  const supersededHtml = render(reply(old()))
  assert.equal(supersededHtml, render(reply(ordinary())))
  assert.match(supersededHtml, /aria-disabled="true"[\s\S]*Publish\?/)
  assert.doesNotMatch(supersededHtml, /Asked a question|Asked questions/)
})
