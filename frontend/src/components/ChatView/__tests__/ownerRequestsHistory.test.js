/* What owner requests leave in the transcript: the answered block, read-only,
 * where it was asked, and the agent's own owner_input tool row, which expands
 * to what it asked. */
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

const vite = await createSsrRenderServer()
after(() => vite.close())
const { AnsweredBlock, AsideTrace, MessageApprovalRecord } = await vite.ssrLoadModule('/src/components/ChatView/OwnerRequestsPanel.jsx')
const { isAnswerRecord, isMessageApproval, recordedSettlementIds } = await vite.ssrLoadModule('/src/components/ChatView/ownerRequests.js')
const { default: ToolBlock } = await vite.ssrLoadModule('/src/components/ChatView/ToolBlock.jsx')
const { ownerInputAsked, toolCallLabel } = await vite.ssrLoadModule('/src/components/ChatView/toolActivityLabel.js')
const { toolGroupPastSummary } = await vite.ssrLoadModule('/src/components/ChatView/groupBlocks.js')
const { _resetDisclosureStateForTests, persistDisclosureOpen } = await vite.ssrLoadModule('/src/components/ChatView/disclosureState.js')

beforeEach(() => { values.clear(); _resetDisclosureStateForTests() })

const regionsAsked = { id: 'r-regions', kind: 'question', prompt: 'Which regions?', multiple: true,
  options: [{ id: '0', label: 'EU' }, { id: '1', label: 'US' }, { id: '2', label: 'APAC' }] }

test('an answer leaves the block read-only with no duplicate unanswered trace', () => {
  const html = renderToStaticMarkup(createElement(AnsweredBlock, {
    answers: [
      { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['EU', 'US'], chosen: ['0', '1'], text: 'and APAC soon', asked: regionsAsked },
      { key: 'publish', kind: 'approval', prompt: 'Publish the notes?', selected: ['Not now'], chosen: ['1'],
        asked: { id: 'r-publish', kind: 'approval', prompt: 'Publish the notes?', options: [{ id: '0', label: 'Publish' }, { id: '1', label: 'Not now' }] } },
    ],
  }))
  assert.doesNotMatch(html, /You answered/)
  // Every option is still there, the picked ones marked, like the block drew them.
  assert.equal((html.match(/role="checkbox"/g) || []).length, 3)
  assert.equal((html.match(/aria-checked="true"/g) || []).length, 3, 'EU, US and Not now')
  assert.match(html, /owner-requests__opt--on[^"]*"[\s\S]*EU/)
  assert.match(html, /owner-requests__opt--dim[^"]*"[\s\S]*APAC/)
  assert.match(html, /<textarea[^>]*readOnly=""[^>]*>and APAC soon<\/textarea>|<textarea[^>]*readonly=""[^>]*>and APAC soon<\/textarea>/i)
  assert.match(html, />Approval</)
  // Unanswered prompts are represented by their one saved-origin trace, not duplicated in this answer card.
  assert.doesNotMatch(html, /more asked, not answered here/)
  assert.doesNotMatch(html, /What is it called\?/)
  // The block's own foot as sent: the same Submitted button, disabled, so
  // the record is the block greyed at its size, with nothing to submit.
  assert.match(html, /<div class="owner-requests__foot"><button type="button" class="qcard__submit" disabled="">Submitted<\/button><\/div>/)
  assert.equal((html.match(/qcard__submit/g) || []).length, 1)
})

test('a Restart now pressed from the block shows in its record as it stands: requested, then restarted or refused', () => {
  const asked = { id: 'r-restart', kind: 'restart', prompt: 'Restart Möbius now?', options: [] }
  const record = (status, reason) => renderToStaticMarkup(createElement(AnsweredBlock, { answers: [
    { key: 'pick', kind: 'question', prompt: 'Which one?', selected: ['A'], chosen: ['0'],
      asked: { id: 'r-pick', kind: 'question', prompt: 'Which one?', options: [{ id: '0', label: 'A' }] } },
    { key: 'restart', kind: 'restart', prompt: asked.prompt, restart: status, restart_reason: reason, asked },
  ] }))
  const requested = record('restart_requested')
  assert.match(requested, /Restart now/)
  assert.match(requested, /Requested\. Restarts once work finishes\./)
  assert.doesNotMatch(requested, /not answered here/)
  const restarted = record('activated')
  assert.match(restarted, /Möbius restarted/)
  assert.doesNotMatch(restarted, /Requested\. Restarts once work finishes|not answered here/)
  assert.equal((restarted.match(/aria-checked="true"/g) || []).length, 2, 'A and Restart now')
  // Refused after it was accepted: never "restarted", and why when it is known.
  const locked = record('restart_refused', 'platform_source_locked')
  assert.match(locked, /Not restarted: Git had Möbius’s own source locked/)
  assert.match(record('restart_refused'), /Not restarted; nothing was stopped/)
  assert.doesNotMatch(locked, /Möbius restarted|Requested\. Restarts/)
})

test('a record saved before answers kept their request shows its picks and text in the block layout', () => {
  const html = renderToStaticMarkup(createElement(AnsweredBlock, { answers: [
    { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['EU', 'US'], text: 'and APAC' },
    { key: 'publish', kind: 'approval', prompt: 'Publish the notes?', text: 'After the review' },
    { key: 'mail', kind: 'secret', prompt: 'Mail key', text: 'Connected.' },
  ] }))
  assert.doesNotMatch(html, /You answered/)
  assert.equal((html.match(/aria-checked="true"/g) || []).length, 2)
  assert.match(html, />and APAC<\/textarea>/)
  assert.match(html, />After the review<\/textarea>/)
  assert.match(html, /Secure input[\s\S]*Mail key[\s\S]*Connected\./)
  assert.doesNotMatch(html, /not answered here/)
  // It was never this block greyed in place, so it holds no size: no empty
  // foot with a lone "Submitted" under one reply.
  assert.match(html, /owner-requests--record-bare/)
  assert.doesNotMatch(html, /owner-requests__foot|Submitted/)
})

test('an approval the owner gave in a message they typed shows its action and their words, never a tapped card', () => {
  // The record the server writes (owner_input_requests.stage_owner_message_record).
  const record = { role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'owner_message_approval',
    cid: 'owner-message-approval:r-1', content: '', owner_answers: [
      { key: 'pr-status-abc', kind: 'approval', prompt: 'Merge example/project#7 at aaaaaaa',
        selected: ['Approved in your message'], text: '\u201cYes, merge it once the review is all clear.\u201d' },
    ] }
  assert.equal(isAnswerRecord(record), true)
  assert.deepEqual(recordedSettlementIds([record]), [], 'it settles no request the block draws')
  assert.equal(isMessageApproval(record), true)
  assert.equal(isMessageApproval({ ...record, continuation_reason: 'question_answer' }), false)
  const html = renderToStaticMarkup(createElement(MessageApprovalRecord, { chatId: 'chat-1', rowKey: 'k', answers: record.owner_answers }))
  assert.match(html, /data-tool-kind="approved"/)
  assert.match(html, /You approved: Merge example\/project#7 at aaaaaaa/)
  assert.match(html, /hidden="">In your message: \u201cYes, merge it once the review is all clear\.\u201d/)
  assert.doesNotMatch(html, /qcard|aria-checked|textarea|owner-requests__foot|Submitted|You answered/)
})

test('words that settled a card show the option they chose, so a typed no never reads as a yes', () => {
  const html = renderToStaticMarkup(createElement(MessageApprovalRecord, { chatId: 'chat-1', rowKey: 'k', answers: [
    { key: 'publish-notes', kind: 'approval', prompt: 'Publish the notes?', selected: ['Not now'], text: '\u201cno, leave it\u201d' },
  ] }))
  assert.match(html, /You answered \u201cNot now\u201d: Publish the notes\?/)
  assert.match(html, /data-tool-kind="ask"/)
  assert.doesNotMatch(html, /You approved|data-tool-kind="approved"/)
})

test('leave to change Möbius from a typed message is shown as this chat only, not as an approval', () => {
  const html = renderToStaticMarkup(createElement(MessageApprovalRecord, { chatId: 'chat-1', rowKey: 'k', answers: [
    { key: 'edit-mode', kind: 'edit_mode', prompt: 'Let the agent change Möbius itself?',
      selected: ['Allowed in this chat by your message'], text: '\u201cFix the tray in Möbius.\u201d' },
  ] }))
  assert.match(html, /Allowed in this chat by your message: Let the agent change Möbius itself\?/)
  assert.doesNotMatch(html, /You approved/)
})

test('an answer another participant gave is not credited to the owner', () => {
  const html = renderToStaticMarkup(createElement(AnsweredBlock, { answers: [
    { key: 'tone', kind: 'question', prompt: 'How formal?', text: 'Plain', by: 'participant' },
  ] }))
  assert.doesNotMatch(html, /An agent or app answered/)
  assert.doesNotMatch(html, /You answered/)
})

test('a file sent with an answer shows under that answer in its record', () => {
  const html = renderToStaticMarkup(createElement(AnsweredBlock, {
    chatId: 'chat-1',
    attachments: [{ name: 'brief.pdf', size: 3, mime_type: 'application/pdf', request_id: 'r-tone' }],
    answers: [
      { key: 'tone', kind: 'question', prompt: 'How formal?', files: ['brief.pdf'] },
      { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['EU'] },
    ],
  }))
  // The card it was attached as, read-only: no remove, the same size.
  const [tone, regions] = html.split('Which regions?')
  assert.match(tone, /class="chat__attach-card chat__attach-card--file" title="brief\.pdf"/)
  assert.doesNotMatch(tone, /chat__attach-card-remove/)
  assert.doesNotMatch(regions, /chat__attach-card/)
})

test('an owner_input row says what was asked, by kind, and a stretch counts them', () => {
  const call = (input, status = 'done') => ({ type: 'tool', tool: 'mcp__mobius_control__owner_input', input: JSON.stringify(input), status })
  const cases = [
    [{ op: 'add', key: 'tone', prompt: 'How formal?' }, 'Asked a question', 'Asking a question'],
    [{ op: 'add', key: 'p', kind: 'approval', prompt: 'Publish?' }, 'Asked for approval', 'Asking for approval'],
    [{ op: 'add', key: 'r', kind: 'restart' }, 'Asked for a restart', 'Asking for a restart'],
    [{ op: 'add', key: 's', kind: 'secret', title: 'Mail key' }, 'Asked for a secure input', 'Asking for a secure input'],
    [{ op: 'add', key: 'e', kind: 'edit_mode', reason: 'Fix the sidebar' }, 'Asked to change Möbius', 'Asking to change Möbius'],
    [{ op: 'withdraw', key: 'e', kind: 'edit_mode', reason: 'Moot' }, 'Withdrew a request to change Möbius', 'Withdrawing a request to change Möbius'],
    [{ op: 'update', key: 'tone', prompt: 'How formal now?' }, 'Updated a question', 'Updating a question'],
    [{ op: 'update', key: 'p', kind: 'approval' }, 'Updated an approval request', 'Updating an approval request'],
    [{ op: 'withdraw', key: 'tone', reason: 'Moot' }, 'Withdrew a question', 'Withdrawing a question'],
    [{ op: 'resolve', key: 'tone', answer: 'Plain' }, 'Recorded an answer', 'Recording an answer'],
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
    count: 1, failed: false, error: '', answer: '', source: '', reason: '',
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

test('a request closed without an answer uses the same quiet trace, not an empty block', () => {
  const closed = { id: 'r-title', kind: 'question', prompt: 'What is it called?', options: [] }
  // Its record draws nothing where it was closed; its trace stands for it.
  assert.equal(renderToStaticMarkup(createElement(AnsweredBlock, { answers: [] })), '')
  const render = () => renderToStaticMarkup(createElement(AsideTrace, {
    chatId: 'old', rowKey: 'mark', asked: [closed, { ...closed, id: 'r-tone' }],
  }))
  assert.match(render(), /aria-expanded="false"[\s\S]*trace-list" hidden/)
  persistDisclosureOpen('old', 'mark', true)
  const trace = render()
  assert.match(trace, /aria-expanded="true"/)
  assert.doesNotMatch(trace, /trace-list" hidden/)
  assert.match(trace, /What is it called\?/)
  assert.equal((trace.match(/<li title="What is it called\?"/g) || []).length, 2)
  assert.doesNotMatch(trace, /<input|<textarea|qcard|Submitted/)
})

test('a refused attempt and a recorded answer stay distinct live and on compact reload', () => {
  const base = { type: 'tool', tool: 'mobius_control:owner_input', status: 'done' }
  const input = JSON.stringify({ op: 'resolve', key: 'format', source: 'owner_message', answer: 'Plain text' })
  const saved = { ...base, input, resolution_prompt: 'Which format?' }
  const failed = { ...base, input, output: JSON.stringify({ content: [
    { type: 'text', text: JSON.stringify({ error: { code: 'refused', message: 'A reason is required.' } }) },
  ] }) }
  const compact = (failed, count = 1) => ({ ...base, request_summary: { op: 'resolve', kind: 'question', failed, count } })
  assert.equal(toolCallLabel({ ...saved, observation: { outcome: 'failed' } }), 'Could not record an answer')
  assert.equal(toolCallLabel({ ...saved, output_exit_code: 1 }), 'Could not record an answer')
  const rejected = { ...base, input, output: JSON.stringify({ isError: true, content: [{ text: 'Invalid request' }] }) }
  assert.equal(toolCallLabel(rejected), 'Could not record an answer')
  assert.equal(toolGroupPastSummary([failed, rejected]), '2 failed attempts to record an answer')
  assert.equal(toolGroupPastSummary([failed, saved]), 'Could not record an answer, recorded an answer')
  assert.equal(toolGroupPastSummary([compact(true), compact(false)]), toolGroupPastSummary([failed, saved]))
  assert.equal(toolGroupPastSummary([compact(false, 4)]), 'Recorded 4 answers')
  assert.equal(toolGroupPastSummary([base]), 'Question activity')
  persistDisclosureOpen('ch', 'answer', true)
  const render = t => renderToStaticMarkup(createElement(ToolBlock, { t, chatId: 'ch', disclosureKey: 'answer' }))
  assert.match(render(saved), /Which format\?[\s\S]*From your message[\s\S]*Plain text/)
  assert.match(render(failed), /Could not record an answer[\s\S]*A reason is required/)
  assert.doesNotMatch(render(failed), /Plain text|From your message/)
  assert.match(render({ ...base, input: 'op=resolve, source=found, answer=Markdown, reason=Export settings' }),
    /Found by the agent[\s\S]*Markdown[\s\S]*Export settings/)
})
