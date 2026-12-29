// While the agent works a reply shows everything; once it ends, its work folds
// into one block above the answer (activityGrouping.foldFinishedReply, drawn
// by AssistantReply, MsgContent and ReplyFoldLine). The rule, then the real
// components rendered: across several rows of one reply, what stays on screen,
// live against finished, interrupted and waiting replies, and the order inside
// the opened block. Content is invented.
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import MOMENTS from '../../../../../backend/tests/fixtures/reply_moments.json' with { type: 'json' }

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
const { PeerTimelineContext } = await vite.ssrLoadModule('/src/components/ChatView/peerTimelineContext.js')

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

function render(messages, { isStreaming = false, open = false, at = 0, positions = new Map(), slots } = {}) {
  const group = assistantReplyGroups(messages, { slots }).get(at)
  const active = isStreaming ? group.rows.length - 1 : -1
  const key = `${group.rows[0].key}:reply-fold`
  globalThis.sessionStorage = { getItem: () => JSON.stringify(open ? [key] : []), setItem: () => {} }
  _resetDisclosureStateForTests()
  try {
    return renderToStaticMarkup(createElement(QueryClientProvider, { client: new QueryClient() }, createElement(PeerTimelineContext.Provider, {
      value: { tools: new Map(), positions },
    }, createElement(AssistantReply, {
      replyGroup: group,
      activeRowIndex: active,
      activeMirrorMsg: group.rows.at(-1).message,
      useDbActivePayload: true,
      chatId: 'quiet-chat',
      isStreaming,
      footer: isStreaming ? 'working' : 'settled',
    }))))
  } finally {
    delete globalThis.sessionStorage
    _resetDisclosureStateForTests()
  }
}

const blocksOf = html => html.match(/class="chat__tools chat__reply-fold"/g)?.length ?? 0
// The opened block's body: it holds lists inside lists only for its own rows.
const BODY = /<ul id="[^"]*" class="chat__reply-fold-body"[\s\S]*?<\/ul>/
const rowsOf = messages => assistantReplyGroups(messages).get(0).rows
// The block's closed or opened line and its words.
const line = (state, words) => new RegExp(`aria-expanded="${state}"[^>]*>(?:(?!</button>)[\\s\\S])*${words}`)

const FAILED_SERVICE_CALLS = [
  tool('g0', 'mcp__mobius_connector_4_gmail__send_message', '{"to":"a@example.com"}', { status: 'failed' }),
  tool('g2', 'mcp__mobius_connector_4_gmail__send_message', '{"to":"a@example.com"}', { output: '{"isError":true}' }),
  tool('a1', 'mcp__mobius_control__recipes_save_recipe', '{"name":"Soup"}', { status: 'failed' }),
  tool('a2', 'mcp__mobius_control__app_tool', '{"tool":"recipes_save_recipe","arguments":{"name":"Soup"}}', { status: 'failed' }),
]

test('one block for the whole reply, across its rows: all work folds, the answer stays', () => {
  const plan = foldFinishedReply(rowsOf(twoRows()))
  assert.equal(plan.steps, 7, 'thinking, read, Memory, edit, both commands and the picture')
  const folded = plan.rows.flatMap(row => row.message.blocks.filter(block => block.reply_folded).map(block => block.content))
  assert.deepEqual(folded, [PROGRESS_1, PROGRESS_2])
  assert.equal(replyFoldLabel(plan), 'Worked for 2 min · 7 steps')
})

test('everything the agent did folds, except a failed call to a service or an app', () => {
  for (const item of FAILED_SERVICE_CALLS) {
    assert.equal(staysOutsideReplyFold(item), true, JSON.stringify(item))
    assert.equal(foldsIntoReplyLine(item), false)
  }
  for (const item of [
    memory,
    picture,
    tool('p1', 'PeerMessage', '', { peer_message: { direction: 'send', status: 'sent', peers: ['Reviewer'], count: 1, kind: 'note', body: 'hi' } }),
    tool('n1', 'mcp__mobius_control__notify_owner', 'Build finished'),
    { type: 'helper_result', id: 'h1', status: 'completed' },
    tool('b1', 'Bash', 'grep x', { output_exit_code: 1 }),
    tool('e1', 'Edit', 'a.js'),
    tool('g1', 'mcp__mobius_connector_4_gmail__send_message', '{"to":"a@example.com"}', { output: '{"id":"m1"}' }),
    tool('u1', 'mcp__mobius_control__update_goal', '{"complete":true}', { status: 'failed' }), // the agent's to retry
    { type: 'context_compaction' },
    thinking('…', 10),
  ]) assert.equal(foldsIntoReplyLine(item), true, JSON.stringify(item).slice(0, 80))
  for (const item of [text('hi'), { type: 'question' }, { type: 'error' }]) {
    assert.equal(foldsIntoReplyLine(item), false, item.type)
  }
  const compact = { type: 'activity', tool_count: 7, entries: [{ idx: 0, item: tool('c1', 'Bash', 'ls') }] }
  assert.equal(foldsIntoReplyLine(compact), true)
  assert.equal(foldFinishedReply([{ key: 'k', message: { role: 'assistant', blocks: [compact, text(FINAL)] } }]).steps, 7)
})

test('prose stays when it is the answer, leads into a card, shows a picture, or has no work after it', () => {
  const plan = blocks => foldFinishedReply([{ key: 'k', message: { role: 'assistant', blocks } }])
  const work = tool('w', 'Bash', 'ls')
  const marked = blocks => plan(blocks)?.rows[0].message.blocks.filter(block => block.reply_folded).map(block => block.content) ?? null
  assert.equal(plan([text(FINAL)]), null, 'nothing to fold')
  assert.equal(plan([FAILED_SERVICE_CALLS[0], text(FINAL)]), null, 'a failed service call alone stays as it is')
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
    [{ type: 'activity', tool_count: 2, entries: [{ idx: 0, item: goal }, { idx: 1, item: save }] }],
    // As saved: one thought stands for all, and repeated steps are left out.
    [{ type: 'activity', tool_count: 4, thinking_count: 2, entries: [{ idx: 0, item: goal }, { idx: 1, item: thinking('', 5) }] }]]) {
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

test("an app's view in a reply does not count as its answer, and never folds", () => {
  const view = `\`\`\`mobius-app\n${JSON.stringify({ app: 'example', interaction: 'view', intent: 'show:reply', title: 'Example',
    data: { text: 'Content for the app. '.repeat(20) } })}\n\`\`\``
  const answer = 'Mix flour, water and salt, then rest the dough overnight. '.repeat(4).trim()
  const work = tool('w', 'Bash', 'date')
  const folded = (...blocks) => foldFinishedReply([{ key: 'k', message: { role: 'assistant', blocks } }])
    .rows[0].message.blocks.map(block => !!block.reply_folded)
  assert.deepEqual(folded(text(answer), work, text(`Here it is.\n\n${view}`)), [false, false, false])
  assert.deepEqual(folded(text('Short answer.'), work, text(view)), [false, false, false], 'only the view after it')
  assert.deepEqual(folded(text(`Here it is.\n\n${view}`), work, text(answer)), [false, false, false])
  assert.deepEqual(folded(text(PROGRESS_1), work, text(`${answer}\n\n${view}`)), [true, false, false], 'progress still folds')
})

test('a progress note folds with its work when a Goal card closed that work; prose right before the card stays', () => {
  const goal = { type: 'goal_history', summary: { id: 'g', objective: 'Add dark mode', status: 'completed' } }
  const closeGoal = tool('u', 'mcp__mobius_control__update_goal', '{"complete":true}')
  const folded = (...blocks) => foldFinishedReply([{ key: 'k', message: { role: 'assistant', blocks } }])
    .rows[0].message.blocks.map(block => !!block.reply_folded)
  const work = tool('w', 'Bash', 'npm run build')
  assert.deepEqual(folded(text(PROGRESS_1), work, closeGoal, goal, text(FINAL)), [true, false, false, false, false])
  assert.deepEqual(folded(work, text(PROGRESS_1), closeGoal, goal, text(FINAL)), [false, false, false, false, false])
  assert.deepEqual(folded(text(PROGRESS_1), work, closeGoal, goal), [false, false, false, false], 'the only prose is the answer')
})

test('a progress note folds although the conversation was compacted before or after its work', () => {
  const compacted = { type: 'context_compaction', compaction_id: 'c' }
  const work = tool('w', 'Bash', 'npm run build')
  const folded = (...blocks) => foldFinishedReply([{ key: 'k', message: { role: 'assistant', blocks } }])
    .rows[0].message.blocks.map(block => !!block.reply_folded)
  assert.deepEqual(folded(text(PROGRESS_1), work, compacted, text(FINAL)), [true, false, false, false])
  assert.deepEqual(folded(text(PROGRESS_1), compacted, work, text(FINAL)), [true, false, false, false])
  assert.deepEqual(folded(work, text(FINAL), compacted), [false, false, false], 'the answer stays')
})

test('the block says how long the work took and how many steps', () => {
  assert.equal(replyFoldLabel({ steps: 1, startedAt: 0, endedAt: 40000 }), 'Worked for 40s · 1 step')
  assert.equal(replyFoldLabel({ steps: 12, startedAt: 0, endedAt: 400 }), 'Worked for 1s · 12 steps')
  assert.equal(replyFoldLabel({ steps: 3, startedAt: 0, endedAt: 2 * 3600000 + 5 * 60000 }), 'Worked for 2 h 5 min · 3 steps')
  assert.equal(replyFoldLabel({ steps: 3, startedAt: 1000 }), 'Worked · 3 steps', 'no end time: no duration')
})

// What someone else's agent did reaches this screen as bare markers.
const work = { type: 'work' }
const minorWork = { type: 'work', minor: true }
const guestRows = (...blocks) => [{ role: 'assistant', id: 'run', ts: 1000, run_ended_ts: 126000, blocks }]

test('a reply whose steps only its owner is sent says how long it took, and opens on its notes alone', () => {
  const rows = guestRows(work, text(PROGRESS_1), work, text(FINAL))
  assert.equal(replyFoldLabel(foldFinishedReply(rowsOf(rows))), 'Worked for 2 min')
  const closed = render(rows)
  assert.match(closed, line('false', 'Worked for 2 min'))
  assert.ok(!closed.includes(PROGRESS_1) && closed.includes(FINAL))
  const [body] = render(rows, { open: true }).match(BODY)
  assert.ok(body.includes(PROGRESS_1) && !body.includes('Worked'), 'no empty rows between the notes')
  // Nothing to open: the line is no button.
  const bare = render(guestRows(work, text(FINAL)))
  assert.ok(bare.includes('Worked for 2 min') && !bare.includes('aria-expanded') && !BODY.test(bare))
})

test('while it works, such a reply shows that and nothing more', () => {
  const html = render(guestRows(work, text(PROGRESS_1), work), { isStreaming: true })
  assert.match(html, /chat__activity--done(?:(?!chat__activity--running)[\s\S])*Worked[\s\S]*chat__activity--running[\s\S]*Working/)
  assert.ok(html.includes(PROGRESS_1) && blocksOf(html) === 0 && !html.includes('aria-expanded'))
})

test('an answer stays although such a reply saved something and signed off after it', () => {
  const folded = (...blocks) => foldFinishedReply(rowsOf(guestRows(...blocks)))
    .rows[0].message.blocks.map(block => !!block.reply_folded)
  assert.deepEqual(folded(work, text('Your train leaves at 9:40.'), minorWork, text('Saved.')), [false, false, false, false])
  assert.deepEqual(folded(work, text('Checking the times.'), work, text('It leaves at 9:40.')), [false, true, false, false])
})

test('finished: one closed block, then the answer; the rest is inside it', () => {
  const html = render(twoRows())
  assert.equal(blocksOf(html), 1, 'one block for the whole reply')
  assert.match(html, line(false, 'Worked for 2 min · 7 steps'))
  assert.match(html, new RegExp(FINAL))
  for (const hidden of ['Searched Memory', 'Viewed an image', PROGRESS_1, PROGRESS_2, 'grep -rn', 'src/a.jsx', 'npm run build', 'exit 1']) {
    assert.ok(!html.includes(hidden), `${hidden} waits inside`)
  }
  assert.ok(html.indexOf('Worked for') < html.indexOf(FINAL))
})

test('a failed call to a service stays on screen, in words, under the closed block', () => {
  const html = render(twoRows([FAILED_SERVICE_CALLS[0], text('I could not send it.')]))
  assert.match(html, line(false, 'Worked for'))
  assert.match(html, /Gmail: send message failed/)
  assert.ok(html.indexOf('Gmail: send message failed') < html.indexOf('I could not send it.'))
  const opened = render(twoRows([FAILED_SERVICE_CALLS[0], text('I could not send it.')]), { open: true })
  assert.equal(opened.split('Gmail: send message failed').length, html.split('Gmail: send message failed').length, 'and is not repeated inside')
})

// The reply mid-run: the build is the step it is on.
const running = () => twoRows([tool('t5', 'Bash', 'npm run build', { status: 'running' })])

test('live: everything shows where it happens, and nothing has folded', () => {
  for (const open of [false, true]) {
    const html = render(running(), { isStreaming: true, open })
    assert.equal(blocksOf(html), 0)
    const at = ['Searched Memory', PROGRESS_1, 'Edited', PROGRESS_2, 'npm run build'].map(part => html.indexOf(part))
    assert.ok(at.every(index => index >= 0), `all shown: ${at}`)
    assert.deepEqual([...at].sort((a, b) => a - b), at, 'in order')
  }
})

test('live, waiting on the owner: the work and the question both show', () => {
  const html = render(twoRows([{ type: 'question', question_id: 'accent', questions: [{ question: 'Accent colour?', options: [] }] }]), { isStreaming: true })
  assert.equal(blocksOf(html), 0)
  assert.match(html, /Accent colour\?/)
  assert.match(html, new RegExp(PROGRESS_2))
})

test('a question drawn as its card is no step, and never takes the line with it', () => {
  const asked = [
    { role: 'assistant', id: 'run', ts: 1000, blocks: [
      text('Which header?'),
      tool('q1', 'AskUserQuestion', '{}'),
      { type: 'question', question_id: 'q', questions: [{ question: 'Header?', options: [] }], answers: { 'Header?': 'Top' } },
    ] },
    { role: 'user', id: 'steer', steered: true, hidden: true, content: 'go on' },
    { role: 'assistant', id: 'run:assistant:1', ts: 61000, run_ended_ts: 126000, blocks: [
      tool('t1', 'Bash', 'npm run lint'), tool('t2', 'Bash', 'npm run build'), text(FINAL),
    ] },
  ]
  assert.equal(foldFinishedReply(rowsOf(asked)).steps, 2)
  const html = render(asked)
  assert.equal(blocksOf(html), 1)
  assert.match(html, /Header\?/, 'the card stays')
})

test('opened: every step in the order it happened, in one place, above the answer', () => {
  const html = render(twoRows(), { open: true })
  assert.match(html, line(true, 'Worked for 2 min · 7 steps'))
  const order = ['Worked for', 'Searched Memory', PROGRESS_1, 'Edited', PROGRESS_2, 'npm run build', 'Viewed an image', FINAL]
  const at = order.map(part => html.indexOf(part))
  assert.ok(at.every(index => index >= 0), `all shown: ${JSON.stringify(order.filter((_, i) => at[i] < 0))}`)
  assert.deepEqual([...at].sort((a, b) => a - b), at, 'in the original order')
  assert.equal(html.match(/class="chat__reply-fold-body"/g).length, 1)
  assert.equal(html.replace(BODY, ''), render(twoRows()).replace(BODY, '').replace('aria-expanded="false"', 'aria-expanded="true"'),
    'nothing outside the block changes when it opens')
})

test('a reply keeps text that stays between its steps in place, with all its work in the one block', () => {
  const report = `The switch is in the header. ${'It follows your theme until you flip it. '.repeat(4)}`
  const messages = [{ role: 'assistant', id: 'run', ts: 1000, run_ended_ts: 61000, blocks: [
    tool('t1', 'Edit', 'src/a.jsx'), text(report), tool('t2', 'Read', 'src/b.jsx'), text('Done.'),
  ] }]
  const closed = render(messages)
  assert.ok(closed.indexOf('Worked for') < closed.indexOf('The switch is in the header') && !closed.includes('Edited code'))
  const html = render(messages, { open: true })
  const at = ['Worked for', 'Edited code, read a file', 'The switch is in the header', 'Done.'].map(part => html.lastIndexOf(part))
  assert.deepEqual([...at].sort((a, b) => a - b), at, 'the later step opens under the tapped line, not further down')
})

test('messages between agents and helper results fold with the work they arrived in', () => {
  const messages = twoRows()
  const helper = { type: 'helper_result', id: 'h1', activityId: 'h1', helperName: 'Reviewer', name: 'Reviewer', title: 'Reviewing the switch', status: 'completed', ts: 50000 }
  const positions = new Map([['run:assistant:1', [{ ...helper, display_position: { assistant_message_id: 'run:assistant:1', block_index: 2 } }]]])
  const slots = new Map([[1, [{ ...helper, id: 'h2', activityId: 'h2', title: 'Checking the colours' }]]])
  const count = (html, words) => html.split(words).length > 1
  for (const [options, expected] of [[{}, false], [{ open: true }, true], [{ isStreaming: true }, true]]) {
    const html = render(messages, { ...options, positions, slots })
    // One arrived inside a stretch of steps, one between the reply's two rows.
    if (options.open) assert.equal(html.match(/data-key=/g).length, 2, 'folded, they are not rows of the conversation')
    for (const words of ['exchanged messages', 'Checking the colours']) assert.equal(count(html, words), expected, `${words} ${JSON.stringify(options)}`)
  }
})

test('interrupted: the stop and what led to it stay, under the block', () => {
  const html = render(twoRows([
    tool('t5', 'Bash', 'npm run build', { status: 'running' }),
    text('I was partway through the build.'),
    { type: 'error', message: 'Paused for a platform update.', resumable: true, pause: { kind: 'restart' } },
  ]))
  assert.match(html, line(false, 'Worked for'), 'a stopped run reads as finished work, not as Working')
  assert.doesNotMatch(html, /Working/)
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

test('a resumed run is its own reply: the paused part folds, the running part shows', () => {
  const messages = [
    { role: 'assistant', id: 'run', ts: 1000, blocks: [tool('t1', 'Read', 'src/a.jsx'), text('Paused here for the update.')] },
    { role: 'assistant', id: 'run:resume', ts: 61000, run_ended_ts: 121000, continuation_reason: 'restart', blocks: [
      text('Picking the switch back up.'), tool('t2', 'Edit', 'src/a.jsx'), tool('t3', 'Bash', 'npm run build'), text(FINAL),
    ] },
  ]
  assert.equal(assistantReplyGroups(messages).size, 2, 'the continuation starts its own reply')
  const earlier = render(messages)
  assert.match(earlier, line(false, 'Worked · 1 step'), 'no end time: no duration')
  assert.match(earlier, /Paused here for the update\./)
  const resumed = render(messages, { isStreaming: true, at: 1 })
  assert.equal(blocksOf(resumed), 0)
  assert.match(resumed, /Picking the switch back up/)
  const ended = render(messages, { at: 1 })
  assert.match(ended, line(false, 'Worked for 1 min · 2 steps'))
  assert.ok(ended.indexOf('chat__answer-cause') < ended.indexOf('Worked for'), 'what restarted it still leads the reply')
})

test('the shell and the saved copy agree on which calls stay beside the block', () => {
  const call = ({ tool: name, input, ...extra }) => tool('c1', name, input, extra)
  for (const item of MOMENTS.stand_alone) assert.equal(staysOutsideReplyFold(call(item)), true, JSON.stringify(item))
  for (const item of MOMENTS.fold) assert.equal(foldsIntoReplyLine(call(item)), true, JSON.stringify(item))
})

// Every row's words, in order: the block's line first.
const shown = html => [...html.matchAll(/class="chat__(?:activity-label-text|tool-name)"[^>]*>([^<]*)</g)].map(match => match[1])

test('a saved reply shows the same block, count and rows as before it was saved', () => {
  const steps = [thinking('a', 10), tool('s1', 'Bash', 'ls'), thinking('b', 10), tool('s2', 'Bash', 'pwd')]
  const failed = FAILED_SERVICE_CALLS.slice(0, 2)
  const later = [tool('s3', 'Bash', 'npm test'), thinking('c', 10), tool('s4', 'Edit', 'a.js')]
  const run = (start, blocks) => ({
    type: 'activity', activity_id: `0:${start}`, message_index: 0, start, end: start + blocks.length,
    tool_count: blocks.filter(block => block.type === 'tool').length,
    thinking_count: blocks.filter(block => block.type === 'thinking').length,
    entries: blocks.filter((block, at) => block.type === 'tool' || at === blocks.findIndex(other => other.type === 'thinking'))
      .map((item, at) => ({ item, idx: start + at })),
  })
  const reply = blocks => [{ role: 'assistant', id: 'run', ts: 1000, run_ended_ts: 126000, blocks: [...blocks, text(FINAL)] }]
  const raw = reply([...steps, ...failed, ...later])
  const saved = reply([run(0, steps), ...failed.map((call, at) => ({ ...call, raw_index: 4 + at })), run(6, later)])
  const closed = shown(render(raw))
  assert.match(closed[0], /· 7 steps$/)
  assert.deepEqual(closed.slice(1), Array(2).fill('Gmail: send message failed'), 'only the failed calls stay, each saying so')
  assert.deepEqual(shown(render(saved)), closed)
  const opened = shown(render(raw, { open: true }))
  assert.equal(opened.length, 4, `the work reads as one stretch (${opened})`)
  assert.deepEqual(shown(render(saved, { open: true })), opened)
})

test('a reply row keeps its places when its work folds: every part has the slot it had live', () => {
  // The chat saves a reader's place as child positions inside the row.
  const messages = [{ role: 'assistant', id: 'run', ts: 1000, run_ended_ts: 61000, blocks: [
    tool('t1', 'Bash', 'npm test'), text(PROGRESS_1), tool('t2', 'Bash', 'npm run lint'), text(FINAL),
  ] }]
  const parts = html => {
    const inside = html.replace(BODY, '').split('chat__markdown-copy-surface">')[1]
    return [...inside.matchAll(/<(\/?)(div|button|p|span|svg)\b[^>]*?(\/?)>/g)].reduce(({ depth, at, found }, [tag, close]) => {
      if (close) return { depth: depth - 1, at, found }
      if (depth === 0) {
        if (/data-markdown-block="3"/.test(tag)) found = at
        at += 1
      }
      return { depth: depth + 1, at, found }
    }, { depth: 0, at: 0, found: -1 }).found
  }
  const live = parts(render(messages, { isStreaming: true }))
  assert.ok(live > 0)
  assert.equal(parts(render(messages)), live)
})

test('a compaction its reply ended on draws no marker, even above the pause note', () => {
  const running = { type: 'context_compaction', status: 'running' }
  const pause = { type: 'error', message: 'Paused for a platform update.', pause: { kind: 'restart' } }
  const row = blocks => [{ role: 'assistant', id: 'run', ts: 1000, blocks }]
  for (const blocks of [[running], [running, pause]]) {
    assert.doesNotMatch(render(row(blocks)), /Context compacted/)
  }
  assert.doesNotMatch(render(row([running, pause]), { isStreaming: true }), /Context compacted/)
  assert.match(render(row([running]), { isStreaming: true }), /Compacting context/)
  assert.match(render(row([running, text(FINAL)]), { isStreaming: true }), /aria-label="Context compacted"/)
})

test('automatic compactions stay live, then fold around their step without counting as work', () => {
  const marker = compaction_id => ({ type: 'context_compaction', compaction_id })
  const messages = twoRows([marker('a'), tool('t5', 'Bash', 'npm run build'), marker('b'), text(FINAL)])
  const closed = render(messages)
  assert.match(closed, line(false, 'Worked for 2 min · 6 steps'))
  assert.doesNotMatch(closed, /Context compacted/)
  assert.ok(closed.includes(FINAL))
  for (const options of [{ isStreaming: true }, { open: true }]) {
    const html = render(messages, options)
    assert.equal(html.match(/aria-label="Context compacted"/g)?.length, 2)
    assert.match(html, /Context compacted.*npm run build.*Context compacted/s)
  }
  assert.equal(foldFinishedReply([{ message: { blocks: [marker('a'), text(FINAL)] } }]), null)
})
