import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement as h } from 'react'
import { renderToStaticMarkup as render } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { goalContinuationHandoff } from '../chatHandoffPresentation.js'
import { renderWithModels } from './modelRegistryRender.js'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: WaitingCard } = await vite.ssrLoadModule('/src/components/ChatView/WaitingCard.jsx')
const { default: ProgressRail } = await vite.ssrLoadModule('/src/components/ChatView/ProgressRail.jsx')
const { default: GoalHistoryCard } = await vite.ssrLoadModule('/src/components/ChatView/GoalHistoryCard.jsx')
const { WaitCard } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
const goal = { id: 'goal-a', revision: 4, objective: 'Verify release', status: 'paused', resumable: true, pause_reason: 'deferred', hold_reason: 'Paid verification was deferred.', handoff: { kind: 'none' } }

test('a held Goal uses the existing expandable panel with one continuation action', () => {
  const handoff = goalContinuationHandoff(goal)
  const html = render(h(ProgressRail, { items: [{ key: 'goal', label: 'Goal · On hold · 1/2',
    expandable: true, details: h('p', null, handoff.description), actionLabel: handoff.actionLabel,
  }], onActionItem: () => {} }))
  assert.match(html, /chat__progress-rail/)
  assert.match(html, /Goal · On hold/)
  assert.match(html, /Continue this work/)
  assert.match(html, /aria-expanded="false"/)
  assert.doesNotMatch(html, /chevron/)
  assert.doesNotMatch(html, /chat__handoff|role="alert"/)
  assert.equal(goalContinuationHandoff({ ...goal, resumable: false }), null)
})

test('rows that wait for the owner are marked, so a pane that is not selected keeps them bright', async () => {
  const goalStep = { key: 'goal', label: 'Goal · 1/2', expandable: true }
  assert.doesNotMatch(render(h(ProgressRail, { items: [goalStep] })), /data-needs-owner/)
  assert.match(render(h(ProgressRail, { items: [{ ...goalStep, actionLabel: 'View question' }], onActionItem: () => {} })), /data-needs-owner/)

  const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
  const timers = [1, 2, 3, 4].map(i => ({ id: `t${i}`, kind: 'timer', description: `Deployment ${i}` }))
  const held = { id: 'held', kind: 'timer', description: 'Release', delivery_pending: true, resume_blocker: 'owner_input' }
  assert.doesNotMatch(render(h(WaitingChip, { waits: timers })), /data-needs-owner/)
  assert.match(render(h(WaitingChip, { waits: [held] })), /data-needs-owner[^>]*>[\s\S]*Needs you · /)
  assert.match(render(h(WaitingChip, { waits: [...timers, held] })), /chat__handoff-summary" data-needs-owner[^>]*>[\s\S]*1 needs you/)
})

test('details explain action scope without changing the action', () => {
  const html = render(h(WaitingCard, { ariaLabel: 'Waiting details', expanded: true,
    rows: [{ label: 'Scope', value: 'Continuing does not approve a declined action.' }],
    action: { label: 'Continue this work', onClick: () => {} },
  }))
  assert.match(html, /aria-expanded="true"/)
  assert.match(html, /Continuing does not approve/)
  assert.match(html, /Continue this work/)
})

test('Goal panel preserves disabled actions and shows exact continuation failures', () => {
  const item = { key: 'goal', label: 'Goal · On hold', expandable: true,
    actionLabel: 'Continue this work', actionDisabled: true, actionError: 'This Goal changed.' }
  const html = render(h(ProgressRail, { items: [item], onActionItem: () => {} }))
  assert.match(html, /disabled=""/)
  assert.match(html, /role="alert"/)
  assert.match(html, /This Goal changed/)
})

test('completed outcome remains a transcript receipt after leaving the current progress rail', () => {
  const html = render(h(GoalHistoryCard, { summary: { id: 'goal-a', objective: 'Verify release', status: 'completed', task_totals: { completed: 3 }, result: { summary: 'Verified in staging.' } } }))
  assert.match(html, /Verify release/)
  assert.match(html, /Completed/)
  assert.doesNotMatch(html, /Continue this work/)
})


test('all finished Goals are read-only records with an expandable plan', () => {
  for (const status of ['completed', 'cannot_complete', 'cancelled']) {
    const summary = { id: 'goal-a', objective: 'Verify release', status,
      plan: { tasks: [{ id: 'check', title: 'Check release', status: 'completed' }] } }
    const html = render(h(GoalHistoryCard, { summary }))
    assert.match(html, /Verify release/)
    assert.match(html, /chat__goal-history-summary/)
    assert.match(html, /chat__panel-chevron/)
    assert.doesNotMatch(html, /View details/)
    assert.match(html, /Check release/)
    assert.doesNotMatch(html, /<button|Clear|Abandon|Continue this work/)
  }
})

test('completed Goals show the checklist without repeating the final reply', () => {
  for (const result of ['The release is ready.', { summary: 'The release is ready.' }]) {
    const summary = {
      objective: 'Prepare the release', status: 'completed', result,
      plan: { tasks: [{ id: 'prepare', title: 'Check the release', status: 'completed' }] },
    }
    const original = structuredClone(summary)
    const html = render(h(GoalHistoryCard, { summary }))
    assert.match(html, /Prepare the release/)
    assert.match(html, /<summary class="chat__goal-history-summary"/)
    assert.doesNotMatch(html, /View details/)
    assert.match(html, /Check the release/)
    assert.doesNotMatch(html, /The release is ready|chat__goal-result|<button/)
    assert.deepEqual(summary, original)
  }
})

test('a completed Goal with only a result has no empty disclosure or clipped objective', () => {
  const html = render(h(GoalHistoryCard, { summary: {
    objective: 'Prepare the release', status: 'completed', result: 'The release is ready.',
  } }))
  assert.match(html, /Prepare the release/)
  assert.match(html, /Completed/)
  assert.doesNotMatch(html, /The release is ready|<details|objective--preview/)
})

test('cancellation and unsuccessful Goal reasons remain visible without opening details', () => {
  for (const status of ['cannot_complete', 'cancelled', 'failed']) {
    const html = render(h(GoalHistoryCard, { summary: {
      objective: 'Prepare the release', status, result: { reason: 'The required account is unavailable.' },
      plan: { tasks: [{ id: 'prepare', title: 'Prepare', status: 'cancelled' }] },
    } }))
    const [visible, details] = html.split('</summary>')
    assert.match(visible, /The required account is unavailable\./)
    assert.doesNotMatch(details, /The required account is unavailable\./)
  }
})

test('legacy receipt without a result or plan keeps the complete objective accessible', () => {
  const html = render(h(GoalHistoryCard, { summary: { objective: 'Prepare the release', status: 'completed' } }))
  assert.match(html, /Prepare the release/)
  assert.doesNotMatch(html, /objective--preview|<details/)
})

test('an expanded command Wait offers its exact command behind a collapsed Command row', () => {
  const command = "curl -fsS https://preview.test/healthz | grep -q ok"
  const wait = { id: 'wait-c', kind: 'command', description: 'Preview responds', command, interval_secs: 300 }
  const props = { onToggle: () => {}, onCancel: () => {} }
  const collapsed = render(h(WaitCard, { ...props, expanded: false, wait }))
  assert.doesNotMatch(collapsed, /Command|chat__wait-command/)
  const expanded = render(h(WaitCard, { ...props, expanded: true, wait }))
  assert.match(expanded, /<dt>Command<\/dt><dd><div class="chat__wait-command"><button type="button" class="chat__wait-command-toggle" aria-expanded="false">Show<\/button><\/div><\/dd>/)
  // Hidden until asked for: the command text is not in the page yet.
  assert.doesNotMatch(expanded, /preview\.test|<pre/)
  for (const empty of [{ kind: 'timer' }, { kind: 'command', command: '   ' }]) {
    const html = render(h(WaitCard, { ...props, expanded: true, wait: { ...wait, ...empty, command: empty.command ?? null } }))
    assert.doesNotMatch(html, /<dt>Command/)
  }
})

test('a Wait row is one line that stops from its own two-tap ×, while blocked delivery keeps recovery visible', () => {
  const wait = { id: 'wait-a', kind: 'timer', description: 'Deployment ready' }
  const props = { expanded: false, onToggle: () => {}, onCancel: () => {}, onRevealRecovery: () => {} }
  const html = render(h(WaitCard, { ...props, wait }))
  // Beside the composer a wait stays one line: the summary, then a compact ×
  // like the Goal's that acts only on a second tap. No labelled Stop button.
  assert.match(html, /<div class="chat__wait-line"><button[^>]+chat__wait-summary[\s\S]*?<\/button><button type="button" class="chat__row-dismiss" aria-label="Stop waiting: Deployment ready"/)
  assert.doesNotMatch(html, /chat__wait-action|chat__wait-cancel|<dl|chevron/)
  const expanded = render(h(WaitCard, { ...props, expanded: true, wait }))
  assert.equal((expanded.match(/Stop waiting/g) || []).length, 2, 'the × label and its title, no second Stop in the details')
  assert.doesNotMatch(expanded, /chat__wait-cancel/)
  for (const resume_blocker of ['manual_resume', 'resume_failed', 'restart']) {
    const blocked = render(h(WaitCard, { ...props, wait: { ...wait, delivery_pending: true, resume_blocker } }))
    assert.match(blocked, /View recovery/)
    assert.match(blocked, /aria-label="Stop follow-up: /)
    assert.doesNotMatch(blocked, /Stop waiting/)
  }
  const activation = render(h(WaitCard, { ...props, expanded: true, wait: { ...wait, kind: 'platform_activation' } }))
  assert.doesNotMatch(activation, /chat__row-dismiss|Stop waiting/)
  // A Stop in flight and a refused Stop both stay visible on the row.
  const pending = render(h(WaitCard, { ...props, wait, stop: { pending: true, error: null } }))
  assert.match(pending, /class="chat__row-dismiss"[^>]*disabled=""[^>]*aria-busy="true"[^>]*aria-label="Stopping…"/)
  const refused = render(h(WaitCard, { ...props, wait: { ...wait, can_withdraw: false }, stop: { pending: false, error: 'Already delivered.' } }))
  assert.match(refused, /class="chat__row-dismiss"[^>]*disabled=""/)
  assert.match(refused, /role="alert">Already delivered\.<\/p>/)
})

test('helper, condition and resource handoffs all use the established bordered Waiting card', async () => {
  const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
  for (const props of [
    { waits: [{ id: 'timer', kind: 'timer', description: 'Deployment ready' }] },
    { resourcePause: { pause: { kind: 'memory' } }, handoff: { kind: 'automatic', reason: 'memory' } },
    { resourcePause: { pause: { kind: 'model_capacity' } }, handoff: { kind: 'recovery' }, onRevealRecovery: () => {} },
  ]) {
    const html = render(h(WaitingChip, props))
    assert.match(html, /class="chat__wait-card"/)
    assert.equal(html.includes('data-needs-owner'), html.includes('Needs you'))
    assert.match(html, /class="chat__wait-summary"/)
    assert.match(html, /aria-expanded="false"/)
    assert.doesNotMatch(html, /class="chat__handoff|Next move and details/)
  }
})

test('one or many helpers start folded and reveal individually openable conversations', async () => {
  const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
  const { HelperPanelContext } = await vite.ssrLoadModule('/src/components/ChatView/helperPanelContext.js')
  // Rows open only under a chat's preview owner (HelperPanelHost).
  const row = helper => renderWithModels(h(HelperPanelContext.Provider, { value: { open() {}, isOpen: () => false } }, h(WaitingChip, {
    chatId: 'parent-chat', helpers: [helper], handoff: { kind: 'automatic', reason: 'helpers' },
  })))
  const running = { delegation_id: 'del-a', task_key: 'review-copy', provider: 'claude', status: 'running' }
  const closed = row(running)
  assert.match(closed, /1 helper working/)
  assert.doesNotMatch(closed, /chat__helper-row/)
  const { persistDisclosureOpen } = await vite.ssrLoadModule('/src/components/ChatView/disclosureState.js')
  persistDisclosureOpen('parent-chat', 'foot-handoffs', true)
  const html = row(running)
  const asking = row({ delegation_id: 'del-b', task_key: 'verify-build', provider: 'codex', status: 'needs_input' })
  persistDisclosureOpen('parent-chat', 'foot-handoffs', false)
  assert.match(html, /class="chat__wait-card chat__helper-list"/)
  assert.doesNotMatch(html, /chevron|chat__subagent-open"/, 'neither the summary nor a helper row carries an arrow')
  assert.equal((html.match(/chat__helper-row/g) || []).length, 1)
  // Status only: the projection has no live step or start time to tick from.
  assert.match(html, /aria-label="review-copy: Claude · Working\. Open its conversation"/)
  assert.match(asking, /aria-label="verify-build: Codex · Waiting for coordinating agent\. Open its conversation"/)
  assert.doesNotMatch(html + asking, /chat__subagent-elapsed|Waiting on \d helper|Usage unknown/)
  const two = renderWithModels(h(WaitingChip, {
    chatId: 'parent-chat',
    helpers: [
      { delegation_id: 'del-a', task_key: 'review-copy', provider: 'claude', status: 'running' },
      { delegation_id: 'del-b', task_key: 'verify-build', provider: 'codex', status: 'needs_input' },
    ],
  }))
  // Two helpers already read as a crowd: one summary line, collapsed.
  assert.match(two, /1 helper working · 1 waiting on coordinator/)
  assert.match(two, /aria-expanded="false"/)
  assert.doesNotMatch(two, /chat__helper-row/)
  const capped = renderWithModels(h(WaitingChip, {
    chatId: 'parent-chat',
    helpers: [{ delegation_id: 'del-a', task_key: 'review-copy', provider: 'claude', status: 'running' }],
    unlistedHelpers: 3,
  }))
  // A server-capped list is already more than a few rows: it folds into the summary.
  assert.match(capped, /1 helper working · 3 more helpers/)
  // Only a server-owned automatic handoff may promise the chat resumes.
  assert.match(html, /This chat resumes when they finish/)
  assert.doesNotMatch(capped, /resumes/)
})

test('dozens of helpers fold into one summary line that opens into groups', async () => {
  const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
  const helpers = Array.from({ length: 12 }, (_, i) => ({ delegation_id: `del-${i}`, task_key: `helper-${i}`, provider: 'claude', status: 'running' }))
  helpers.push({ delegation_id: 'ask', task_key: 'asks-parent', provider: 'codex', status: 'needs_input' })
  const waits = [1, 2, 3].map(i => ({ id: `w${i}`, kind: 'timer', description: `Deployment ${i}` }))
  const props = { chatId: 'summary-chat', helpers, waits, onCancel: () => {} }
  const collapsed = renderWithModels(h(WaitingChip, props))
  assert.match(collapsed, /class="chat__wait-card chat__handoff-summary"/)
  assert.match(collapsed, /aria-expanded="false"/)
  assert.match(collapsed, /12 helpers working · 1 waiting on coordinator · 3 waits/)
  // Collapsed means one line: no rows, no wait cards, no countdown clocks.
  assert.doesNotMatch(collapsed, /chat__helper-row|Deployment 1|chat__handoff-group/)

  const { persistDisclosureOpen } = await vite.ssrLoadModule('/src/components/ChatView/disclosureState.js')
  persistDisclosureOpen('summary-chat', 'foot-handoffs', true)
  const open = renderWithModels(h(WaitingChip, props))
  assert.match(open, /chat__handoff-list[\s\S]*chat__handoff-summary/, 'the list opens above its line')
  assert.match(open, /aria-expanded="true"/)
  assert.equal((open.match(/chat__helper-row/g) || []).length, 13)
  const order = ['>Working</p>', '>Waiting</p>'].map(label => open.indexOf(label))
  assert.ok(order.every(index => index > 0) && order[0] < order[1], 'working is listed before waiting')
  assert.ok(open.indexOf('asks-parent') > open.indexOf('>Waiting</p>'), 'a helper asking its coordinator waits with the waits')
  // The choice belongs to that chat only.
  assert.doesNotMatch(renderWithModels(h(WaitingChip, { ...props, chatId: 'other-chat' })), /chat__helper-row/)
})

test('Waiting panel preserves expanded evidence, action and Stop errors and disabled state', () => {
  const html = render(h(WaitingCard, { expanded: true, text: 'Deployment ready', meta: 'checks every minute',
    ariaLabel: 'handoff details', onToggle: () => {}, rows: [{ label: 'Handled by', value: 'Deployment service' }],
    action: { label: 'View recovery', onClick: () => {}, disabled: true, error: 'Please try again.' },
  }))
  assert.match(html, /chat__wait-details/)
  assert.match(html, /aria-expanded="true"/)
  assert.match(html, /Deployment service/)
  assert.match(html, /class="chat__wait-cancel" disabled=""/)
  assert.match(html, /role="alert"/)
  assert.match(html, /Please try again/)
  assert.match(html, /<\/button>[\s\S]*<button[^>]+class="chat__wait-cancel"/)
  const stop = render(h(WaitingCard, { expanded: true, text: 'Follow-up pending', ariaLabel: 'handoff details',
    onToggle: () => {}, rows: [], action: { label: 'View recovery', onClick: () => {} },
    dismiss: { label: 'Stop follow-up', confirmLabel: 'Confirm stop follow-up', onConfirm: () => {}, disabled: true, error: 'Could not stop this follow-up.' },
  }))
  assert.match(stop, /class="chat__row-dismiss"[^>]*disabled=""/)
  assert.match(stop, /role="alert">Could not stop this follow-up\.[\s\S]*aria-label="Stop follow-up"/)
})

test('settled waits remain read-only transcript records after the active Waiting block is gone', async () => {
  const { default: WaitHistoryCard } = await vite.ssrLoadModule('/src/components/ChatView/WaitHistoryCard.jsx')
  for (const [status, label] of [['met', 'Wait completed'], ['expired', 'Wait reached its deadline'], ['failed', 'Wait check failed'], ['cancelled', 'Wait stopped']]) {
    const html = render(h(WaitHistoryCard, { summary: { id: 'wait-a', description: 'Release checks finish', status, duration_seconds: 125, checks_count: 3 } }))
    assert.match(html, /chat__wait-history/)
    assert.ok(html.includes(label))
    assert.match(html, /Release checks finish/)
    assert.match(html, /3 checks · 2m 5s/)
    assert.doesNotMatch(html, /<button|Stop waiting|View recovery/)
  }
})


test('a single helper group does not repeat the summary heading or count', async () => {
  const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
  const { persistDisclosureOpen } = await vite.ssrLoadModule('/src/components/ChatView/disclosureState.js')
  persistDisclosureOpen('single-helper-group', 'foot-handoffs', true)
  const helpers = Array.from({ length: 4 }, (_, i) => ({ delegation_id: `solo-${i}`, task_key: `helper-${i}`, provider: 'claude', status: 'running' }))
  const html = renderWithModels(h(WaitingChip, { chatId: 'single-helper-group', helpers }))
  assert.match(html, /4 helpers working/)
  assert.equal((html.match(/chat__helper-row/g) || []).length, 4)
  assert.doesNotMatch(html, /chat__handoff-group-label|Working · 4/)
  assert.match(html, /aria-label="Working: 4"/)
})
