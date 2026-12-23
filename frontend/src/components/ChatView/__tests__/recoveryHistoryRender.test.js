/* The combined recovery notice, rendered through the saved-answer renderer from
   the same projection the peer timeline applies. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { click, h, mount, unmountAll } from './mountedRender.js'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { TEST_MODEL_REGISTRY } from './modelRegistryRender.js'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: Message } = await vite.ssrLoadModule('/src/components/ChatView/MsgContent.jsx')
const { combineRecoveryHistory, supersedeResumedPauseBlocks } = await vite.ssrLoadModule('/src/components/ChatView/chatRuntimeState.js')
const { HelperPanelContext } = await vite.ssrLoadModule('/src/components/ChatView/helperPanelContext.js')
const client = new QueryClient()
client.setQueryData(['models', 'registry'], TEST_MODEL_REGISTRY)
after(() => client.clear())
afterEach(unmountAll)

const paused = {
  id: 'paused', role: 'assistant', ts: Date.UTC(2026, 0, 1, 9), restart_paused_ts: Date.UTC(2026, 0, 1, 10),
  blocks: [
    { type: 'text', content: 'Progress saved.' },
    { type: 'error', resumable: true, pause: { kind: 'restart' } },
  ],
}
const resumed = {
  id: 'resumed', role: 'assistant', continuation_reason: 'manual', ts: Date.UTC(2026, 0, 1, 11),
  blocks: [{ type: 'text', content: 'Continuing.' }],
}
const { projectChatActivity } = await vite.ssrLoadModule('/src/components/ChatView/chatActivity.js')
const { foldPeerActivity } = await vite.ssrLoadModule('/src/components/ChatView/peerTimeline.js')
// The same grouping PeerTimeline applies around ordinary activity folding.
const projectTimeline = (rows, events = []) => {
  const settled = supersedeResumedPauseBlocks(rows)
  return combineRecoveryHistory({ ...projectChatActivity(settled, events, 'chat'), messages: settled },
    projected => foldPeerActivity(projected.messages, projected, 'chat'))
}
const project = (rows, events) => projectTimeline(rows, events).messages
const show = (msg, panel = null) => mount(h(Message, { msg, chatId: 'chat', messageKey: msg.id }), {
  wrap: node => h(QueryClientProvider, { client }, h(HelperPanelContext.Provider, { value: panel }, node)),
})
const text = view => view.container.textContent

test('the pause moves into the resume notice, whose history opens with both times', () => {
  const [pauseRow, resumeRow] = project([paused, resumed])
  const before = show(pauseRow)
  assert.match(text(before), /Progress saved\./)
  assert.doesNotMatch(text(before), /Paused for a platform update/, 'the cause is not drawn twice')

  const after = show(resumeRow)
  assert.match(text(after), /Paused for a platform update/)
  assert.ok(text(after).indexOf('Paused for a platform update') < text(after).indexOf('Continuing.'),
    'the cause leads the resumed answer')
  const toggle = after.container.querySelector('button')
  assert.equal(toggle.getAttribute('aria-expanded'), 'false')
  click(toggle)
  const times = after.container.querySelector('.chat__recovery-events').querySelectorAll('time')
    .map(node => node.getAttribute('dateTime') ?? node.getAttribute('datetime'))
  assert.deepEqual(times, [new Date(paused.restart_paused_ts).toISOString(), new Date(resumed.ts).toISOString()])
})

test('the automatic restart card keeps the interrupted review clickable in its details', () => {
  const helper = {
    id: 'helper:review', type: 'helper_result', title: 'Review changes',
    delegation_id: 'review', child_chat_id: 'helper-chat', provider: 'claude', model: 'test',
    status: 'interrupted', duration_ms: 60_000,
    created_at: '2026-01-01T09:00:00Z', started_at: '2026-01-01T09:59:30Z',
    restart_interrupted_at: '2026-01-01T10:00:30Z',
    display_position: { assistant_message_id: 'paused', block_index: 1 },
  }
  const [pauseRow, resumeRow] = project([paused, { ...resumed, continuation_reason: 'restart' }], [helper])
  assert.doesNotMatch(text(show(pauseRow)), /Paused for|Review changes/)
  const opened = []
  const view = show(resumeRow, { open: target => opened.push(target) })
  assert.match(text(view), /Resumed automatically/)
  assert.match(text(view), /1 helper interrupted/)
  assert.doesNotMatch(text(view), /Review changes/)
  click(view.container.querySelector('.chat__marker-header'))
  const helperButton = view.container.querySelector('.chat__marker-body').querySelector('[aria-haspopup="dialog"]')
  assert.match(helperButton.textContent, /Review changes.*Interrupted/)
  click(helperButton)
  assert.equal(opened[0].chatId, 'helper-chat')
  assert.equal(opened[0].parentChatId, 'chat')
})

test('a helper result that arrived during the pause keeps the pause card above it', () => {
  const result = { id: 'helper:1', type: 'helper_result', created_at: new Date(Date.UTC(2026, 0, 1, 10, 30)).toISOString() }
  const [pauseRow, resumeRow] = project([paused, resumed], [result])
  assert.match(text(show(pauseRow)), /Paused for a platform update/)
  const after = text(show(resumeRow))
  assert.match(after, /Resumed manually/)
  assert.doesNotMatch(after, /Paused for a platform update/)
})

test('a helper that finished before a folded restart pause stays above the resumed reply', () => {
  const earlier = {
    id: 'earlier', role: 'assistant', ts: Date.UTC(2026, 0, 1, 9),
    blocks: [{ type: 'text', content: 'Started the work.' }],
  }
  const pauseOnly = {
    id: 'pause-only', role: 'assistant', ts: Date.UTC(2026, 0, 1, 10), restart_paused_ts: Date.UTC(2026, 0, 1, 10),
    blocks: [{ type: 'error', resumable: true, pause: { kind: 'restart' } }],
  }
  const resumedWithTool = {
    id: 'resumed-tool', role: 'assistant', continuation_reason: 'restart', ts: Date.UTC(2026, 0, 1, 11),
    blocks: [{ type: 'tool', tool: 'Bash', tool_use_id: 'tool-1', status: 'done' }],
  }
  const helper = {
    id: 'helper:done', type: 'helper_result', title: 'Finished check',
    delegation_id: 'done', child_chat_id: 'helper-chat', provider: 'claude', model: 'test',
    status: 'completed', duration_ms: 1_000,
    created_at: '2026-01-01T09:30:00Z', started_at: '2026-01-01T09:29:00Z',
  }
  const timeline = projectTimeline([earlier, pauseOnly, resumedWithTool], [helper])
  const [, pauseRow, resumeRow] = timeline.messages
  assert.equal(pauseRow.hidden, true, 'the pause-only row folds into the resume notice')
  assert.ok(resumeRow.recovery_events?.length, 'the resumed reply carries the recovery notice')
  assert.ok(!resumeRow.blocks.some(block => block.type === 'helper_result'),
    'the earlier helper is not drawn below the resumed card')
  const slotted = [...timeline.slots.entries()].find(([, notes]) => notes.some(note => note.id === helper.id))
  assert.ok(slotted && slotted[0] <= 1, 'the helper keeps its place before the pause')
})

// Ordinary activity keeps the placement it had before restart grouping existed.
const pauseOnlyRow = {
  id: 'pause-only', role: 'assistant', ts: Date.UTC(2026, 0, 1, 10), restart_paused_ts: Date.UTC(2026, 0, 1, 10),
  blocks: [{ type: 'error', resumable: true, pause: { kind: 'restart' } }],
}
const resumedToolRow = {
  id: 'resumed-tool', role: 'assistant', continuation_reason: 'restart', ts: Date.UTC(2026, 0, 1, 11),
  blocks: [{ type: 'tool', tool: 'Bash', tool_use_id: 'tool-1', status: 'done' }],
}
const peerNote = created_at => ({
  id: 'peer:note', type: 'peer_message', sender_chat_id: 'other', sender_name: 'Review agent',
  body: 'Unrelated finding', created_at,
})

test('a peer note just before a resumed tool stretch joins that answer and the pause still joins its header', () => {
  const note = peerNote('2026-01-01T10:30:00Z')
  const timeline = projectTimeline([pauseOnlyRow, resumedToolRow], [note])
  const [pauseRow, resumeRow] = timeline.messages
  assert.equal(pauseRow.hidden, true, 'the pause joins the resume header as it did before grouping')
  assert.deepEqual(resumeRow.recovery_events?.map(event => event.type), ['pause', 'resume'])
  assert.equal(resumeRow.blocks[0].tool, 'PeerMessage', 'the note leads the resumed tool stretch')
  assert.equal(timeline.slots.size, 0)
  const view = text(show(resumeRow))
  assert.ok(view.indexOf('Resumed automatically') > -1 && view.indexOf('Resumed automatically') < view.indexOf('Exchanged messages'),
    'the note is drawn inside the answer, below its resume header')
})

test('a peer note just before a pause-only row stays before the recovery notice', () => {
  const earlier = {
    id: 'earlier', role: 'assistant', ts: Date.UTC(2026, 0, 1, 9),
    blocks: [{ type: 'text', content: 'Started the work.' }],
  }
  const note = peerNote('2026-01-01T09:30:00Z')
  const timeline = projectTimeline([earlier, pauseOnlyRow, resumedToolRow], [note])
  const [, pauseRow, resumeRow] = timeline.messages
  assert.equal(pauseRow.hidden, true)
  assert.deepEqual(resumeRow.recovery_events?.map(event => event.type), ['pause', 'resume'])
  assert.ok(!resumeRow.blocks.some(block => block.tool === 'PeerMessage'),
    'the note is not pulled into the resumed tool stretch')
  assert.deepEqual([...timeline.slots].map(([index, notes]) => [index, notes.map(n => n.body)]), [[1, [note.body]]])
})
