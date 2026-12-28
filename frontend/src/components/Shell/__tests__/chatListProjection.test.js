import test from 'node:test'
import assert from 'node:assert/strict'
import {
  ownerInputChangeFromEvent,
  reconcileChatRenameGuards,
  withChatArchive,
  withChatListRowPatch,
  withChatOwnerActivity,
  withChatOwnerInput,
  withChatRename,
  withChatRunState,
  withRefreshedChatRows,
  withoutSettledLocalChatRuns,
} from '../chatListProjection.js'

const rows = [
  { id: 'a', title: 'A', activity_at: '2026-08-01T10:00:00Z', has_messages: false, running: false },
  { id: 'b', title: 'B', activity_at: '2026-08-01T11:00:00Z', has_messages: true, running: false },
]

test('exact list patches preserve every unrelated row identity', () => {
  const next = withChatListRowPatch(rows, 'a', { running: true })
  assert.notEqual(next, rows)
  assert.notEqual(next[0], rows[0])
  assert.equal(next[1], rows[1])
  assert.equal(withChatListRowPatch(next, 'a', { running: true }), next)
})

test('owner activity advances recency without a complete list refetch', () => {
  const next = withChatOwnerActivity(rows, 'a', '2026-08-01T12:00:00Z')
  assert.equal(next[0].has_messages, true)
  assert.equal(next[0].activity_at, '2026-08-01T12:00:00Z')
  assert.equal(
    withChatOwnerActivity(next, 'a', '2026-08-01T09:00:00Z'),
    next,
    'an older duplicate event is a referential no-op',
  )
})

test('run and rename events project only the committed fields they carry', () => {
  const running = withChatRunState(rows, 'a', true)
  assert.equal(running[0].running, true)
  assert.equal(running[0].has_messages, true)
  assert.equal(
    running[0].activity_at,
    rows[0].activity_at,
    'a run can be a self-resuming wait rather than a new owner interaction',
  )
  const renamed = withChatRename(running, 'a', {
    title: 'Current topic',
    updatedAt: '2026-08-01T12:30:00Z',
  })
  assert.equal(renamed[0].title, 'Current topic')
  assert.equal(renamed[0].updated_at, '2026-08-01T12:30:00Z')
})

test('a committed rename survives an older in-flight drawer snapshot', () => {
  const guards = new Map([['a', {
    title: 'Current topic',
    updatedAt: '2026-08-01T12:30:00Z',
  }]])
  const stale = reconcileChatRenameGuards([{
    id: 'a',
    title: 'First message preview',
    updated_at: '2026-08-01T12:00:00Z',
  }], guards)

  assert.equal(stale[0].title, 'Current topic')
  assert.equal(stale[0].updated_at, '2026-08-01T12:30:00Z')
  assert.equal(guards.has('a'), true, 'an older list read must not retire the guard')

  const confirmedRow = {
    id: 'a',
    title: 'Current topic',
    updated_at: '2026-08-01T12:30:00Z',
  }
  const confirmed = reconcileChatRenameGuards([confirmedRow], guards)
  assert.equal(confirmed[0], confirmedRow)
  assert.equal(guards.has('a'), false, 'matching server truth retires the guard')

  const supersededGuards = new Map([['a', {
    title: 'Current topic',
    updatedAt: '2026-08-01T12:30:00Z',
  }]])
  const newerRow = {
    id: 'a',
    title: 'Owner-chosen name',
    updated_at: '2026-08-01T12:31:00Z',
  }
  const newer = reconcileChatRenameGuards([newerRow], supersededGuards)
  assert.equal(newer[0], newerRow, 'a later rename must win over the old guard')
  assert.equal(supersededGuards.has('a'), false)
})

test('visible and owner-input turns survive temporarily false compact rows', () => {
  const local = new Set(['visible', 'question-held', 'secure-input-held'])
  const reconciled = withoutSettledLocalChatRuns(local, [
    { id: 'visible', running: false },
    { id: 'question-held', running: false, owner_input_kind: 'question' },
    { id: 'secure-input-held', running: false, pending_question_id: 'secure-1' },
  ], {
    acknowledgedIds: new Set(local),
    protectedIds: new Set(['visible']),
  })

  assert.equal(reconciled, local, 'protected local activity is a referential no-op')
})

test('an unacknowledged fresh start survives a temporarily false compact row', () => {
  const local = new Set(['fresh-send'])
  const reconciled = withoutSettledLocalChatRuns(local, [
    { id: 'fresh-send', running: false },
  ], {
    acknowledgedIds: new Set(),
  })

  assert.equal(reconciled, local)
})

test('fresh reconnect truth retires an acknowledged settled background marker', () => {
  const local = new Set(['settled', 'running', 'not-listed', 'uncertain'])
  const reconciled = withoutSettledLocalChatRuns(local, [
    { id: 'settled', running: false },
    { id: 'running', running: true },
    { id: 'uncertain' },
  ], {
    acknowledgedIds: new Set(['settled', 'running']),
  })

  assert.deepEqual([...reconciled], ['running', 'not-listed', 'uncertain'])
  assert.deepEqual([...local], ['settled', 'running', 'not-listed', 'uncertain'],
    'reconciliation must not mutate the previous React state')
  assert.equal(
    withoutSettledLocalChatRuns(reconciled, [
      { id: 'running', running: true },
    ], {
      acknowledgedIds: new Set(['running']),
    }),
    reconciled,
    'a no-op reconciliation preserves Set identity',
  )
})

test('owner-input events project kind while only questions update their durable id', () => {
  const waiting = withChatOwnerInput(rows, 'a', {
    kind: 'question',
    questionId: 'question-1',
  })
  assert.equal(waiting[0].owner_input_kind, 'question')
  assert.equal(waiting[0].pending_question_id, 'question-1')
  assert.equal(waiting[1], rows[1])

  const secure = withChatOwnerInput(waiting, 'a', { kind: 'secure_input' })
  assert.equal(secure[0].owner_input_kind, 'secure_input')
  assert.equal(secure[0].pending_question_id, 'question-1')

  const answered = withChatOwnerInput(waiting, 'a', {
    kind: null,
    questionId: null,
  })
  assert.equal(answered[0].owner_input_kind, null)
  assert.equal(answered[0].pending_question_id, null)
})

test('a settled question clears the row handoff that also marks it, not another waiting state', () => {
  const asked = [{
    id: 'a', owner_input_kind: 'question', pending_question_id: null,
    handoff: { kind: 'owner_input', reason: 'saved_card' },
  }]
  assert.deepEqual(withChatOwnerInput(asked, 'a', { kind: null })[0].handoff, { kind: 'none', reason: null })

  // A question still open beside a settled secure input keeps the chat waiting.
  const both = [{ ...asked[0], owner_input_kind: 'secure_input', pending_question_id: 'q' }]
  assert.equal(withChatOwnerInput(both, 'a', { kind: null })[0].handoff.kind, 'owner_input')

  // Waiting on the owner without a card of its own, as a blocked Wait does.
  const blockedWait = [{ ...asked[0], owner_input_kind: null }]
  assert.equal(withChatOwnerInput(blockedWait, 'a', { kind: null })[0].handoff.kind, 'owner_input')

  const resuming = [{ ...asked[0], handoff: { kind: 'automatic', reason: null } }]
  assert.equal(withChatOwnerInput(resuming, 'a', { kind: null })[0].handoff.kind, 'automatic')
})

test('owner-input events keep the question id only when they carry one', () => {
  assert.deepEqual(ownerInputChangeFromEvent({
    inputKind: 'secure_input',
  }), { kind: 'secure_input' })
  assert.deepEqual(ownerInputChangeFromEvent({
    inputKind: 'question',
    questionId: 'question-1',
  }), { kind: 'question', questionId: 'question-1' })
  assert.deepEqual(ownerInputChangeFromEvent({
    questionId: null,
  }), { kind: null, questionId: null })
})

test('a scoped row refresh replaces, adds, and drops only the requested chats', () => {
  const rows = [
    { id: 'kept', title: 'untouched' },
    { id: 'run', title: 'old', running: false },
    { id: 'gone', title: 'deleted elsewhere' },
  ]
  const next = withRefreshedChatRows(
    rows,
    ['run', 'gone', 'fresh'],
    [
      { id: 'run', title: 'old', running: true },
      { id: 'fresh', title: 'created server-side' },
      { id: 'kept', title: 'must not be applied: not requested' },
    ],
  )
  assert.deepEqual(next, [
    { id: 'kept', title: 'untouched' },
    { id: 'run', title: 'old', running: true },
    { id: 'fresh', title: 'created server-side' },
  ])
  assert.equal(next[0], rows[0])
})

test('generic activity cannot restore an archived chat without accepted owner input', () => {
  const archived = [{ ...rows[1], archived_at: '2026-09-28T08:00:00' }]
  const next = withChatOwnerActivity(archived, 'b', '2026-09-29T10:00:00Z')
  assert.equal(next[0].archived_at, archived[0].archived_at)
  assert.equal(next[0].activity_at, '2026-09-29T10:00:00Z')
})

test('archive projection applies committed archive and pin stamps in place', () => {
  const pinned = [rows[0], { ...rows[1], pinned_at: '2026-09-01T08:00:00' }]
  const archived = withChatArchive(pinned, 'b', {
    archivedAt: '2026-09-29T08:00:00', pinnedAt: null,
  })
  assert.equal(archived[0], pinned[0])
  assert.equal(archived[1].archived_at, '2026-09-29T08:00:00')
  assert.equal(archived[1].pinned_at, null)

  const restored = withChatArchive(archived, 'b', { archivedAt: null, pinnedAt: null })
  assert.equal(restored[1].archived_at, null)
})
