/* What owner requests leave in the transcript: a "You answered" row for each
 * answer the agent received, and the agent's own owner_input tool row, which
 * expands to what it asked. */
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
const { OwnerAnswersItem } = await vite.ssrLoadModule('/src/components/ChatView/OwnerRequestsPanel.jsx')
const { default: ToolBlock } = await vite.ssrLoadModule('/src/components/ChatView/ToolBlock.jsx')
const { ownerInputAsked, toolCallLabel } = await vite.ssrLoadModule('/src/components/ChatView/toolActivityLabel.js')
const { toolGroupPastSummary } = await vite.ssrLoadModule('/src/components/ChatView/groupBlocks.js')
const { _resetDisclosureStateForTests, persistDisclosureOpen } = await vite.ssrLoadModule('/src/components/ChatView/disclosureState.js')

beforeEach(() => { values.clear(); _resetDisclosureStateForTests() })

test('an answer continuation reads back as one "You answered" row', () => {
  const html = renderToStaticMarkup(createElement(OwnerAnswersItem, { answers: [
    { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['EU', 'US'], text: 'and APAC' },
    { key: 'publish', kind: 'approval', prompt: 'Publish the notes?', text: 'After the review' },
    { key: 'mail', kind: 'secret', prompt: 'Mail key', text: 'Connected.' },
  ] }))
  assert.match(html, /You answered/)
  assert.match(html, /Which regions\?<\/span><span class="owner-answers__value">EU · US · and APAC/)
  assert.match(html, /Publish the notes\?<\/span><span class="owner-answers__value">After the review/)
  assert.match(html, /Mail key<\/span><span class="owner-answers__value">Connected\./)
  assert.doesNotMatch(html, /<textarea|<input|<button/, 'history, nothing to act on')
})

test('an answer another participant gave is not credited to the owner', () => {
  const html = renderToStaticMarkup(createElement(OwnerAnswersItem, { answers: [
    { key: 'tone', kind: 'question', prompt: 'How formal?', text: 'Plain', by: 'participant' },
  ] }))
  assert.match(html, /An agent or app answered/)
  assert.doesNotMatch(html, /You answered/)
})

test('a file sent with an answer shows under that answer in its history row', () => {
  const html = renderToStaticMarkup(createElement(OwnerAnswersItem, {
    chatId: 'chat-1',
    attachments: [{ name: 'brief.pdf', size: 3, mime_type: 'application/pdf', request_id: 'r-tone' }],
    answers: [
      { key: 'tone', kind: 'question', prompt: 'How formal?', files: ['brief.pdf'] },
      { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['EU'] },
    ],
  }))
  // The file link itself waits for a media token, which a static render lacks.
  const [tone, regions] = html.split('Which regions?')
  assert.match(tone, /class="chat__attachments"/)
  assert.doesNotMatch(regions, /chat__attachments/)
})

test('an owner_input row says what was asked, by kind, and a stretch counts them', () => {
  const call = (input, status = 'done') => ({ type: 'tool', tool: 'mcp__mobius_control__owner_input', input: JSON.stringify(input), status })
  const cases = [
    [{ op: 'add', key: 'tone', prompt: 'How formal?' }, 'Asked a question', 'Asking a question'],
    [{ op: 'add', key: 'p', kind: 'approval', prompt: 'Publish?' }, 'Asked for approval', 'Asking for approval'],
    [{ op: 'add', key: 'r', kind: 'restart' }, 'Asked for a restart', 'Asking for a restart'],
    [{ op: 'add', key: 's', kind: 'secret', title: 'Mail key' }, 'Asked for a secure input', 'Asking for a secure input'],
    [{ op: 'update', key: 'tone', prompt: 'How formal now?' }, 'Updated a question', 'Updating a question'],
    [{ op: 'update', key: 'p', kind: 'approval' }, 'Updated an approval request', 'Updating an approval request'],
    [{ op: 'withdraw', key: 'tone', reason: 'Moot' }, 'Withdrew a question', 'Withdrawing a question'],
    [{ op: 'resolve', key: 'tone', answer: 'Plain' }, 'Marked a question answered', 'Marking a question answered'],
    [{ op: 'list' }, 'Checked open questions', 'Checking open questions'],
  ]
  for (const [input, past, present] of cases) {
    assert.equal(toolCallLabel(call(input)), past)
    assert.equal(toolCallLabel(call(input, 'running')), present)
  }
  const stretch = [
    call({ op: 'add', key: 'a', prompt: 'A?' }), call({ op: 'add', key: 'b', prompt: 'B?' }),
    call({ op: 'add', key: 'p', kind: 'approval', prompt: 'P?' }), { type: 'tool', tool: 'Bash', input: 'ls', status: 'done' },
  ]
  assert.equal(toolGroupPastSummary(stretch), 'Asked 2 questions, asked for approval, ran a command')
  assert.equal(toolGroupPastSummary([call({ op: 'add', key: 'a', prompt: 'A?' })]), 'Asked a question')
})

const askJson = JSON.stringify({
  op: 'add', key: 'publish', kind: 'approval', prompt: 'Publish the notes?', context: 'They are reviewed.',
  options: [{ label: 'Publish', description: 'Post them now.' }, { label: 'Not now' }],
})

test('what an owner_input call asked is read from JSON or key=value input', () => {
  assert.deepEqual(ownerInputAsked({ tool: 'mcp__mobius_control__owner_input', input: askJson }), {
    op: 'add', key: 'publish', kind: 'approval', prompt: 'Publish the notes?', context: 'They are reviewed.',
    options: [{ label: 'Publish', description: 'Post them now.' }, { label: 'Not now', description: '' }],
  })
  const summary = ownerInputAsked({ tool: 'mcp__mobius_control__owner_input', input: 'op=add, key=tone, prompt=How formal?' })
  assert.deepEqual([summary.op, summary.key, summary.prompt, summary.options], ['add', 'tone', 'How formal?', []])
  assert.equal(ownerInputAsked({ tool: 'mcp__mobius_control__declare_wait', input: askJson }), null)
})

test('the owner_input tool row expands to what the agent asked', () => {
  const t = { type: 'tool', tool: 'mcp__mobius_control__owner_input', tool_use_id: 'ask-1', input: askJson, status: 'done' }
  const render = () => renderToStaticMarkup(createElement(ToolBlock, { t, chatId: 'chat-1', disclosureKey: 'reply:tool:ask-1' }))
  const folded = render()
  assert.match(folded, /aria-expanded="false"[^>]*>[\s\S]*Asked for approval/)
  assert.doesNotMatch(folded, /Publish the notes\?/, 'folded until opened')
  persistDisclosureOpen('chat-1', 'reply:tool:ask-1', true)
  const opened = render()
  assert.match(opened, /Approval/)
  assert.doesNotMatch(opened, /\badd\b|\bpublish\b · /, 'never the op name or the request key')
  assert.match(opened, /Publish the notes\?/)
  assert.match(opened, /They are reviewed\./)
  assert.match(opened, /Publish[\s\S]*Post them now\.[\s\S]*Not now/)
  assert.doesNotMatch(opened, /<textarea|<input|role="radio"/, 'read-only: the panel is where it is answered')
})
