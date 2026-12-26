/* Mounted markup contracts for quiet handoffs, source context and recovery. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement as h } from 'react'
import { renderToStaticMarkup as render } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
// mountedRender installs the fake window/document react-dom needs and must keep
// them; preserve its globals while adding the location the static renders read.
import { click, mount, unmountAll } from './mountedRender.js'
const previousWindow = globalThis.window
globalThis.window = { ...globalThis.window, location: { href: 'http://localhost/' } }
after(() => { globalThis.window = previousWindow })
afterEach(() => unmountAll())
const vite = await createSsrRenderServer()
after(() => vite.close())
const load = async path => (await vite.ssrLoadModule('/src/components/' + path + '.jsx')).default
const Marker = await load('Drawer/DrawerStatusMarker')
const Backlinks = await load('ChatView/DependencyBacklinks')
const Details = await load('ChatView/GoalPlanDetails')
const Recovery = await load('ChatView/ErrorCard')
const History = await load('ChatView/WaitHistoryCard')
const Question = await load('ChatView/QuestionCard')
const { DependencyRowTexts } = await vite.ssrLoadModule('/src/components/ChatView/DependencyFullText.jsx')
const apiClient = await vite.ssrLoadModule('/src/api/client.js')
const goal = { chat_id: 'dependent', title: 'Finish blocked update' }

test('hold has its own square shape and name without changing marker precedence', () => {
  const waiting = render(h(Marker, { waiting: true }))
  const hold = render(h(Marker, { onHold: true }))
  assert.match(hold, /drawer__hold-icon/)
  assert.match(hold, /aria-label="On hold — continue when ready"/)
  assert.notEqual(hold.match(/<svg.*<\/svg>/)?.[0], waiting.match(/<svg.*<\/svg>/)?.[0])
  assert.match(waiting, /Waiting to resume/)
  assert.match(render(h(Marker, { ownerRequired: true, streaming: true, waiting: true, onHold: true })), /drawer__owner-input-dot/)
  assert.match(render(h(Marker, { streaming: true, waiting: true, onHold: true })), /drawer__streaming-dot/)
  assert.match(render(h(Marker, { waiting: true, onHold: true })), /drawer__waiting-icon/)
  assert.match(render(h(Marker, { onHold: true, recovery: true, failed: true, attentionDot: true })), /drawer__hold-icon/)
  assert.match(render(h(Marker, { recovery: true, recoveryLabel: 'Manual recovery needed', failed: true })), /drawer__recovery-icon/ )
  const failed = render(h(Marker, { failed: true, attentionDot: true }))
  assert.match(failed, /drawer__failure-dot/)
  assert.match(failed, /aria-label="Latest run failed"/)
  assert.match(render(h(Marker, { attentionDot: true })), /drawer__attention-dot/)
})

test('single and multiple backlinks are quiet links, not requests or status announcements', () => {
  assert.equal(render(h(Backlinks, { chats: [] })), '')
  const single = render(h(Backlinks, { chats: [goal] }))
  assert.match(single, /Also needed by <a href="\/shell\/\?chat=dependent">Finish blocked update/)
  assert.doesNotMatch(single, /role="(?:alert|status)"|<button/)
  const many = render(h(Backlinks, { chats: [goal, { chat_id: 'b', title: 'Prepare launch' }] }))
  assert.match(many, /<details/)
  assert.match(many, /Also needed by 2 chats/)
  assert.match(many, /Prepare launch/)
  assert.match(render(h(Details, { neededBy: [goal] })), /Also needed by/)
  assert.match(render(h(Question, { chatId: 'source', questionId: 'choice', questions: [{ question: 'Which release?' }], neededBy: [goal] })), /<details class="qcard__related-work"><summary>Related work/)
})

test('full dependency condition precedes secondary source, with no invented checks', () => {
  const condition = 'Choose the exact release to install after preserving the local work and checking the host'
  const dependency = { id: 'd', target_kind: 'owner_card', condition, source_chat_id: 'source', source_question_id: 'choice', source_chat_title: 'Repair', automatic: true }
  const html = render(h(Details, { dependencies: [dependency] }))
  assert.ok(html.indexOf(condition) < html.indexOf('Open decision'))
  assert.match(html, /Continues automatically/)
  assert.doesNotMatch(html, /next check|deadline|Möbius checks|<input|when eligible|Source not progressing/)
  for (const blocker of ['goal_held', 'source_held', 'source_failed']) {
    const held = render(h(Details, { dependencies: [{ ...dependency, automatic: false, resume_blocker: blocker }] }))
    assert.doesNotMatch(held, /Continues automatically/)
  }
})

test('settlement code is calm recovery while unrelated resumable failures stay alerts', () => {
  const html = render(h(Recovery, { block: { code: 'goal_settlement_unfinished', message: 'old automatic settlement internals', resumable: true } }, h('button', {}, 'Resume')))
  assert.match(html, /chat__text--parked/)
  assert.match(html, /Work interrupted/)
  assert.match(html, /Your progress is saved. This Goal is unfinished. Resume to continue./)
  assert.match(html, />Resume<\/button>/)
  assert.doesNotMatch(html, /role="alert"|automatic settlement internals/)
  const failed = render(h(Recovery, { block: { code: 'execution_failed', message: 'Permission denied', resumable: true } }))
  assert.match(failed, /role="alert"/)
  assert.match(failed, /Permission denied/)
  assert.doesNotMatch(failed, /chat__text--parked/)
})

for (const [kind, label] of [['completed', 'Work completed'], ['released', 'Work handed back'], ['owner_deleted', 'The chat was deleted'], ['answered', 'Answered'], ['closed_without_reply', 'Closed without a reply'], ['superseded', 'Replaced'], ['cancelled', 'Stopped'], ['source_deleted', 'The chat was deleted']]) {
  test(`settled ${kind} retains clock, typed outcome and expandable full condition`, () => {
    const html = render(h(History, { summary: { id: 'd', target_kind: ['completed', 'released', 'owner_deleted'].includes(kind) ? 'claim_acquisition' : 'owner_card', condition: 'Host repair', disposition: 'delivered', result_disposition: 'delivered', source_chat_title: 'Repair', outcome: { kind } } }))
    assert.match(html, /chat__wait-history/)
    assert.match(html, /chat__lifecycle-icon/)
    assert.match(html, /<details/)
    assert.ok(html.includes(label))
    assert.doesNotMatch(html, /Checks finished|next check|deadline|Continues automatically|chat__lifecycle-outcome/)
  })
}


test('quiet decisions show the saved choice once, never an inferred approval', () => {
  const summary = { id: 'd', target_kind: 'owner_card', condition: 'Release choice',
    source_chat_id: 'repair', source_question_id: 'choice', source_chat_title: 'Repair',
    disposition: 'delivered', outcome: { kind: 'closed_without_reply', answers: { release: 'Not now' } } }
  const html = render(h(History, { summary }))
  // Strip attributes: accessible names legitimately include the condition too.
  const visible = html.replace(/<[^>]+>/g, '')
  assert.equal(visible.split('Release choice').length - 1, 1)
  assert.equal(visible.split('You chose Not now').length - 1, 1)
  assert.equal(visible.split('Open decision').length - 1, 1)
  assert.doesNotMatch(visible, /source|eligible|disposition|approved/i)
  assert.doesNotMatch(html, /chat__goal-plan|chat__goal-task-title/)
})

test('held and broken work use plain recovery copy without promising continuation', () => {
  const dependency = { id: 'd', condition: 'Repair host', source_chat_title: 'Repair', automatic: false }
  for (const blocker of ['source_held', 'source_failed', 'source_missing']) {
    const html = render(h(Details, { dependencies: [{ ...dependency, resume_blocker: blocker }] }))
    assert.match(html, /This work needs recovery in Repair/)
    assert.doesNotMatch(html, /Source|eligible|Continues automatically/)
  }
  assert.match(render(h(Details, { dependencies: [{ ...dependency, resume_blocker: 'goal_held' }] })), /Saved until you continue this Goal/)
  const shared = { ...dependency, resume_blocker: 'project_shared' }
  assert.match(render(h(Details, { dependencies: [shared] })), /The result is kept until the project is private and trusted again/)
  assert.match(render(h(Details, { dependencies: [{ ...shared, outcome: { kind: 'completed' } }] })), /Work completed · kept until the project/)
  for (const obsolete of ['source_deleted', 'source_goal_missing',
    'acquisition_changed', 'source_settled_without_outcome', 'owner_goal_not_open']) {
    const html = render(h(Details, { dependencies: [{ ...dependency, resume_blocker: obsolete }] }))
    assert.doesNotMatch(html, /This work needs recovery in Repair/)
  }
})


test('deleted chat receipt states its outcome once without an empty disclosure', () => {
  const html = render(h(History, { summary: { id: 'gone', target_kind: 'owner_card',
    condition: 'Release choice', source_deleted: true, source_chat_title: 'Deleted chat',
    outcome: { kind: 'source_deleted' }, disposition: 'delivered' } }))
  const visible = html.replace(/<[^>]+>/g, '')
  assert.equal(visible.split('The chat was deleted').length - 1, 1)
  assert.doesNotMatch(html, /<details|<a /)
})


test('only active owner details expose a quiet exact-edge stop control', () => {
  const dependency = { id: 'd', condition: 'Repair host', target_kind: 'claim_acquisition', source_chat_id: 'repair', source_chat_title: 'Repair' }
  const html = render(h(Details, { dependencies: [dependency], onStopFollowing: () => {} }))
  assert.match(html, /aria-label="Stop following: Repair host"/)
  assert.match(html, /chat__dependency-actions/)
  assert.doesNotMatch(render(h(Details, { dependencies: [dependency] })), /Stop following/)
  assert.doesNotMatch(render(h(Details, { dependencyHistory: [{ ...dependency, disposition: 'delivered' }], onStopFollowing: () => {} })), /Stop following/)
  const withdrawn = render(h(History, { summary: { ...dependency, disposition: 'withdrawn', outcome: { kind: 'answered', answers: { q: 'Not now' } } } }))
  assert.match(withdrawn, /You stopped following this/)
  assert.doesNotMatch(withdrawn, /You chose|Continues automatically/)
})


test('legacy work evidence is disclosed, never concatenated into the collapsed receipt', () => {
  const evidence = 'Commit deadbeef; isolated only, not live. '.repeat(80)
  const summary = { id: 'work', target_kind: 'claim_acquisition', condition: 'Technical condition',
    source_chat_title: 'Repair', source_chat_id: 'source', outcome: { kind: 'completed', outcome: evidence } }
  const html = render(h(History, { summary }))
  const collapsed = html.match(/<summary[^>]*>(.*?)<\/summary>/s)[1]
  assert.match(collapsed, /Work completed/)
  assert.match(collapsed, /Work this Goal was waiting for/)
  assert.match(collapsed, /From Repair/)
  assert.doesNotMatch(collapsed, /deadbeef|Technical condition|installed|live/)
  assert.ok(html.indexOf(evidence) > html.indexOf('</summary>'))
  assert.match(html, /Technical handoff|not completion of the whole Goal/)
  assert.match(html, /Open chat · Repair/)
  assert.doesNotMatch(html, /<details[^>]* open/)
})

test('authored work reports show purpose, result and next step without inventing installation state', () => {
  for (const report of [
    { purpose: 'Make saves reliable', result: 'Verified in isolation; not live.', next_step: 'Review before activation.' },
    { purpose: 'Compare travel options', result: 'Three routes compared.' },
  ]) {
    const html = render(h(History, { summary: { target_kind: 'claim_acquisition', condition: 'Exact action',
      source_chat_title: 'Research', outcome: { kind: 'completed', work_report: report, outcome: 'Full evidence' } } }))
    const collapsed = html.match(/<summary[^>]*>(.*?)<\/summary>/s)[1]
    assert.ok(collapsed.includes(report.purpose))
    assert.ok(collapsed.includes(report.result))
    if (report.next_step) assert.ok(collapsed.includes(`Next: ${report.next_step}`))
    else assert.doesNotMatch(collapsed, /Next:|installed|activation|live/)
    assert.doesNotMatch(collapsed, /Full evidence/)
  }
})

test('Goal plan uses a settled report as the row title and keeps exact claim texts in valid flow content', () => {
  const dependency = { id: 'reported', target_kind: 'claim_acquisition', disposition: 'delivered',
    condition: 'Exact technical condition', truncated: true,
    outcome: { kind: 'completed', outcome: 'Exact technical outcome', work_report: {
      purpose: 'Make saved work reliable', result: 'Verified in isolation.', next_step: 'Review before activation.',
    } } }
  const html = render(h(Details, { dependencyHistory: [dependency] }))
  const row = html.match(/<div class="chat__goal-task-copy">(.*?)<\/div>/s)?.[1]
  assert.ok(row)
  assert.match(row, /<span class="chat__goal-task-title">Make saved work reliable<\/span>/)
  assert.match(row, /Verified in isolation\. Next: Review before activation\./)
  assert.match(row, /<details class="chat__goal-task-meta"><summary>Technical handoff<\/summary>/)
  assert.ok(row.indexOf('Exact technical condition') > row.indexOf('<summary>Technical handoff</summary>'))
  assert.ok(row.indexOf('Exact technical outcome') > row.indexOf('<summary>Technical handoff</summary>'))
  assert.match(row, /Show full text/)
  assert.doesNotMatch(row, /<span[^>]*>[^<]*<details/)

  const legacy = render(h(Details, { dependencyHistory: [{ ...dependency,
    outcome: { kind: 'completed', outcome: 'Legacy exact outcome' },
  }] }))
  assert.match(legacy, /<span class="chat__goal-task-title">Exact technical condition<\/span>/)
  assert.match(legacy, /Legacy exact outcome/)
  assert.match(legacy, /Show full text/)
  const active = render(h(Details, { dependencies: [{ ...dependency, disposition: null }] }))
  assert.match(active, /<span class="chat__goal-task-title">Exact technical condition<\/span>/)
  assert.doesNotMatch(active, /Make saved work reliable|Verified in isolation/)
})

test('released failed stopped and withdrawn shared work never say completed', () => {
  for (const kind of ['released', 'failed', 'stopped', 'cancelled', 'owner_not_progressing']) {
    const html = render(h(History, { summary: { target_kind: 'claim_acquisition', condition: 'Shared action',
      outcome: { kind, outcome: 'Evidence' } } }))
    assert.doesNotMatch(html, /Work completed/)
    assert.match(html, /Technical handoff/)
  }
  const html = render(h(History, { summary: { target_kind: 'claim_acquisition', disposition: 'withdrawn',
    outcome: { kind: 'completed', outcome: 'Source completed after withdrawal' } } }))
  assert.match(html, /You stopped following this/)
  assert.doesNotMatch(html, /Work completed/)
})

// Driving the real click (not a static render) is the only way to see that
// "Show full text" reveals the exact texts it loads instead of hiding them in
// a collapsed disclosure. Only the text reader's HTTP boundary is stubbed.
const showFullButton = container => container.querySelectorAll('button').find(node => /Show full text/.test(node.textContent))

test('Show full text opens the Technical handoff so the exact texts it loads are revealed, not hidden in a closed disclosure', async () => {
  const fullCondition = 'Exact technical condition kept whole for the reader'
  const fullOutcome = 'Exact technical outcome kept whole for the reader'
  const dependency = {
    id: 'reported', target_kind: 'claim_acquisition', disposition: 'delivered', truncated: true,
    condition: 'Exact technical cond…',
    outcome: {
      kind: 'completed', outcome: 'Exact technical out…',
      work_report: { purpose: 'Make saved work reliable', result: 'Verified in isolation.', next_step: 'Review before activation.' },
    },
  }
  const originalReader = apiClient.api.chatWaits.dependencyText
  apiClient.api.chatWaits.dependencyText = async () => ({ ok: true, json: async () => ({ condition: fullCondition, outcome: fullOutcome }) })
  try {
    const view = mount(h(DependencyRowTexts, { dependency }))
    const collapsed = view.container.querySelector('details')
    assert.ok(collapsed, 'the Technical handoff disclosure is present')
    assert.equal(collapsed.hasAttribute('open'), false, 'the handoff starts collapsed')
    const button = showFullButton(view.container)
    assert.ok(button, '"Show full text" is offered while the text is truncated')

    click(button)
    await act(async () => {})

    const revealed = view.container.querySelector('details')
    assert.equal(revealed.hasAttribute('open'), true, 'the handoff opens so the revealed text is actually shown')
    assert.match(revealed.textContent, new RegExp(fullCondition), 'the exact condition is now disclosed')
    assert.match(revealed.textContent, new RegExp(fullOutcome), 'the exact outcome is now disclosed')
    assert.equal(showFullButton(view.container), undefined, 'the action is gone once the full text is shown')
  } finally {
    apiClient.api.chatWaits.dependencyText = originalReader
  }
})
