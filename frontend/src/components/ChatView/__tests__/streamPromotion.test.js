/*
 * Tests for pure stream-to-message promotion helpers.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { assistantAnchorKey, messageKey } from '../../../lib/chatDetailCache.js'

import {
  assistantStreamBelongsToActiveMessage,
  streamItemsToAssistantPayload,
  carryDurableBlockState,
  promoteAssistantStream,
  promoteAssistantStreamWithFollowingMessages,
  assistantStreamCoversMessage,
  messageCoversAssistantStream,
  chooseActiveAssistantSurface,
  assistantMessageText,
  findTrailingAssistantPartialIndex,
  streamItemsHaveRenderableContent,
  streamItemToBlock,
  assistantBlockKey,
  chooseActiveAssistantMirrorIndex,
  chooseActiveAssistantDataKey,
} from '../streamPromotion.js'

test('only the server-owned assistant stream may promote into history', () => {
  assert.equal(assistantStreamBelongsToActiveMessage(
    'assistant-current', 'assistant-current',
  ), true)
  assert.equal(assistantStreamBelongsToActiveMessage(
    'assistant-before-restart', 'assistant-current',
  ), false)
  assert.equal(assistantStreamBelongsToActiveMessage(
    null, 'assistant-current',
  ), false, 'unidentified regenerable state fails closed once an owner exists')
  assert.equal(assistantStreamBelongsToActiveMessage(
    'legacy-stream', null,
  ), true, 'rolling servers retain the legacy transcript-boundary fallback')
})

// Lever 2a: the live tool item carries tool_use_id, and streamItemToBlock
// spreads ...item, so the identity flows onto the promoted DB-shaped block for
// free — MsgContent then keys the persisted tool block by the same id the live
// stream used, so a promote (or reopen) reuses the ToolBlock by identity.
test('streamItemToBlock carries tool_use_id onto the promoted tool block', () => {
  const block = streamItemToBlock({
    type: 'tool', tool: 'Bash', input: 'ls', output: 'a', status: 'done',
    tool_use_id: 'toolu_42',
  })
  assert.equal(block.type, 'tool')
  assert.equal(block.tool_use_id, 'toolu_42',
    'tool_use_id must flow through the promotion so live and persisted keys agree')
})

test('streamItemToBlock leaves tool_use_id absent for a legacy tokenless item', () => {
  const block = streamItemToBlock({
    type: 'tool', tool: 'Bash', input: 'ls', output: 'a', status: 'running',
  })
  assert.equal(block.tool_use_id, undefined, 'no id on the item → none on the block; ordinal key applies')
  assert.equal(block.status, 'done', 'running promotes to done as before')
})

test('streamItemsToAssistantPayload preserves text boundaries in legacy content', () => {
  const payload = streamItemsToAssistantPayload([
    { type: 'text', content: 'first' },
    { type: 'tool', tool: 'Bash', status: 'running', input: 'ls' },
    { type: 'text', content: 'second' },
  ])

  assert.equal(payload.content, 'first\n\nsecond')
  assert.deepEqual(payload.blocks.map(b => b.type), ['text', 'tool', 'text'])
  assert.equal(payload.blocks[1].status, 'done')
})

test('active live payload keeps a durable answer while retaining newer replay output', () => {
  const question = {
    type: 'question',
    question_id: 'b2991163-0d7b-4b85-9bf3-82fcc8ae0e04',
    questions: [{
      id: 'push_requeue_787',
      question: 'Should I push exact commit fd0e64eed to #787 and requeue that head?',
    }],
  }
  const answers = {
    'Should I push exact commit fd0e64eed to #787 and requeue that head?':
      'Push & requeue (Recommended)',
  }
  const payload = streamItemsToAssistantPayload([
    { type: 'text', content: 'The remote is unchanged.' },
    question,
    { type: 'tool', tool: 'Bash', status: 'running', input: 'verify head' },
    { type: 'text', content: 'The protected queue is still running.' },
  ], { finalize: false })
  payload.blocks = carryDurableBlockState(payload.blocks, [
    { type: 'text', content: 'The remote is unchanged.' },
    { ...question, answers },
  ])

  assert.deepEqual(payload.blocks[1].answers, answers,
    'the authoritative saved answer must survive a blank question replay')
  assert.equal(payload.blocks.at(-1).content, 'The protected queue is still running.',
    'newer live progress must remain visible while the answer is carried')
  assert.equal(payload.blocks[2].status, 'running',
    'the active payload must retain live tool state')
})

test('a durable answer overrides conflicting optimistic replay state', () => {
  const question = {
    type: 'question',
    question_id: 'question-authority',
    questions: [{ id: 'choice', question: 'Which direction?' }],
  }
  const savedAnswers = { 'Which direction?': 'Keep the durable choice' }
  const liveAnswers = { 'Which direction?': 'Stale optimistic choice' }

  const [carried] = carryDurableBlockState(
    [{ ...question, answers: liveAnswers }],
    [{ ...question, answers: savedAnswers }],
  )

  assert.deepEqual(carried.answers, savedAnswers)
})

test('an empty saved answer map cannot erase newer live answer state', () => {
  const question = {
    type: 'question',
    question_id: 'question-empty-snapshot',
    questions: [{ id: 'choice', question: 'Which direction?' }],
  }
  const liveAnswers = { 'Which direction?': 'Accepted live choice' }

  const [carried] = carryDurableBlockState(
    [{ ...question, answers: liveAnswers }],
    [{ ...question, answers: {} }],
  )

  assert.deepEqual(carried.answers, liveAnswers)
})

test('a durable restart action survives blank live question replay', () => {
  const question = {
    type: 'question',
    question_id: 'restart-card',
    questions: [{ id: 'restart', question: 'Restart now?' }],
  }
  const platformAction = {
    type: 'restart', version: 1, action_id: 'exact-source', status: 'activated',
  }

  const [carried] = carryDurableBlockState(
    [question],
    [{ ...question, platform_action: platformAction }],
  )

  assert.equal(carried.platform_action, platformAction)
  assert.equal(streamItemToBlock({
    ...question, platform_action: platformAction,
  }).platform_action, platformAction)
})

test('a durable generated file survives a sparse live replay', () => {
  const durableFile = {
    name: 'report.pdf', size: 700, mime_type: 'application/pdf',
  }
  const carried = carryDurableBlockState(
    [{
      type: 'tool', tool: 'Bash', tool_use_id: 'tool-pdf', status: 'done',
    }],
    [{
      type: 'generated_files', files: [durableFile],
    }],
  )

  assert.deepEqual(carried.at(-1), {
    type: 'generated_files', files: [durableFile],
  })
})

test('final promotion cannot erase a generated-file card from its durable row', () => {
  const durableFile = {
    name: 'report.pdf', size: 700, mime_type: 'application/pdf',
  }
  const messages = [{
    id: 'assistant-pdf',
    role: 'assistant',
    content: 'Creating it.',
    blocks: [{ type: 'generated_files', files: [durableFile] }],
  }]

  const [promoted] = promoteAssistantStream(messages, {
    assistantMessageId: 'assistant-pdf',
    items: [{
      type: 'tool', tool: 'Bash', tool_use_id: 'tool-pdf', status: 'done',
    }, { type: 'text', content: 'Created report.pdf.' }],
  })

  assert.deepEqual(promoted.blocks.at(-1), {
    type: 'generated_files', files: [durableFile],
  })
})

test('context compaction survives live promotion as its own block', () => {
  const item = {
    type: 'context_compaction', provider: 'codex', trigger: 'auto',
  }
  const payload = streamItemsToAssistantPayload([
    { type: 'tool', tool: 'Read', status: 'done' },
    item,
    { type: 'text', content: 'continued' },
  ])

  assert.deepEqual(payload.blocks[1], item)
  assert.equal(payload.content, 'continued')
  assert.equal(assistantStreamCoversMessage({
    role: 'assistant',
    blocks: [item],
  }, [item, { type: 'text', content: 'continued' }]), true)
})

test('a marker for steps only the owner is sent survives promotion and matches its saved copy', () => {
  const items = [{ type: 'work' }, { type: 'text', content: 'Here it is.' }, { type: 'work', minor: true }]
  assert.deepEqual(streamItemsToAssistantPayload(items).blocks, items)
  assert.equal(assistantStreamCoversMessage({ role: 'assistant', blocks: items.slice(0, 1) }, items), true)
  assert.equal(messageCoversAssistantStream({ role: 'assistant', blocks: items }, items), true)
  // Nothing but the marker on both sides still names one reply, not two.
  assert.notDeepEqual(chooseActiveAssistantSurface({ role: 'assistant', blocks: items.slice(0, 1) }, items.slice(0, 1)),
    { hideMessage: false, suppressStream: false })
})

test('a compaction the end of its reply cut off leaves no marker', () => {
  const running = { type: 'context_compaction', provider: 'claude', status: 'running' }
  const pause = { type: 'error', message: 'Paused for a platform update.' }
  const text = { type: 'text', content: 'Carrying on.' }
  const kept = items => promoteAssistantStream([], { items })[0].blocks.map(block => block.type)
  assert.deepEqual(kept([running, pause]), ['error'])
  assert.deepEqual(kept([text, running]), ['text'])
  assert.deepEqual(kept([running, text]), ['context_compaction', 'text'], 'later work proves it ended')
  assert.deepEqual(kept([{ ...running, status: undefined }, pause]), ['context_compaction', 'error'])
  assert.equal(streamItemsHaveRenderableContent([running]), false)
})

test('a reply that held only a cut-off compaction leaves no row', () => {
  const items = [{ type: 'context_compaction', provider: 'claude', status: 'running' }]
  const asked = { role: 'user', ts: 1, content: 'Go on.' }
  const later = { role: 'user', ts: 9, content: 'Later.' }
  const saved = { role: 'assistant', id: 'run-1', ts: 2, blocks: items }
  assert.deepEqual(promoteAssistantStream([asked], { items, assistantMessageId: 'run-1' }), [asked])
  assert.deepEqual(promoteAssistantStream([asked, saved], { items, assistantMessageId: 'run-1' }), [asked])
  const next = { role: 'user', ts: 5, content: 'Next.' }
  assert.deepEqual(promoteAssistantStreamWithFollowingMessages([asked, saved, later], {
    items, assistantMessageId: 'run-1', followingMessages: [next],
  }), [asked, next, later])
})

test('source switch preserves the active answer block key namespace', () => {
  const dbBlocks = [
    { type: 'text', content: 'Inspecting' },
    { type: 'tool', tool: 'Bash', status: 'running', tool_use_id: 'toolu_same' },
    { type: 'text', content: 'Done' },
    { type: 'tool', tool: 'Read', status: 'running' },
  ]
  const liveBlocks = streamItemsToAssistantPayload(dbBlocks, { finalize: false }).blocks

  assert.deepEqual(
    liveBlocks.map(assistantBlockKey),
    dbBlocks.map(assistantBlockKey),
    'DB partial → live SSE must retain tool ids and ordinal text/tool fallbacks so React reuses every block slot',
  )
  assert.deepEqual(
    liveBlocks.map(assistantBlockKey),
    [0, 'toolu_same', 2, 't-3'],
    'tools use tool_use_id ?? ordinal while text stays ordinal',
  )
})

test('live payload conversion preserves running tools and thinking clock anchors', () => {
  const payload = streamItemsToAssistantPayload([
    { type: 'tool', tool: 'Bash', status: 'running', tool_use_id: 'toolu_live' },
    {
      type: 'thinking', content: 'checking', duration_ms: 1200,
      startedAt: 100, lastAt: 200,
    },
  ], { finalize: false })

  assert.equal(payload.blocks[0].status, 'running', 'the unified live renderer keeps its spinner')
  assert.equal(payload.blocks[1].startedAt, 100)
  assert.equal(payload.blocks[1].lastAt, 200, 'the unified live renderer keeps its timer anchor')
})

test('final promotion marks a deferred thought complete without changing live state', () => {
  const thought = {
    type: 'thinking', content: '', thinking_id: 'think-1',
    thinking_deferred: true, thinking_revision: 24000,
  }

  const live = streamItemToBlock(thought, { finalize: false })
  const final = streamItemToBlock(thought)

  assert.equal(live.thinking_complete, undefined)
  assert.equal(final.thinking_complete, true,
    'completion metadata lets an open lazy disclosure offer full loading without polling')
})

test('promoteAssistantStream appends when there is no bridge partial', () => {
  const messages = [{ role: 'user', ts: 1, content: 'hi' }]
  const next = promoteAssistantStream(messages, {
    items: [{ type: 'text', content: 'hello' }],
  })

  assert.equal(next.length, 2)
  assert.equal(next[1].role, 'assistant')
  assert.equal(next[1].content, 'hello')
})

test('promoteAssistantStream replaces mounted partial even after steered user row', () => {
  const messages = [
    { role: 'user', ts: 1, content: 'q1' },
    { role: 'assistant', ts: 2, content: 'partial', blocks: [{ type: 'text', content: 'partial' }] },
    { role: 'user', ts: 3, content: 'fast-forwarded q2' },
  ]

  const next = promoteAssistantStream(messages, {
    bridgeTs: 2,
    items: [{ type: 'text', content: 'updated live stream' }],
  })

  assert.equal(next.length, 3)
  assert.equal(next[1].role, 'assistant')
  assert.equal(next[1].ts, 2)
  assert.equal(next[1].content, 'updated live stream')
  assert.equal(next[2].content, 'fast-forwarded q2')
})

test('assistant identity updates its exact row without using transcript position', () => {
  const messages = [
    { role: 'user', ts: 1, content: 'q1' },
    { id: 'assistant-1', role: 'assistant', ts: 2, content: 'partial' },
    { role: 'user', ts: 3, hidden: true, content: 'question answer' },
  ]

  const next = promoteAssistantStream(messages, {
    assistantMessageId: 'assistant-1',
    bridgeTs: 999,
    items: [{ type: 'text', content: 'continued after the answer' }],
  })

  assert.equal(next.length, 3)
  assert.equal(next[1].id, 'assistant-1')
  assert.equal(next[1].content, 'continued after the answer')
  assert.equal(next[2], messages[2])
})

test('a new assistant identity cannot replace a stale pre-restart bridge above later turns', () => {
  const messages = [
    { role: 'user', ts: 1, content: 'old request' },
    { role: 'assistant', ts: 2, content: 'old pre-restart partial' },
    { role: 'user', ts: 3, kind: 'continuation', content: 'resume' },
    { id: 'assistant-older', role: 'assistant', ts: 4, content: 'older reply' },
  ]

  const next = promoteAssistantStream(messages, {
    assistantMessageId: 'assistant-current',
    bridgeTs: 2,
    items: [{ type: 'question', question_id: 'restart-q', questions: [] }],
  })

  assert.equal(next.length, 5)
  assert.equal(next[1].content, 'old pre-restart partial',
    'the stale bridge remains untouched in history')
  assert.equal(next.at(-1).id, 'assistant-current')
  assert.equal(next.at(-1).blocks[0].question_id, 'restart-q')
})

test('an id-capable stream may adopt only a current id-less rolling partial', () => {
  const messages = [
    { role: 'user', ts: 1, content: 'request' },
    { role: 'assistant', ts: 2, content: 'partial' },
  ]

  const next = promoteAssistantStream(messages, {
    assistantMessageId: 'assistant-current',
    bridgeTs: 2,
    items: [{ type: 'text', content: 'complete' }],
  })

  assert.equal(next.length, 2)
  assert.equal(next[1].id, 'assistant-current')
  assert.equal(next[1].content, 'complete')
})

test('a restored continuation stays beside its bridged assistant, ahead of newer local rows', () => {
  const messages = [
    { role: 'user', ts: 1, content: 'original request' },
    {
      role: 'assistant',
      ts: 2,
      content: 'Paused for restart',
      blocks: [{ type: 'error', message: 'Paused for restart' }],
    },
    { role: 'user', ts: 4, cid: 'later-owner-row', content: 'newer local request' },
  ]
  const marker = {
    role: 'user',
    ts: 3,
    cid: 'restart-resume-run-1',
    kind: 'continuation',
    continuation_reason: 'restart',
    content: 'continue',
  }

  const next = promoteAssistantStreamWithFollowingMessages(messages, {
    bridgeTs: 2,
    items: [{ type: 'error', message: 'Paused for restart' }],
    followingMessages: [marker],
  })

  assert.deepEqual(next.map(message => message.ts), [1, 2, 3, 4])
  assert.equal(next[2], marker)
  assert.equal(next[3].content, 'newer local request')
})

test('ordinary queued rows remain after the completed assistant despite older send timestamps', () => {
  const messages = [
    { role: 'user', ts: 10, content: 'first request' },
    { role: 'assistant', ts: 30, content: 'completed response' },
  ]
  const queued = { role: 'user', ts: 20, cid: 'queued', content: 'follow-up' }

  const next = promoteAssistantStreamWithFollowingMessages(messages, {
    items: [],
    bridgeTs: 30,
    followingMessages: [queued],
  })

  assert.deepEqual(next.map(message => message.content), [
    'first request',
    'completed response',
    'follow-up',
  ])
})

test('a live steer commits the visible paragraph before its owner row in one list revision', () => {
  const before = [{ role: 'user', ts: 10, cid: 'first', content: 'start' }]
  const steered = { role: 'user', ts: 20, cid: 'steer', steered: true, content: 'Please add this constraint.' }

  const after = promoteAssistantStreamWithFollowingMessages(before, {
    assistantMessageId: 'active-assistant',
    items: [{ type: 'text', content: 'I am writing the first paragraph.' }],
    followingMessages: [steered],
  })

  assert.equal(before.length, 1, 'the pre-cut list is not partially mutated')
  assert.deepEqual(after.map(message => message.role), ['user', 'assistant', 'user'])
  assert.equal(after[1].content, 'I am writing the first paragraph.')
  assert.equal(after[2], steered)
})

test('promoteAssistantStream carries persisted question answers by identity', () => {
  const messages = [{
    role: 'assistant',
    ts: 9,
    content: '',
    blocks: [{
      type: 'question',
      question_id: 'q-1',
      questions: [{ id: 'choice', question: 'Pick?' }],
      answers: { Pick: 'A' },
    }],
  }]

  const next = promoteAssistantStream(messages, {
    bridgeTs: 9,
    items: [{
      type: 'question',
      question_id: 'q-1',
      questions: [{ id: 'choice', question: 'Pick?' }],
    }],
  })

  assert.deepEqual(next[0].blocks[0].answers, { Pick: 'A' })
})

test('same-turn answer settlement keeps the question and all pre/post-answer output in one row', () => {
  const messages = [{
    role: 'assistant',
    ts: 9,
    content: 'Before the question',
    blocks: [
      { type: 'text', content: 'Before the question' },
      { type: 'tool', tool: 'Bash', status: 'done', output: 'before-output' },
      {
        type: 'question',
        question_id: 'q-1',
        questions: [{ id: 'choice', question: 'Continue?' }],
        answers: { 'Continue?': 'Yes' },
      },
    ],
  }]
  const items = [
    { type: 'text', content: 'Before the question' },
    { type: 'tool', tool: 'Bash', status: 'done', output: 'before-output' },
    {
      type: 'question',
      question_id: 'q-1',
      questions: [{ id: 'choice', question: 'Continue?' }],
    },
    { type: 'tool', tool: 'Read', status: 'done', output: 'after-output' },
    { type: 'text', content: 'After the answer' },
  ]

  const next = promoteAssistantStream(messages, { items, bridgeTs: 9 })

  assert.equal(next.length, 1, 'same-turn settlement replaces the active row')
  assert.deepEqual(next[0].blocks.map(block => block.type), [
    'text', 'tool', 'question', 'tool', 'text',
  ])
  assert.deepEqual(next[0].blocks[2].answers, { 'Continue?': 'Yes' })
  assert.equal(next[0].blocks[1].output, 'before-output')
  assert.equal(next[0].blocks[3].output, 'after-output')
  assert.equal(next[0].blocks[4].content, 'After the answer')
})


test('assistantMessageText reads persisted text blocks', () => {
  assert.equal(assistantMessageText({
    role: 'assistant',
    content: 'legacy',
    blocks: [
      { type: 'text', content: 'first' },
      { type: 'tool', tool: 'Bash' },
      { type: 'text', content: 'second' },
    ],
  }), 'first\n\nsecond')
})

test('assistantStreamCoversMessage treats a tiny persisted partial as covered by a richer live stream', () => {
  assert.equal(assistantStreamCoversMessage(
    { role: 'assistant', ts: 2, content: 'I', blocks: [{ type: 'text', content: 'I' }] },
    [{ type: 'text', content: 'I’ll continue from here' }],
  ), true)
})

test('assistantStreamCoversMessage rejects unrelated prior assistant text', () => {
  assert.equal(assistantStreamCoversMessage(
    { role: 'assistant', ts: 2, content: 'Previous answer', blocks: [{ type: 'text', content: 'Previous answer' }] },
    [{ type: 'text', content: 'New active answer' }],
  ), false)
})

test('assistantStreamCoversMessage matches tool-only persisted partials conservatively', () => {
  assert.equal(assistantStreamCoversMessage(
    { role: 'assistant', ts: 2, blocks: [{ type: 'tool', tool: 'Bash', status: 'done' }] },
    [{ type: 'tool', tool: 'Bash', status: 'running' }],
  ), true)
  assert.equal(assistantStreamCoversMessage(
    { role: 'assistant', ts: 2, blocks: [{ type: 'tool', tool: 'Bash', status: 'running', input: 'ls' }] },
    [{ type: 'tool', tool: 'Bash', status: 'running', input: 'pwd' }],
  ), false)
})


test('messageCoversAssistantStream prefers a richer DB partial over a stale one-letter stream', () => {
  const msg = {
    role: 'assistant',
    ts: 2,
    content: 'I can help with that',
    blocks: [{ type: 'text', content: 'I can help with that' }],
  }
  const items = [{ type: 'text', content: 'I' }]
  assert.equal(assistantStreamCoversMessage(msg, items), false)
  assert.equal(messageCoversAssistantStream(msg, items), true)
})

test('thinking identity still compares deferred revision freshness', () => {
  const message = {
    role: 'assistant',
    blocks: [{
      type: 'thinking', thinking_id: 'think-1', thinking_deferred: true,
      thinking_revision: 20,
    }],
  }
  const staleItems = [{
    type: 'thinking', thinking_id: 'think-1', thinking_deferred: true,
    thinking_revision: 10, content: '',
  }]
  assert.equal(assistantStreamCoversMessage(message, staleItems), false)
  assert.equal(messageCoversAssistantStream(message, staleItems), true)
})

test('thinking identity still compares inline prefix freshness', () => {
  const message = {
    role: 'assistant',
    blocks: [{ type: 'thinking', thinking_id: 'think-2', content: 'richer trace' }],
  }
  const staleItems = [{
    type: 'thinking', thinking_id: 'think-2', content: 'r',
  }]
  assert.equal(assistantStreamCoversMessage(message, staleItems), false)
  assert.equal(messageCoversAssistantStream(message, staleItems), true)
})

test('chooseActiveAssistantSurface hides DB partial when live replay is same turn but block metadata drifted', () => {
  const msg = {
    role: 'assistant',
    ts: 2,
    content: 'I’ll inspect the component and patch the active flow.',
    blocks: [
      { type: 'text', content: 'I’ll inspect the component and patch the active flow.' },
      { type: 'tool', tool: 'Bash', status: 'done', input: 'sed -n 1,200p app.jsx' },
      { type: 'thinking', content: 'I' },
    ],
  }
  const items = [
    { type: 'text', content: 'I’ll inspect the component and patch the active flow.' },
    // Same live turn, but catch-up/tool summaries can temporarily differ.
    { type: 'tool', tool: 'Bash', status: 'running', input: 'grep -n lookup app.jsx' },
    { type: 'thinking', content: 'I’m checking the active renderer path now.' },
  ]

  assert.equal(assistantStreamCoversMessage(msg, items), false)
  assert.equal(messageCoversAssistantStream(msg, items), false)
  assert.deepEqual(chooseActiveAssistantSurface(msg, items), {
    hideMessage: true,
    suppressStream: false,
  })
})

test('chooseActiveAssistantSurface suppresses under-caught-up stream when DB partial is richer', () => {
  const msg = {
    role: 'assistant',
    ts: 2,
    content: 'I’ll inspect the component and patch the active flow.',
    blocks: [
      { type: 'text', content: 'I’ll inspect the component and patch the active flow.' },
      { type: 'tool', tool: 'Bash', status: 'running', input: 'python3 very-long-inspection.py --all' },
      { type: 'thinking', content: 'I’m already well into the inspection.' },
    ],
  }
  const items = [
    { type: 'text', content: 'I’ll inspect the component and patch the active flow.' },
    { type: 'tool', tool: 'Bash', status: 'running', input: '' },
  ]

  assert.equal(assistantStreamCoversMessage(msg, items), false)
  assert.equal(messageCoversAssistantStream(msg, items), false)
  assert.deepEqual(chooseActiveAssistantSurface(msg, items), {
    hideMessage: false,
    suppressStream: true,
  })
})

test('a durable question cannot be hidden by a source-rich older stream prefix', () => {
  const question = {
    type: 'question',
    question_id: 'question-1',
    questions: [{ question: 'Which path?' }],
  }
  const msg = {
    role: 'assistant',
    content: 'I checked the current state.',
    blocks: [
      { type: 'text', content: 'I checked the current state.' },
      question,
    ],
  }
  const stalePrefix = [
    { type: 'text', content: 'I checked the current state.' },
    {
      type: 'tool', tool: 'Bash', status: 'done',
      input: 'inspect everything', output: 'large but older output',
    },
  ]

  assert.deepEqual(chooseActiveAssistantSurface(msg, stalePrefix), {
    hideMessage: false,
    suppressStream: true,
  })
  assert.deepEqual(chooseActiveAssistantSurface({
    ...msg,
    blocks: [msg.blocks[0], { ...question, answers: { pick: 'A' } }],
  }, stalePrefix), {
    hideMessage: false,
    suppressStream: true,
  }, 'the answered durable row stays visible until catch-up carries the card')
})

test('a stream carrying the same question may expose newer parallel output', () => {
  const question = {
    type: 'question',
    question_id: 'question-1',
    questions: [{ question: 'Which path?' }],
  }
  const msg = {
    role: 'assistant',
    content: 'I checked the current state.',
    blocks: [
      { type: 'text', content: 'I checked the current state.' },
      question,
    ],
  }
  const newerStream = [
    { type: 'text', content: 'I checked the current state.' },
    question,
    { type: 'text', content: 'A parallel helper also finished.' },
  ]

  assert.deepEqual(chooseActiveAssistantSurface(msg, newerStream), {
    hideMessage: true,
    suppressStream: false,
  })
})

test('saved final prose wins over a detailed stale replay after compact activity grouping', () => {
  const msg = {
    role: 'assistant',
    ts: 2,
    blocks: [
      { type: 'thinking', thinking_deferred: true, thinking_revision: 20 },
      { type: 'text', content: 'I’ll inspect the broken article.' },
      { type: 'activity', count: 12 },
      { type: 'text', content: 'I found the blocked embed.' },
      { type: 'activity', count: 8 },
      { type: 'text', content: 'It is fixed now, and the fallback is visible.' },
    ],
  }
  const staleReplay = [
    { type: 'thinking', content: 'A long private trace that adds weight.' },
    { type: 'text', content: 'I’ll inspect the broken article.' },
    { type: 'tool', tool: 'Bash', status: 'done', output: 'x'.repeat(200) },
    { type: 'text', content: 'I found the blocked embed.' },
    { type: 'tool', tool: 'Bash', status: 'done', output: 'y'.repeat(200) },
  ]

  assert.equal(assistantStreamCoversMessage(msg, staleReplay), false)
  assert.equal(messageCoversAssistantStream(msg, staleReplay), false)
  assert.deepEqual(chooseActiveAssistantSurface(msg, staleReplay), {
    hideMessage: false,
    suppressStream: true,
  })
})

test('chooseActiveAssistantSurface does not collapse unrelated assistant and stream surfaces', () => {
  const msg = {
    role: 'assistant',
    ts: 2,
    content: 'Previous answer',
    blocks: [{ type: 'text', content: 'Previous answer' }],
  }
  const items = [{ type: 'text', content: 'New active answer' }]

  assert.deepEqual(chooseActiveAssistantSurface(msg, items), {
    hideMessage: false,
    suppressStream: false,
  })
})

test('active trailing DB row stays mirrored across an empty to related-live source switch', () => {
  const emptyStreamIdx = chooseActiveAssistantMirrorIndex({
    bridgeMsgIdx: -1,
    trailingAssistantPartialIdx: 4,
    hasLivePayload: false,
    surface: { hideMessage: false, suppressStream: false },
  })
  const liveStreamIdx = chooseActiveAssistantMirrorIndex({
    bridgeMsgIdx: -1,
    trailingAssistantPartialIdx: 4,
    hasLivePayload: true,
    surface: { hideMessage: true, suppressStream: false },
  })

  assert.equal(emptyStreamIdx, 4)
  assert.equal(liveStreamIdx, 4,
    'the same row index keeps the active shell mounted when reconnect/question catch-up resumes')
  assert.equal(chooseActiveAssistantMirrorIndex({
    bridgeMsgIdx: -1,
    trailingAssistantPartialIdx: 4,
    hasLivePayload: true,
    surface: { hideMessage: false, suppressStream: false },
  }), -1, 'an unrelated prior assistant remains ordinary history')
})

test('stale mount bridge cannot hide a completed prior reply when a new turn streams', () => {
  const previousReply = {
    role: 'assistant',
    ts: 2,
    blocks: [
      { type: 'question', question_id: 'q-1', answers: { Continue: 'Yes' } },
      { type: 'text', content: 'The completed continuation after the answer' },
    ],
  }
  const currentPartial = {
    role: 'assistant',
    ts: 4,
    blocks: [{ type: 'text', content: 'Working on the new request' }],
  }
  const liveItems = [{ type: 'text', content: 'Working on the new request now' }]

  const bridgeSurface = chooseActiveAssistantSurface(previousReply, liveItems)
  const trailingSurface = chooseActiveAssistantSurface(currentPartial, liveItems)
  assert.deepEqual(bridgeSurface, { hideMessage: false, suppressStream: false },
    'the old answer is unrelated to the current stream')
  assert.deepEqual(trailingSurface, { hideMessage: true, suppressStream: false },
    'the current DB partial is covered by the current stream')
  assert.equal(chooseActiveAssistantMirrorIndex({
    bridgeMsgIdx: 1,
    trailingAssistantPartialIdx: 3,
    hasLivePayload: true,
    bridgeSurface,
    surface: trailingSurface,
  }), 3, 'only the current partial may be suppressed; the completed prior reply stays visible')
})

test('unrelated stale mount bridge remains history when the new turn has no DB partial', () => {
  assert.equal(chooseActiveAssistantMirrorIndex({
    bridgeMsgIdx: 1,
    trailingAssistantPartialIdx: -1,
    hasLivePayload: true,
    bridgeSurface: { hideMessage: false, suppressStream: false },
    surface: { hideMessage: false, suppressStream: false },
  }), -1)
})

test('a later visible user row retires a stale mount bridge before new stream output exists', () => {
  assert.equal(chooseActiveAssistantMirrorIndex({
    bridgeMsgIdx: 1,
    trailingAssistantPartialIdx: -1,
    bridgeFollowedByNewTurn: true,
    hasLivePayload: false,
    bridgeSurface: { hideMessage: false, suppressStream: false },
    surface: { hideMessage: false, suppressStream: false },
  }), -1, 'the completed previous reply stays in history during the empty-stream handoff')
})

test('active row data-key is latched for both live-first and DB-first source switches', () => {
  const appendAlias = chooseActiveAssistantDataKey({
    latched: null,
    mirroredMsg: null,
    mirrorIndex: -1,
    hasLivePayload: true,
    appendIndex: 12,
  })
  assert.equal(appendAlias, 'assistant-12')
  assert.equal(chooseActiveAssistantDataKey({
    latched: { key: appendAlias, mirrorKey: null },
    mirroredMsg: { role: 'assistant', ts: 9 },
    mirrorIndex: 2,
    hasLivePayload: true,
    appendIndex: 12,
  }), appendAlias, 'live-first DB adoption must keep the mounted append-position anchor')

  const dbFirst = chooseActiveAssistantDataKey({
    latched: null,
    mirroredMsg: { role: 'assistant', ts: 9 },
    mirrorIndex: 2,
    hasLivePayload: false,
    appendIndex: 12,
  })
  assert.equal(dbFirst, 'assistant-9')
  assert.equal(chooseActiveAssistantDataKey({
    latched: { key: dbFirst, mirrorKey: dbFirst },
    mirroredMsg: { role: 'assistant', ts: 9 },
    mirrorIndex: 2,
    hasLivePayload: true,
    appendIndex: 12,
  }), dbFirst, 'DB-first bridge must keep its durable anchor when live data wins')

  const released = chooseActiveAssistantDataKey({
    latched: { key: dbFirst, mirrorKey: dbFirst },
    mirroredMsg: null,
    mirrorIndex: -1,
    hasLivePayload: true,
    appendIndex: 12,
  })
  assert.equal(released, appendAlias)
  assert.notEqual(released, dbFirst,
    'an unrelated live answer must not duplicate the restored history row data-key')
})

test('recovered QA keeps one anchor from live row through authoritative persistence', () => {
  const transcript = [
    { role: 'assistant', ts: 10, blocks: [{ type: 'question' }] },
    { role: 'user', ts: 11, cid: 'hidden-answer', hidden: true },
  ]
  const liveKey = chooseActiveAssistantDataKey({
    latched: null,
    mirroredMsg: null,
    mirrorIndex: -1,
    hasLivePayload: true,
    appendIndex: 12,
  })
  const promoted = promoteAssistantStream(transcript, {
    items: [{ type: 'text', content: 'Recovered answer' }],
  })
  assert.equal(messageKey(promoted.at(-1), 12), liveKey,
    'the optimistic durable row takes over the live positional key')

  const authoritative = { ...promoted.at(-1), ts: 99 }
  assert.notEqual(messageKey(authoritative, 12), liveKey,
    'the server timestamp becomes the primary durable identity')
  assert.equal(assistantAnchorKey(12), liveKey,
    'the DOM alias still resolves the reader anchor after persistence')
})

test('text prefix does not hide a persisted tool block when stream lacks it', () => {
  const msg = {
    role: 'assistant',
    ts: 2,
    blocks: [
      { type: 'text', content: 'Checking' },
      { type: 'tool', tool: 'Bash', status: 'done', input: 'ls' },
    ],
  }
  assert.equal(assistantStreamCoversMessage(msg, [{ type: 'text', content: 'Checking' }]), false)
})

test('findTrailingAssistantPartialIndex returns only the latest visible assistant row', () => {
  assert.equal(findTrailingAssistantPartialIndex([
    { role: 'user', ts: 1 },
    { role: 'assistant', ts: 2 },
  ]), 1)
  assert.equal(findTrailingAssistantPartialIndex([
    { role: 'assistant', ts: 2 },
    { role: 'user', ts: 3 },
  ]), -1)
  assert.equal(findTrailingAssistantPartialIndex([
    { role: 'user', ts: 1 },
    { role: 'assistant', ts: 2 },
    { role: 'user', hidden: true, ts: 3 },
  ]), 1)
})

test('streamItemsHaveRenderableContent: empty/whitespace-only pre-steer partial is NOT renderable (card 166)', () => {
  // A steer landing after only an empty or whitespace token streamed must not
  // seal a stray empty assistant bubble before the steered user row.
  assert.equal(streamItemsHaveRenderableContent([]), false)
  assert.equal(streamItemsHaveRenderableContent([{ type: 'text', content: '' }]), false)
  assert.equal(streamItemsHaveRenderableContent([{ type: 'text', content: '   ' }]), false)
  assert.equal(streamItemsHaveRenderableContent([{ type: 'text', content: '\n' }]), false)
})

test('streamItemsHaveRenderableContent: a single REAL token is kept', () => {
  // Owner contract: a real "I " emitted before the steer is valid output —
  // keep it (placed before the steered user row), do not blanket-discard.
  assert.equal(streamItemsHaveRenderableContent([{ type: 'text', content: 'I ' }]), true)
  assert.equal(streamItemsHaveRenderableContent([{ type: 'text', content: 'I' }]), true)
})

test('streamItemsHaveRenderableContent: any non-text block is renderable', () => {
  assert.equal(
    streamItemsHaveRenderableContent([{ type: 'tool', tool: 'Bash', status: 'running' }]),
    true,
  )
  // Whitespace text + a real tool block is still renderable (the tool counts).
  assert.equal(
    streamItemsHaveRenderableContent([
      { type: 'text', content: ' ' },
      { type: 'tool', tool: 'Bash', status: 'done' },
    ]),
    true,
  )
})

test('a reply promoted at the end of its stream carries when its run ended', async () => {
  // The stream's final `done` names when the run ended; without it the
  // footer would read the reply's start until the chat is read again.
  const { commitAssistantPromotion } = await import('../activeAssistantSelection.js')
  const ended = Date.UTC(2026, 10, 14, 9, 30)
  let messages = [
    { role: 'user', ts: 1, content: 'hi' },
    { role: 'assistant', id: 'run', ts: 2, blocks: [{ type: 'text', content: 'partial' }] },
  ]
  commitAssistantPromotion({
    retiredItemsRef: { current: null },
    paintedItems: [],
    promotedItems: [{ type: 'text', content: 'final answer' }],
    assistantMessageId: 'run',
    runEndedTs: ended,
    followingMessages: [{ role: 'user', ts: 9, content: 'next' }],
    commitMessages: update => { messages = update(messages) },
  })
  assert.deepEqual(messages.map(message => [message.role, message.run_ended_ts]),
    [['user', undefined], ['assistant', ended], ['user', undefined]])
  assert.equal(messages[1].ts, 2, 'the row keeps its identity')
  const appended = promoteAssistantStream([{ role: 'user', ts: 1 }], {
    items: [{ type: 'text', content: 'hello' }], assistantMessageId: 'next', runEndedTs: ended,
  })
  assert.equal(appended[1].run_ended_ts, ended, 'a reply with no saved partial too')
  assert.equal(promoteAssistantStream([{ role: 'user', ts: 1 }], {
    items: [{ type: 'text', content: 'hello' }],
  })[1].run_ended_ts, undefined, 'an older server without the field leaves it unset')
})

test('a run cut by a message sent mid-run gets its end time on every one of its rows', () => {
  const rows = [
    { role: 'assistant', id: 'earlier', run_ended_ts: 1 },
    { role: 'assistant', id: 'run', blocks: [{ type: 'text', content: 'Looking.' }] },
    { role: 'user', ts: 5, steered: true },
  ]
  const promote = (messages, extra) => promoteAssistantStream(messages, {
    items: [{ type: 'text', content: 'Done.' }], assistantMessageId: 'run:assistant:1', ...extra,
  }).map(message => message.run_ended_ts)
  assert.deepEqual(promote(rows, { runEndedTs: 9 }), [1, 9, undefined, 9], 'appended')
  assert.deepEqual(promote([...rows, { role: 'assistant', id: 'run:assistant:1', blocks: [] }], { runEndedTs: 9 }),
    [1, 9, undefined, 9], 'over its saved partial')
  assert.deepEqual(promote(rows, {}), [1, undefined, undefined, undefined], 'not while the run goes on')
})
