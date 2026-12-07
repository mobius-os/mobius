import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  chatCacheEntryState,
  chatDetailCacheValue,
  acceptReturnToLatestDetail,
  hasUnloadedNewerMessages,
  chatSnapshotMatchesRuntime,
  shouldRefetchTranscriptForRuntime,
  mergeRecentMessagesIntoLoadedWindow,
  messageKey,
  messageMatchesKey,
  optimisticHandoffWindow,
  hasPendingQuestionMessage,
} from '../../../lib/chatDetailCache.js'
import { ownerEnvelope } from '../../../lib/ownerProjectionEnvelope.js'

test('return-to-latest accepts transcript pages without regressing the remount owner block', async () => {
  const key = ['chat', 'asks']
  let cached = chatDetailCacheValue({ messages: [{ id: 'old' }], offset: 0, total: 2,
    owner_requests: [{ id: 'r', prompt: 'Current?' }], owner_block_run_id: 'current-anchor',
    owner_requests_version: 9, pending_question_id: null })
  const queryClient = {
    setQueryData(_key, update) { cached = update(cached); return cached },
    getQueryData() { return cached },
  }
  const remount = () => ownerEnvelope(chatDetailCacheValue(queryClient.getQueryData(key)))
  const response = (version, anchor, prompt) => chatDetailCacheValue({
    messages: [{ id: `page-${version}` }], offset: 1, total: 2,
    owner_requests: [{ id: 'r', prompt }], owner_block_run_id: anchor,
    owner_requests_version: version, pending_question_id: null,
  })

  let resolveDelayed
  const delayed = new Promise(resolve => { resolveDelayed = resolve })
  const acceptedDelayed = delayed.then(latest => acceptReturnToLatestDetail(queryClient, key, latest))
  resolveDelayed(response(3, 'stale-anchor', 'Old?'))
  assert.equal(ownerEnvelope(await acceptedDelayed).block_run_id, 'current-anchor')
  assert.equal(remount().block_run_id, 'current-anchor')
  assert.equal(remount().version, 9)
  assert.equal(cached.messages[0].id, 'page-3', 'the returned transcript page still loads')

  const equal = acceptReturnToLatestDetail(queryClient, key, response(9, 'wrong-anchor', 'Contradictory?'))
  assert.equal(ownerEnvelope(equal).block_run_id, 'current-anchor')
  assert.equal(remount().requests[0].prompt, 'Current?')

  const newer = acceptReturnToLatestDetail(queryClient, key, response(10, 'new-anchor', 'New?'))
  assert.equal(ownerEnvelope(newer).block_run_id, 'new-anchor')
  assert.equal(remount().version, 10)
  assert.equal(remount().requests[0].prompt, 'New?')
})

test('bounded historical question window is not the latest tail', () => {
  const historical = chatDetailCacheValue({
    offset: 9, total: 500, messages: [{ id: 'before' }, { id: 'question' }],
  })
  assert.equal(hasUnloadedNewerMessages(historical), true)
  assert.equal(historical.restorationWindowComplete, false)
  const latest = chatDetailCacheValue({
    offset: 499, total: 500, messages: [{ id: 'latest' }],
  })
  assert.equal(hasUnloadedNewerMessages(latest), false)
  assert.equal(latest.restorationWindowComplete, true)
})

test('cache first paint requires the saved reading coordinate when one exists', () => {
  assert.equal(chatCacheEntryState(null), 'missing')
  assert.equal(chatCacheEntryState({ messages: [], offset: 0 }), 'missing',
    'legacy or previously poisoned cache shapes fail closed')
  assert.equal(chatCacheEntryState({
    restorationWindowComplete: true, messages: [], offset: 0,
  }), 'paintable',
    'a complete newly-created empty chat can paint before background refresh')
  const cached = {
    restorationWindowComplete: true,
    offset: 4,
    messages: [{ id: 'server-row', cid: 'client-row', role: 'user', ts: 10 }],
  }
  assert.equal(chatCacheEntryState(cached, 'server-row'), 'paintable')
  assert.equal(chatCacheEntryState(cached, 'client-row'), 'paintable',
    'optimistic-to-server aliases remain valid restoration coordinates')
  assert.equal(chatCacheEntryState(cached, 'user-10'), 'missing',
    'a role/timestamp alias waits for passive canonical remapping')
  assert.equal(chatCacheEntryState({
    restorationWindowComplete: true,
    offset: 4,
    messages: [{ id: 'persisted-answer', role: 'assistant', ts: 12 }],
  }, 'assistant-4'), 'paintable',
  'a live-first positional alias survives the authoritative timestamp')
  assert.equal(chatCacheEntryState(cached, 'server-row', true), 'validating',
    'a nested part mounts behind the gate for committed DOM validation')
  assert.equal(chatCacheEntryState(cached, 'missing-row', true), 'missing',
    'a nested part cannot validate when its row is absent')
  assert.equal(chatCacheEntryState(cached, 'missing-row'), 'missing',
    'an incomplete cache stays hidden until the anchor-addressed read settles')
})


test('a running cache enters the in-place stream reconciliation phase', () => {
  const running = {
    restorationWindowComplete: true,
    running: true,
    pending_question_id: null,
    offset: 0,
    messages: [{ id: 'owner-row', role: 'user', ts: 1 }],
  }
  assert.equal(chatCacheEntryState(running), 'stream-catchup')
  const parked = {
    ...running,
    pending_question_id: 'question-1',
    messages: [{
      role: 'assistant',
      blocks: [{ type: 'question', question_id: 'question-1', questions: [] }],
    }],
  }
  assert.equal(chatCacheEntryState(parked), 'paintable',
    'a parked question has no possible stream output')
  assert.equal(chatCacheEntryState({ ...parked, messages: running.messages }), 'missing',
    'a pending marker cannot make a cache paintable without its card')
  assert.equal(chatCacheEntryState(running, 'missing-row'), 'missing',
    'missing saved history remains stronger than the stream gate')
})

test('message row addresses remain stable across authoritative replacements', () => {
  assert.equal(messageKey({ id: 'message-1', role: 'user', ts: 10 }, 4), 'message-1')
  assert.equal(messageKey({ id: 7 }, 4), '7')
  assert.equal(messageKey({ cid: 'client-1', role: 'user', ts: 10 }, 4), 'client-1')
  assert.equal(messageKey({ role: 'assistant', ts: 10 }, 4), 'assistant-10')
  assert.equal(messageKey({ role: 'assistant' }, 4), 'assistant-4')
  const replaced = { id: 'server-1', cid: 'client-1', role: 'user', ts: 10 }
  assert.equal(messageMatchesKey(replaced, 4, 'server-1'), true)
  assert.equal(messageMatchesKey(replaced, 4, 'client-1'), true)
  assert.equal(messageMatchesKey(replaced, 4, 'user-10'), true)
  assert.equal(messageMatchesKey(replaced, 4, 'user-4'), true)
  assert.equal(messageMatchesKey(replaced, 4, 'assistant-10'), false)
})

test('prefetched chat detail matches the synchronous ChatView cache contract', () => {
  const source = {
    updated_at: '2026-07-30T12:00:00Z',
    messages: [{
      role: 'assistant',
      blocks: [{ type: 'tool', status: 'running' }, { type: 'text', text: 'done' }],
    }],
    offset: 12,
    total: 13,
    running: false,
    active_assistant_message_id: 'assistant-current',
    active_goal_objective: 'Finish the migration',
    goal: {
      id: 'goal-1', objective: 'Finish the migration', status: 'completed',
      resumable: false,
    },
    pending_messages: [{ id: 'queued' }],
    pending_question_id: 'question-1',
    waits: [{ id: 'wait-1', description: 'CI finishes', status: 'armed' }],
    background_helpers: {
      count: 1,
      items: [{ id: 'helper-1', task_key: 'audit', status: 'running' }],
    },
    provider: 'codex',
    session_id: 'thread-current',
    created_by_app_id: 7,
    provider_switch_locked: true,
    agent_settings_json: { model: 'example' },
    effective_agent_settings: { effort: 'high' },
    has_assistant_turns: true,
    auto_resume_on_limit: true,
    project: { id: 'p1', name: 'Site', root_path: 'projects/p1' },
    branch_origin: { chat_id: 'source', title: 'Trip plan', through_count: 2, available: true },
    helper_delegation_id: 'helper-a',
    helper_parent_chat_id: 'parent-a',
  }

  const cached = chatDetailCacheValue(source)

  assert.equal(cached.restorationWindowComplete, true)
  assert.equal(cached.messages[0].blocks[0].status, 'done')
  assert.equal(cached.updated_at, source.updated_at)
  assert.equal(cached.activeAssistantMessageId, 'assistant-current')
  assert.equal(source.messages[0].blocks[0].status, 'running', 'projection does not mutate the response')
  assert.equal(cached.offset, 12)
  assert.equal(cached.activeGoalObjective, undefined)
  assert.deepEqual(cached.goal, source.goal)
  assert.equal(cached.pending_question_id, 'question-1')
  assert.deepEqual(cached.waits, source.waits)
  assert.deepEqual(cached.background_helpers, source.background_helpers)
  assert.deepEqual(cached.chatInfo, {
    provider: 'codex',
    session_id: 'thread-current',
    created_by_app_id: 7,
    provider_switch_locked: true,
    agent_settings_json: { model: 'example' },
    effective: { effort: 'high' },
    has_assistant_turns: true,
    auto_resume_on_limit: true,
    project: { id: 'p1', name: 'Site', root_path: 'projects/p1' },
    branch_origin: { chat_id: 'source', title: 'Trip plan', through_count: 2, available: true },
    helper_delegation_id: 'helper-a',
    helper_parent_chat_id: 'parent-a',
  })
})

test('malformed detail projections never gain first-paint provenance', () => {
  assert.equal(chatDetailCacheValue({
    messages: [], offset: 0, total: 0,
  }).restorationWindowComplete, true)
  assert.equal(chatDetailCacheValue({
    messages: [], offset: 0,
  }).restorationWindowComplete, false)
  assert.equal(chatDetailCacheValue({
    messages: [], total: 0,
  }).restorationWindowComplete, false)
  assert.equal(chatDetailCacheValue({
    offset: 0, total: 0,
  }).restorationWindowComplete, false)
  assert.equal(chatDetailCacheValue({
    messages: [{ id: 'tail' }], offset: -1, total: 1,
  }).restorationWindowComplete, false)
  assert.equal(chatDetailCacheValue({
    messages: [{ id: 'tail' }], offset: 2, total: 9,
  }).restorationWindowComplete, false)
})

test('optimistic handoff fills an empty cache without replacing a concurrent transcript', () => {
  const mounted = [{ id: 'local-row', optimistic: true }]
  assert.deepEqual(optimisticHandoffWindow({ messages: [], offset: 0 }, mounted, 4), {
    messages: mounted,
    offset: 4,
    restorationWindowComplete: true,
  })
  const concurrent = [{ id: 'concurrent-row' }]
  assert.deepEqual(optimisticHandoffWindow({
    messages: concurrent, offset: 7, restorationWindowComplete: true,
  }, mounted, 4), {
    messages: concurrent,
    offset: 7,
    restorationWindowComplete: true,
  })
  assert.equal(optimisticHandoffWindow({
    messages: concurrent, offset: 7,
  }, mounted, 4).restorationWindowComplete, false,
  'a legacy concurrent publication cannot inherit provenance from the server response')
})

test('a retained snapshot requires both the row version and pending card', () => {
  const updated_at = '2026-07-30T12:00:00Z'
  const question = {
    role: 'assistant',
    blocks: [{ type: 'question', question_id: 'question-1', questions: [] }],
  }
  const cached = { updated_at, messages: [question] }
  assert.equal(chatSnapshotMatchesRuntime(cached, {
    updated_at,
  }), true)
  assert.equal(chatSnapshotMatchesRuntime(cached, {
    updated_at: '2026-07-30T12:00:01Z',
  }), false)
  assert.equal(chatSnapshotMatchesRuntime(cached, {}), false)
  assert.equal(chatSnapshotMatchesRuntime({}, {
    updated_at,
  }), false)
  assert.equal(chatSnapshotMatchesRuntime(cached, {
    updated_at,
    pending_question_id: 'question-1',
  }), true)
  assert.equal(chatSnapshotMatchesRuntime({ ...cached, messages: [] }, {
    updated_at,
    pending_question_id: 'question-1',
  }), false)
  assert.equal(chatSnapshotMatchesRuntime({
    ...cached,
    messages: [{
      ...question,
      blocks: [{ ...question.blocks[0], answers: { pick: 'yes' } }],
    }],
  }, {
    updated_at,
    pending_question_id: 'question-1',
  }), false)
  assert.equal(chatSnapshotMatchesRuntime(cached, {
    updated_at,
    pending_question_id: 'question-2',
  }), false)
})

test('a retained running snapshot requires the current assistant owner', () => {
  const updated_at = '2026-07-30T12:00:00Z'
  const cached = {
    updated_at,
    activeAssistantMessageId: 'assistant-before-restart',
    messages: [],
  }
  assert.equal(chatSnapshotMatchesRuntime(cached, {
    updated_at,
    active_assistant_message_id: 'assistant-before-restart',
  }), true)
  assert.equal(chatSnapshotMatchesRuntime(cached, {
    updated_at,
    active_assistant_message_id: 'assistant-current',
  }), false)
  assert.equal(chatSnapshotMatchesRuntime({ updated_at, messages: [] }, {
    updated_at,
    active_assistant_message_id: 'assistant-current',
  }), false, 'a legacy cache cannot claim a newly identified live owner')
})

test('an idle foreground runtime refetches only when it disproves the cache', () => {
  const updated_at = '2026-07-30T12:00:00Z'
  const cached = {
    updated_at,
    activeAssistantMessageId: null,
    messages: [],
  }
  const matching = {
    running: false,
    updated_at,
    active_assistant_message_id: null,
  }
  assert.equal(shouldRefetchTranscriptForRuntime(cached, matching), false)
  assert.equal(shouldRefetchTranscriptForRuntime(cached, {
    ...matching,
    updated_at: '2026-07-30T12:01:00Z',
  }), true)
  assert.equal(shouldRefetchTranscriptForRuntime(cached, matching, true), false,
    'local work remains authoritative until it settles')
  assert.equal(shouldRefetchTranscriptForRuntime(cached, {
    ...matching,
    running: true,
  }), false, 'a live run reconciles through its stream instead')
})

test('a lifecycle card that changed without a transcript write disproves the cache', () => {
  const detail = {
    updated_at: '2026-07-30T12:00:00Z', messages: [], total: 0, offset: 0,
    lifecycle_projection_key: 'before-cancel',
  }
  const cached = chatDetailCacheValue(detail)
  const runtime = { ...detail, running: false }
  assert.equal(shouldRefetchTranscriptForRuntime(cached, runtime), false)
  const cancelled = { ...runtime, lifecycle_projection_key: 'after-cancel' }
  assert.equal(shouldRefetchTranscriptForRuntime(cached, cancelled), true,
    'a cancelled Wait adds its card with the same updated_at')
  assert.equal(shouldRefetchTranscriptForRuntime(
    chatDetailCacheValue({ ...detail, lifecycle_projection_key: 'after-cancel' }), cancelled,
  ), false)
  assert.equal(shouldRefetchTranscriptForRuntime({ ...cached, lifecycleProjectionKey: null }, runtime), true,
    'a cache saved before the key existed is read once to seed it')
})

test('pending question lookup requires the exact unanswered owner row', () => {
  const messages = [
    { role: 'user', content: 'choose' },
    {
      role: 'assistant',
      blocks: [{ type: 'question', question_id: 'question-1', questions: [] }],
    },
  ]
  assert.equal(hasPendingQuestionMessage(messages, 'question-1'), true)
  assert.equal(hasPendingQuestionMessage(messages, 'question-2'), false)
  assert.equal(hasPendingQuestionMessage([], 'question-1'), false)
  assert.equal(hasPendingQuestionMessage([{
    ...messages[1],
    blocks: [{ ...messages[1].blocks[0], answers: { pick: 'yes' } }],
  }], 'question-1'), false)
})

test('a tail refresh retains every verified older row needed by a saved address', () => {
  const loaded = Array.from({ length: 40 }, (_, index) => ({
    id: `message-${index + 5}`,
    content: `Loaded ${index + 5}`,
  }))
  const recent = Array.from({ length: 20 }, (_, index) => ({
    id: `message-${index + 25}`,
    content: `Fresh ${index + 25}`,
  }))
  const merged = mergeRecentMessagesIntoLoadedWindow({
    loadedMessages: loaded,
    loadedOffset: 5,
    recentMessages: recent,
    recentOffset: 25,
  })
  assert.equal(merged.offset, 5)
  assert.equal(merged.messages.length, 40)
  assert.equal(merged.messages[0].content, 'Loaded 5')
  assert.equal(merged.messages[20].content, 'Fresh 25')
})


test('continuation wait is retained on reopen and cleared by a resumed snapshot', () => {
  const cached = chatDetailCacheValue({ messages: [], continuation_wait: 'restart_required' })
  assert.equal(cached.continuationWait, 'restart_required')
  assert.equal(chatDetailCacheValue({ messages: [], continuation_wait: null }).continuationWait, null)
  assert.equal(chatDetailCacheValue({ messages: [] }).continuationWait, null)
})

test('exact decision coordinate matches the saved card after answer, not another pending question', () => {
  const answered = { role: 'assistant', id: 'old', blocks: [{ type: 'question', question_id: 'choice', answers: { q: 'Not now' } }] }
  const pending = { role: 'assistant', id: 'new', blocks: [{ type: 'question', question_id: 'new-choice' }] }
  assert.equal(messageMatchesKey(answered, 1, 'question:choice'), true)
  assert.equal(messageMatchesKey(pending, 2, 'question:choice'), false)
  assert.equal(chatCacheEntryState({ restorationWindowComplete: true, messages: [answered], offset: 1 }, 'question:choice'), 'paintable')
  assert.equal(chatCacheEntryState({ restorationWindowComplete: true, messages: [pending], offset: 2 }, 'question:choice'), 'missing')
})

test('helper retry identity survives detail caching and does not leak into an ordinary chat', () => {
  const helper = chatDetailCacheValue({
    messages: [], helper_delegation_id: 'delegation-a', helper_parent_chat_id: 'parent-a',
  })
  assert.equal(helper.chatInfo.helper_delegation_id, 'delegation-a')
  assert.equal(helper.chatInfo.helper_parent_chat_id, 'parent-a')
  const ordinary = chatDetailCacheValue({ messages: [] })
  assert.equal(ordinary.chatInfo.helper_delegation_id, null)
  assert.equal(ordinary.chatInfo.helper_parent_chat_id, null)
})

test('canonical cache round-trips the complete shown owner envelope', () => {
  const data = { messages: [], offset: 0, total: 0,
    owner_requests: [{ id: 'r' }], pending_question_id: 'card',
    owner_block_run_id: 'rt-ask', owner_requests_version: 7 }
  const cached = chatDetailCacheValue(data)
  assert.deepEqual(cached.owner_requests, data.owner_requests)
  assert.equal(cached.owner_requests_hidden, true)
  assert.equal(cached.owner_block_run_id, 'rt-ask')
  assert.equal(cached.owner_requests_version, 7)
})
