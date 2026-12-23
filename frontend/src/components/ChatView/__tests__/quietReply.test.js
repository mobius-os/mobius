// A finished reply folds everything the agent did between the owner's
// messages into one line above its answer (activityGrouping.foldFinishedReply,
// drawn by AssistantReply and MsgContent). The rule, then the real components
// rendered: across several rows of one reply, what stays on screen, live
// against finished, interrupted and waiting replies, and the order inside the
// opened line. Content is invented.
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

globalThis.location = { origin: 'http://localhost' }
globalThis.window = { location: globalThis.location, innerHeight: 800 }

const vite = await createSsrRenderServer({
  noExternal: ['dompurify'],
  plugins: [{
    name: 'dompurify-ssr-stub', enforce: 'pre',
    resolveId: id => id === 'dompurify' ? '\0dompurify-stub' : null,
    load: id => id === '\0dompurify-stub' ? 'export default { sanitize: value => String(value) }' : null,
  }],
})
after(() => vite.close())
const { default: AssistantReply } = await vite.ssrLoadModule('/src/components/ChatView/AssistantReply.jsx')
const { assistantReplyGroups } = await vite.ssrLoadModule('/src/components/ChatView/assistantReplies.js')
const { _resetDisclosureStateForTests } = await vite.ssrLoadModule('/src/components/ChatView/disclosureState.js')
const {
  foldFinishedReply, foldsIntoReplyLine, replyFoldLabel, staysOutsideReplyFold,
} = await vite.ssrLoadModule('/src/components/ChatView/activityGrouping.js')

const tool = (id, name, input, extra = {}) => ({ type: 'tool', tool: name, tool_use_id: id, input, output: '', status: 'done', ...extra })
const text = content => ({ type: 'text', content })
const thinking = (content, ms) => ({ type: 'thinking', content, duration_ms: ms })
const memory = tool('m1', 'Bash', 'mobius-memory search "recipes"', {
  recall: { status: 'hit', display: { label: 'Searched Memory for recipe notes', detail: 'Found 3 notes.' } },
})
const picture = tool('i1', 'Read', '/data/chats/quiet-chat/media/header.png')
const PROGRESS_1 = 'The app already reads theme colours, so this is mostly wiring.'
const PROGRESS_2 = 'Both files are edited; building now.'
const FINAL = 'Done. A Dark mode switch now sits in the header.'

// One reply in two rows (a steer delivered mid-run joins them), started at 0
// and ended two minutes later.
const twoRows = (last = [tool('t5', 'Bash', 'npm run build'), picture, text(FINAL)]) => [
  { role: 'assistant', id: 'run', ts: 1000, blocks: [
    thinking('Check what reads darkMode first.', 6000),
    tool('t1', 'Read', 'src/a.jsx'),
    memory,
    text(PROGRESS_1),
  ] },
  { role: 'user', id: 'steer', steered: true, hidden: true, content: 'also keep it small' },
  { role: 'assistant', id: 'run:assistant:1', ts: 61000, run_ended_ts: 126000, blocks: [
    tool('t3', 'Edit', 'src/a.jsx'),
    tool('t4', 'Bash', 'grep -rn darkMode src', { output_exit_code: 1, output: 'exit 1' }),
    text(PROGRESS_2),
    ...last,
  ] },
]

function render(messages, { isStreaming = false, open = false } = {}) {
  const group = assistantReplyGroups(messages).get(0)
  const key = `${group.rows[0].key}:reply-fold`
  globalThis.sessionStorage = { getItem: () => JSON.stringify(open ? [key] : []), setItem: () => {} }
  _resetDisclosureStateForTests()
  try {
    return renderToStaticMarkup(createElement(AssistantReply, {
      replyGroup: group,
      activeRowIndex: -1,
      activeMirrorMsg: group.rows.at(-1).message,
      useDbActivePayload: true,
      chatId: 'quiet-chat',
      isStreaming,
      footer: isStreaming ? 'working' : 'settled',
    }))
  } finally {
    delete globalThis.sessionStorage
    _resetDisclosureStateForTests()
  }
}

const rowsOf = messages => assistantReplyGroups(messages).get(0).rows

const FAILED_SERVICE_CALLS = [
  tool('g0', 'mcp__mobius_connector_4_gmail__send_message', '{"to":"a@example.com"}', { status: 'failed' }),
  tool('g2', 'mcp__mobius_connector_4_gmail__send_message', '{"to":"a@example.com"}', { output: '{"isError":true}' }),
  tool('a1', 'mcp__mobius_control__recipes_save_recipe', '{"name":"Soup"}', { status: 'failed' }),
  tool('a2', 'mcp__mobius_control__app_tool', '{"tool":"recipes_save_recipe","arguments":{"name":"Soup"}}', { status: 'failed' }),
]

test('one line for the whole reply, across its rows: progress folds, the answer stays', () => {
  const rows = rowsOf(twoRows())
  const plan = foldFinishedReply(rows)
  assert.equal(plan.headKey, rows[0].key, 'the line sits in the first row, at its first step')
  assert.equal(plan.steps, 5, 'thinking, read, edit and both commands; Memory and the picture are not steps')
  const folded = plan.rows.flatMap(row => row.message.blocks.filter(block => block.reply_folded).map(block => block.content))
  assert.deepEqual(folded, [PROGRESS_1, PROGRESS_2])
  assert.equal(replyFoldLabel(plan), 'Worked for 2 min · 5 steps')
})

test('the owner-facing moments stay out of the line; ordinary work and harmless failures fold', () => {
  for (const item of [
    memory,
    picture,
    tool('p1', 'PeerMessage', '', { peer_message: { direction: 'send', status: 'sent', peers: ['Reviewer'], count: 1, kind: 'note', body: 'hi' } }),
    tool('n1', 'mcp__mobius_control__notify_owner', 'Build finished'),
    tool('s1', 'mcp__mobius_control__send_agent_message', 'note'),
    tool('s2', 'mcp__mobius_control__message_agent', 'follow-up'),
    { type: 'helper_result', id: 'h1', status: 'completed' },
    ...FAILED_SERVICE_CALLS,
  ]) {
    assert.equal(staysOutsideReplyFold(item), true, JSON.stringify(item).slice(0, 80))
    assert.equal(foldsIntoReplyLine(item), false)
  }
  for (const item of [
    tool('b1', 'Bash', 'grep x', { output_exit_code: 1 }),
    tool('e1', 'Edit', 'a.js'),
    tool('g1', 'mcp__mobius_connector_4_gmail__send_message', '{"to":"a@example.com"}', { output: '{"id":"m1"}' }),
    tool('u1', 'mcp__mobius_control__update_goal', '{"complete":true}', { status: 'failed' }), // the agent's to retry
    thinking('…', 10),
    tool('p2', 'PeerMessage', ''), // no card to show: it folds with the rest
  ]) assert.equal(foldsIntoReplyLine(item), true, JSON.stringify(item).slice(0, 80))
  const compact = { type: 'activity', tool_count: 7, entries: [{ idx: 0, item: tool('c1', 'Bash', 'ls') }] }
  assert.equal(foldsIntoReplyLine(compact), true)
  assert.equal(foldsIntoReplyLine({ ...compact, positioned_entries: [{ idx: 'peer-1', item: { type: 'helper_result', status: 'completed' } }] }), false,
    'a compact run holding a helper result stays as it is')
  assert.equal(foldFinishedReply([{ key: 'k', message: { role: 'assistant', blocks: [compact, text(FINAL)] } }]).steps, 7)
})

test('prose stays when it is the answer, leads into a card, shows a picture, or has no work after it', () => {
  const plan = blocks => foldFinishedReply([{ key: 'k', message: { role: 'assistant', blocks } }])
  const work = tool('w', 'Bash', 'ls')
  const marked = blocks => plan(blocks)?.rows[0].message.blocks.filter(block => block.reply_folded).map(block => block.content) ?? null
  assert.equal(plan([text(FINAL)]), null, 'nothing to fold')
  assert.equal(plan([memory, text(FINAL)]), null, 'a Memory lookup alone stays as it is')
  assert.deepEqual(marked([work, text(FINAL)]), [], 'the answer never folds')
  assert.deepEqual(marked([text('First part.'), text('Second part.'), work]), [], 'prose with no work between stays one answer')
  assert.deepEqual(marked([text('Which colour should it use?'), { type: 'question', question_id: 'q', questions: [] }, work, text(FINAL)]), [],
    'prose leading into a question card stays with it')
  assert.deepEqual(marked([text('Here it is: ![header](/x.png)'), work, text(FINAL)]), [], 'prose showing a picture stays')
  assert.deepEqual(marked([text('See the page:\n\n[Open "Plan" →](/shell/?app=pages&intent=artifact:plan)'), work, text(FINAL)]), [], 'a link card stays')
  assert.deepEqual(marked([text('Looking.'), memory, work, text(FINAL)]), ['Looking.'])
  const resumed = foldFinishedReply([
    { key: 'a', message: { role: 'assistant', blocks: [work, text('Paused here.')] } },
    { key: 'b', message: { role: 'assistant', continuation_reason: 'restart', blocks: [work, text(FINAL)] } },
  ])
  assert.deepEqual(resumed.rows.flatMap(row => row.message.blocks.filter(block => block.reply_folded)), [],
    'prose before a continuation card stays')
})

test('an answer never folds behind the closing up or the sign-off that follows it', () => {
  const marked = blocks => foldFinishedReply([{ key: 'k', message: { role: 'assistant', blocks } }])
    .rows[0].message.blocks.filter(block => block.reply_folded).map(block => block.content)
  const work = tool('w', 'Bash', 'ls')
  const report = 'The switch is in.\n\nIt follows your theme until you flip it, and it remembers your choice.'
  const goal = tool('g', 'mcp__mobius_control__update_goal', '{"complete":true}')
  const save = tool('m', 'mcp__mobius_control__memory_remember', 'x', { routine: true })
  for (const closing of [[goal], [save], [thinking('wrap up', 5), goal],
    [tool('r', 'mcp__mobius_control__memory_remember', 'x')], [tool('f', 'mcp__mobius_control__reflection_log_friction', 'x')],
    [{ type: 'activity', tool_count: 2, entries: [{ idx: 0, item: goal }, { idx: 1, item: save }] }]]) {
    assert.deepEqual(marked([work, text('It works.'), ...closing, text('All saved.')]), [], 'bookkeeping is not work')
  }
  const paragraph = `The switch is in the header. ${'It follows your theme until you flip it. '.repeat(4)}`
  for (const answer of [report, paragraph, '- Added the switch\n- Saved the choice', '| Screen | Works |\n| --- | --- |\n| Phone | Yes |']) {
    assert.deepEqual(marked([text(PROGRESS_1), work, text(answer), work, text('Done.')]), [PROGRESS_1],
      'a real answer stays above a short sign-off, notes still fold')
  }
  assert.deepEqual(marked([text('Summary:'), text(paragraph), work, text('Done.')]), [], 'one message stays whole')
  assert.deepEqual(marked([text('Looking.'), thinking('hm', 5), text('Found it.'), work, text(FINAL)]), ['Looking.', 'Found it.'],
    'one message folds whole')
  const split = foldFinishedReply([
    { key: 'a', message: { role: 'assistant', blocks: [work, text(paragraph)] } },
    { key: 'b', message: { role: 'assistant', blocks: [work, text('Done.')] } },
  ])
  assert.ok(!split.rows.some(row => row.message.blocks.some(block => block.reply_folded)), 'an answer ending a row stays')
  assert.deepEqual(marked([text(report), work, text(`${report}\n\nI also checked both themes on a phone-width screen.`)]), [report],
    'an earlier message folds once a fuller answer replaces it')
})

test('the spoken companion of a reply does not count as its answer, and the Listen control never folds', () => {
  const spoken = `<section data-chat-speech hidden>\n<script type="application/mobius-speech+json">${JSON.stringify({
    version: 1, locale: 'en', segments: [{ text: 'A long spoken version. '.repeat(20) }],
  })}</script>\n</section>`
  const answer = 'Mix flour, water and salt, then rest the dough overnight. '.repeat(4).trim()
  const work = tool('w', 'Bash', 'date')
  const folded = (...blocks) => foldFinishedReply([{ key: 'k', message: { role: 'assistant', blocks } }])
    .rows[0].message.blocks.map(block => !!block.reply_folded)
  assert.deepEqual(folded(text(answer), work, text(`Tap **Listen**.\n\n${spoken}`)), [false, false, false])
  assert.deepEqual(folded(text('Short answer.'), work, text(spoken)), [false, false, false], 'only the companion after it')
  assert.deepEqual(folded(text(`Tap **Listen**.\n\n${spoken}`), work, text(answer)), [false, false, false])
  assert.deepEqual(folded(text(PROGRESS_1), work, text(`${answer}\n\n${spoken}`)), [true, false, false], 'progress still folds')
})

test('the line says how long the work took and how many steps', () => {
  assert.equal(replyFoldLabel({ steps: 1, startedAt: 0, endedAt: 40000 }), 'Worked for 40s · 1 step')
  assert.equal(replyFoldLabel({ steps: 12, startedAt: 0, endedAt: 400 }), 'Worked for 1s · 12 steps')
  assert.equal(replyFoldLabel({ steps: 3, startedAt: 0, endedAt: 2 * 3600000 + 5 * 60000 }), 'Worked for 2 h 5 min · 3 steps')
  assert.equal(replyFoldLabel({ steps: 3, startedAt: 1000 }), 'Worked · 3 steps', 'no end time: no duration')
})

test('finished: one closed line, then Memory, the picture and the answer; the rest is behind the line', () => {
  const html = render(twoRows())
  assert.equal(html.match(/class="chat__tools chat__reply-fold"/g)?.length, 1, 'one line for the whole reply')
  assert.match(html, /aria-expanded="false" aria-label="Worked for 2 min · 5 steps"/)
  assert.match(html, /Searched Memory for recipe notes/)
  assert.match(html, /Viewed an image/)
  assert.match(html, new RegExp(FINAL))
  for (const hidden of [PROGRESS_1, PROGRESS_2, 'grep -rn', 'src/a.jsx', 'npm run build', 'exit 1']) {
    assert.ok(!html.includes(hidden), `${hidden} waits behind the line`)
  }
  assert.ok(html.indexOf('Worked for') < html.indexOf('Searched Memory') && html.indexOf('Searched Memory') < html.indexOf('Viewed an image')
    && html.indexOf('Viewed an image') < html.indexOf(FINAL))
})

test('a failed call to a service stays on screen, in words, beside the closed line', () => {
  const html = render(twoRows([FAILED_SERVICE_CALLS[0], text('I could not send it.')]))
  assert.match(html, /aria-expanded="false" aria-label="Worked for/)
  assert.match(html, /Gmail: send message failed/)
  assert.ok(html.indexOf('Gmail: send message failed') < html.indexOf('I could not send it.'))
})

test('live: nothing folds while the agent works', () => {
  const html = render(twoRows(), { isStreaming: true })
  assert.doesNotMatch(html, /chat__reply-fold/)
  assert.match(html, new RegExp(PROGRESS_1))
  assert.match(html, new RegExp(PROGRESS_2))
})

test('opened: every step in the order it happened, with what stayed on screen in its place', () => {
  const html = render(twoRows(), { open: true })
  assert.match(html, /aria-expanded="true" aria-label="Worked for 2 min · 5 steps"/)
  const order = ['Worked for', 'Thought for 6 seconds', 'src/a.jsx', 'Searched Memory', PROGRESS_1, 'grep -rn', PROGRESS_2, 'npm run build', 'Viewed an image', FINAL]
  const at = order.map(part => html.indexOf(part))
  assert.ok(at.every(index => index >= 0), `all shown: ${JSON.stringify(order.filter((_, i) => at[i] < 0))}`)
  assert.deepEqual([...at].sort((a, b) => a - b), at, 'in the original order')
  const count = page => page.split('Searched Memory for recipe notes').length - 1
  assert.equal(count(html), count(render(twoRows())), 'Memory is not repeated inside')
})

test('interrupted: the stop and what led to it read truthfully next to the line', () => {
  const html = render(twoRows([
    tool('t5', 'Bash', 'npm run build', { status: 'running' }),
    text('I was partway through the build.'),
    { type: 'error', message: 'Paused for a platform update.', resumable: true, pause: { kind: 'restart' } },
  ]))
  assert.match(html, /chat__reply-fold/)
  assert.match(html, /I was partway through the build\./, 'prose leading into the stop stays')
  assert.match(html, /class="[^"]*chat__text--error[^"]*"[\s\S]*Paused/, 'the pause card stands on its own')
  assert.ok(!html.includes(PROGRESS_2), 'earlier progress still folds')
})

test('waiting on the owner: the question and its lead-in stay on screen', () => {
  const html = render(twoRows([
    text('Which accent colour should the switch use?'),
    { type: 'question', question_id: 'accent', questions: [{ question: 'Accent colour?', options: [] }] },
  ]))
  assert.match(html, /chat__reply-fold/)
  assert.match(html, /Which accent colour should the switch use\?/)
  assert.match(html, /Accent colour\?/)
})
