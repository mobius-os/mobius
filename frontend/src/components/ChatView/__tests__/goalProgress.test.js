import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { advanceChatRunSignal, chatRunSignalDelta, EMPTY_CHAT_RUN_SIGNAL } from '../../../lib/chatRunSignal.js'
import { runtimeReadMergesQueue } from '../embeddedSystemStream.js'
import { chatDetailCacheValue, shouldRefetchTranscriptForRuntime } from '../../../lib/chatDetailCache.js'
import { chatPath } from '../../../api/client.js'
import {
  canResumeGoal, goalStatusLabel, compactGoalObjective, draftGoalObjective,
  goalMessageObjectiveFromText, goalPresentationFromRuntime, goalTaskDisplayStatus,
  normalizeGoalPresentation, progressRailViewModel, visibleGoalTasks,
} from '../goalProgress.js'
import { runtimeTranscriptReconcile } from '../chatRuntimeState.js'
const chatView = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
const streamConnection = readFileSync(new URL('../useStreamConnection.js', import.meta.url), 'utf8')
const progressRail = readFileSync(new URL('../ProgressRail.jsx', import.meta.url), 'utf8')
const goalPlanDetails = readFileSync(new URL('../GoalPlanDetails.jsx', import.meta.url), 'utf8')
const chatCss = readFileSync(new URL('../ChatView.css', import.meta.url), 'utf8')
const shellSource = readFileSync(new URL('../../Shell/Shell.jsx', import.meta.url), 'utf8')

const plan = {
  root_run_id: 'run-a', goal_id: 'goal-a', revision: 1,
  summary: { completed: 1, total: 2 },
  tasks: [{ id: 'verify', title: 'Verify the release', status: 'running' }],
  delegations: [],
}
const goal = {
  id: 'goal-a', revision: 1, objective: 'Ship the release', status: 'active',
  resumable: false, handoff: { kind: 'automatic', reason: 'helpers' }, plan,
}

test('message and composer formatting survives without lifecycle inference', () => {
  assert.equal(goalMessageObjectiveFromText('/goal Ship\nthen verify'), 'Ship\nthen verify')
  assert.equal(goalMessageObjectiveFromText('please /goal later'), '')
  assert.equal(goalMessageObjectiveFromText('/goal clear'), '')
  assert.equal(compactGoalObjective(' Ship\nthen verify '), 'Ship then verify')
  assert.doesNotMatch(chatView, /latestGoalObjective|goalPresentationAtRunStart|setGoalAtRunStart|active_goal_objective|activeGoalObjective:/)
})

test('runtime is authoritative including explicit clear and ordinary absence', () => {
  assert.deepEqual(goalPresentationFromRuntime({ running: false, goal }), goal)
  assert.equal(goalPresentationFromRuntime({ goal: null }), null)
  assert.equal(goalPresentationFromRuntime({ running: true, active_goal_objective: 'obsolete' }), null)
  assert.doesNotMatch(chatView, /goal_activated|goal_plan_updated|goal_cleared|activeGoalPlan|newestGoalPlan|planForGoal|\/goal-plan/)
})

test('claim follow presentation preserves its exact work and source', () => {
  const dependency = { id: 'dep', condition: 'Host repair', source_chat_title: 'Watch platform update', automatic: true }
  assert.deepEqual(goalPresentationFromRuntime({ goal: { ...goal, dependencies: [dependency] } }).dependencies, [dependency])
})

test('same Goal reattachment keeps its plan and disclosure identity until a new snapshot arrives', () => {
  const before = goalPresentationFromRuntime({ goal })
  const after = goalPresentationFromRuntime({ goal: { ...goal, revision: 2 } })
  assert.equal(after.plan, before.plan)
  assert.equal(after.id, before.id)
  assert.deepEqual(progressRailViewModel(after, []), progressRailViewModel(before, []))
})

test('Goal A cannot lend its plan to Goal B even within the same execution root', () => {
  const bPlan = { ...plan, goal_id: 'goal-b', tasks: [{ id: 'next', title: 'New work', status: 'running' }] }
  const b = goalPresentationFromRuntime({ goal: { ...goal, id: 'goal-b', plan: bPlan } })
  assert.equal(b.plan, bPlan)
  assert.doesNotMatch(progressRailViewModel(b, [])[0].label, /Verify the release/)
  assert.match(progressRailViewModel(b, [])[0].label, /New work/)
  assert.equal(goalPresentationFromRuntime({ goal: { ...goal, id: 'goal-b', plan: null } }).plan, null)
})

test('required owner holds and recovery remain actionable, automatic and question ownership do not', () => {
  for (const kind of ['owner_hold', 'recovery', 'none']) {
    const held = { ...goal, status: 'paused', resumable: true, handoff: { kind } }
    assert.equal(canResumeGoal(held), true)
    assert.equal(goalStatusLabel(held), 'Interrupted')
    for (const conflict of [{ turnActive: true }, { hasPendingQuestion: true }, { chatHandoff: 'automatic' }]) {
      assert.equal(canResumeGoal(held, conflict), false)
    }
  }
  for (const kind of ['automatic', 'owner_input']) {
    assert.equal(canResumeGoal({ ...goal, status: 'paused', handoff: { kind } }), false)
  }
})

test('retained pause labels preserve owner, agent, and interruption provenance', () => {
  for (const [pause_reason, label] of [
    ['owner', 'Paused by you'], ['agent', 'Paused by agent'],
    ['unknown', 'Interrupted'], ['deferred', 'On hold'],
  ]) {
    assert.equal(goalStatusLabel({ ...goal, status: 'paused', pause_reason }), label)
  }
})

test('the deepest running plan nodes replace coordinating parents', () => {
  const plan = {
    tasks: [
      { id: 'root', title: 'Coordinate', status: 'running' },
      { id: 'branch', parent_id: 'root', title: 'Inspect branch', status: 'running' },
      { id: 'leaf', parent_id: 'branch', title: 'Verify leaf', status: 'running' },
      { id: 'parallel', parent_id: 'root', title: 'Check parallel path', status: 'running' },
    ],
  }
  assert.deepEqual(
    visibleGoalTasks(plan).map(task => task.id),
    ['leaf', 'parallel'],
  )
})

test('malformed parent cycles cannot hang current-work selection', () => {
  const plan = {
    tasks: [
      { id: 'a', parent_id: 'b', title: 'A', status: 'running' },
      { id: 'b', parent_id: 'a', title: 'B', status: 'running' },
    ],
  }
  assert.deepEqual(visibleGoalTasks(plan), [])
})

test('malformed delegation cycles cannot recurse forever', () => {
  const a = { id: 'a', task_key: 'a', status: 'running', children: [] }
  const b = { id: 'b', task_key: 'b', status: 'running', children: [a] }
  a.children = [b]
  assert.deepEqual(
    visibleGoalTasks({ delegations: [a] }).map(task => task.id),
    [],
  )
})

test('a working helper outranks a stale completed task presentation', () => {
  const task = { id: 'audit', status: 'completed' }
  assert.equal(goalTaskDisplayStatus(task, [{ status: 'running' }]), 'running')
  assert.equal(goalTaskDisplayStatus(task, [{ status: 'paused' }]), 'running')
  assert.equal(goalTaskDisplayStatus(task, [{ status: 'completed' }]), 'completed')
  assert.equal(goalTaskDisplayStatus(task), 'completed')
})

test('a failed helper does not repaint a task another helper redid', () => {
  const task = { id: 'review', status: 'completed' }
  assert.equal(
    goalTaskDisplayStatus(task, [{ status: 'needs_review' }, { status: 'completed' }]),
    'completed',
  )
})

test('ChatView retains settled goals independently of transport liveness', () => {
  const runtimePoll = chatView.match(
    /const refreshRuntimeState = useCallback[\s\S]*?const reconcileRuntimeState/,
  )?.[0] || ''
  assert.doesNotMatch(
    runtimePoll,
    /setTurnRunning|setActiveGoalState/,
    'one server snapshot must not publish through independent field setters',
  )
  assert.equal(
    runtimePoll.match(/updateChatRuntimeCache\(/g)?.length,
    1,
    'one server snapshot should publish one complete runtime cache patch',
  )
  assert.doesNotMatch(
    chatView,
    /if \(!turnActive\)[\s\S]{0,100}setActiveGoalState\(''\)/,
    'a transient loss of browser liveness must not retire a durable goal',
  )
  assert.doesNotMatch(
    chatView,
    /setGoalState\(\{ \.\.\.endingGoal, status: 'completed' \}\)/,
    'a physical stream ending must not claim Goal completion before server confirmation',
  )
  assert.match(
    chatView,
    /if \(!handlingStopRef\.current\s*&& \(endingGoal \|\| pendingQueue\.pendingMessagesRef\.current\.length > 0\)\) \{\s*fetchMessages\(\{ force: true, authoritative: true \}\)/,
    'the existing authoritative refresh owns completed versus paused Goal status, except while a Stop runs: it pauses the Goal itself',
  )
  assert.match(
    chatView,
    /disconnect\(\{ clearStreaming: true \}\)\s*promoteStreamToMessages\(\)\s*setTurnPhase\('idle'\)[\s\S]{0,700}status: 'paused'/,
    'a confirmed Stop must preserve the goal as paused',
  )
  assert.match(
    chatView,
    /onConnectionLost: \(\) => \{[\s\S]{0,500}promoteStreamToMessages\(\{ keepTurnOpen: true \}\)/,
    'connection loss may preserve partial output without ending the run',
  )
  assert.match(
    streamConnection,
    /onConnectionLostRef\.current\?\.\(\)[\s\S]{0,100}refreshThenSettleCatchUp\(\{ force: true \}\)/,
    'retry exhaustion must use the non-terminal handoff before reconciliation',
  )
  assert.match(
    chatView,
    /const visibleGoalObjective = activeGoalObjective/,
    'goal visibility must follow goal ownership rather than a transport flag',
  )
  assert.match(
    chatView,
    /goal: normalized/,
    'the existing chat cache should retain a goal across chat switches and steers',
  )
  assert.match(
    chatView,
    /goalPresentationFromRuntime\(runtime\)/,
    'a cold chat read should restore the durable Goal presentation',
  )
  assert.match(
    chatView,
    /<ProgressRail\s+items=\{progressRail\}/,
    'the goal should render through the shared progress rail',
  )
  assert.doesNotMatch(
    chatView,
    /<ProgressRail[\s\S]{0,160}\skey=/,
    'late plan data must not remount the rail and replay its entrance animation',
  )
  assert.match(progressRail, /if \(detailsFor !== resetKey\) \{[^}]*setDetailsKey\(null\)/, 'another Goal starts with its plan closed')
  assert.match(
    chatView,
    /const ariaStatus = currentChatAnnouncement\(/,
    'screen readers should receive current work status rather than a retained terminal Goal',
  )
  assert.match(progressRail, /chat__progress-rail/)
  assert.match(progressRail, /aria-expanded=\{expanded\}/)
  assert.doesNotMatch(progressRail, /chat__progress-step-action/)
  assert.doesNotMatch(progressRail, /expandedActionLabel/)
  assert.doesNotMatch(progressRail, /ResizeObserver|scrollWidth|clientWidth/)
  assert.doesNotMatch(
    chatCss,
    /\.chat__progress-step--button:hover/,
    'the Goal header should toggle without a selected-looking hover fill',
  )
  assert.match(progressRail, /aria-label=\{`\$\{expanded \? 'Collapse' : 'Expand'\}/)
  assert.match(
    chatCss,
    /\.chat__foot \.chat__progress-step--toggle[\s\S]*?\{ pointer-events: auto; \}/,
    'an expandable step must opt back into pointer input inside the transparent footer',
  )
  assert.match(
    chatCss,
    /\.chat__foot \.chat__progress-step--toggle,[\s\S]*?\.chat__foot \.chat__progress-action,[\s\S]*?\.chat__foot \.chat__row-dismiss,[\s\S]*?\{ pointer-events: auto; \}/,
    'the Goal action siblings must opt back into pointer input with the expandable step',
  )
  assert.doesNotMatch(progressRail, /goal|build/i,
    'the shared rail should not encode one producer’s domain')
  assert.match(
    goalPlanDetails,
    /className="chat__goal-branch" role="listitem"[\s\S]*?role="list"/,
    'expanded Goal hierarchy should expose nested list semantics',
  )
  assert.match(
    goalPlanDetails,
    /helpersByTask\.set\(node\.plan_task/,
    'helpers nest under the plan task they recorded at start, not a name match',
  )
  assert.match(
    goalPlanDetails,
    /status=\{goalTaskDisplayStatus\(task, helpers\)\}/,
    'a task\'s working helpers should own the row presentation state',
  )
})

test('draftGoalObjective keeps the goal visual open while typing the objective', () => {
  // Requires the whitespace that dismisses the slash menu, so the chip takes
  // over exactly as the picker closes — a bare `/goal` still belongs to it.
  assert.equal(draftGoalObjective('/goal'), null)
  assert.equal(draftGoalObjective('/goalise the plan'), null)
  // The space-only draft arms the chip with no objective yet.
  assert.equal(draftGoalObjective('/goal '), '')
  assert.equal(draftGoalObjective('/goal Ship the review'), 'Ship the review')
  assert.equal(
    draftGoalObjective('/goal   Build the first slice\nthen verify'),
    'Build the first slice then verify',
  )
  // A leading-newline draft still counts (backend tolerates leading newlines).
  assert.equal(draftGoalObjective('\n/goal Ship it'), 'Ship it')
  // Not a goal command → no chip.
  assert.equal(draftGoalObjective('please /goal later'), null)
  assert.equal(draftGoalObjective(' /goal indented is prose'), null)
  assert.equal(draftGoalObjective('/data/apps/x'), null)
  // `/goal clear` is a control phrase, not a new objective.
  assert.equal(draftGoalObjective('/goal clear'), null)
  assert.equal(draftGoalObjective('/goal  clear'), null)
  // A near-miss like "clearance" is still a real objective.
  assert.equal(draftGoalObjective('/goal clearance sale'), 'clearance sale')
  assert.equal(draftGoalObjective(null), null)
})

test('the goal rail confirms and clears directly, sourced domain-neutrally', () => {
  assert.match(
    chatView,
    /handleClearGoal\s*=\s*useCallback\(async \(item\)[\s\S]*?apiFetch\(`\$\{chatPath\(chatId\)\}\/goal`[\s\S]*?method:\s*'DELETE'[\s\S]*?goal_id:\s*goalId/,
    'the confirmed clear must call the exact-id lifecycle route directly',
  )
  assert.doesNotMatch(
    chatView,
    /doSend\('\/goal clear'/,
    'the Goal rail must never fabricate a /goal clear chat message',
  )
  assert.match(chatView, /clearable:\s*!!goalPresentation\?\.id/,
    'only an identified durable Goal may expose clearing')
  assert.match(chatView, /onClearItem=\{handleClearGoal\}/,
    'ChatView must wire the clear handler into the rail')
  // The rail itself stays domain-neutral: the label text comes from item data.
  // Clearing uses the shared two-tap × (RowDismissButton, useTwoTapConfirm):
  // the first tap arms it, only a second tap within its window clears.
  assert.match(progressRail, /<RowDismissButton[\s\S]*?resetKey=\{item\.clearConfirmationKey\}[\s\S]*?onConfirm=\{\(\) => onClear\(item\)\}/,
    'the rail must render the clear × through the shared two-tap control')
  assert.doesNotMatch(progressRail, /setClearConfirmed|chat__progress-clear/,
    'the rail keeps no second two-tap of its own')
  assert.match(progressRail, /item\.clearConfirmLabel \|\| 'Confirm clear'/,
    'the confirmation label must be item-supplied with a neutral fallback')
  assert.match(
    chatView,
    /resume: handleResumeGoal, state: goalResumeState[\s\S]{0,200}goalId: goalPresentation\?\.id,[\s\S]{0,100}goalRevision: goalPresentation\?\.revision/,
    'Goal Resume targets its exact revision through the acknowledged lifecycle action',
  )
  assert.match(chatView, /item\?\.actionKind === 'resume-goal'[\s\S]*?handleResumeGoal\(\)/,
    'the familiar Goal rail routes continuation to the exact Goal Resume owner')
  assert.match(chatView, /\.\.\.\(continuationHandoff \? \{[\s\S]*?actionKind: 'resume-goal'/,
    'saved questions, recovery and live-work guards still own action availability')
  assert.doesNotMatch(chatView, /<GoalHandoff|RetainedGoalContext/,
    'no duplicate continuation card or terminal mutation context remains')
  assert.match(chatView, /actionKind: 'owner-question'[\s\S]*?actionLabel: 'View question'/,
    'an owner-required Goal should expose the existing question surface')
  assert.match(chatView, /revealPendingQuestion\(pendingQuestionEl\)/,
    'the Goal question action must reveal the real pending question card')
  assert.match(chatView, /const ariaStatus = currentChatAnnouncement\(/,
    'screen readers use the shared current-responsibility projection, tested for saved-card precedence')
  assert.match(chatView, /onActionItem=\{handleGoalRailAction\}/,
    'the rail must route the owner-question action through its owner')
  assert.match(progressRail, /className="chat__progress-action"/,
    'the shared rail must render item-supplied actions without encoding Goal semantics')
  assert.match(progressRail, /item\.actionIcon \|\| item\.actionLabel/,
    'an accessible action label may render as a compact supplied icon')
  assert.match(
    chatCss,
    /\.chat__progress-action\s*\{[\s\S]*?color: var\(--muted\)/,
    'the Goal question action should stay visually neutral',
  )
  assert.match(
    chatCss,
    /\.chat__progress-step--completed\s*\{\s*color: var\(--muted\)/,
    'completed Goal status should stay visually neutral',
  )
  assert.match(chatCss, /\n\.chat__progress-step \{[^}]*font-weight: 600;/,
    'every milestone shares one weight, so a label keeps its width when it becomes current')
  assert.doesNotMatch(chatCss, /\.chat__progress-step--(current|completed)\s*\{[^}]*font-weight/)
  assert.match(chatCss, /\n\.chat__progress-step--button \{[^}]*font: inherit;[^}]*font-weight: 600;/,
    'a milestone rendered as one button keeps the shared weight after its font reset')
  assert.doesNotMatch(progressRail, /chat__progress-toggle-mark/,
    'the whole goal label should expand naturally without a disclosure arrow')
})

test('a /goal draft renders the composer goal chip', () => {
  assert.match(chatView, /const draftGoal = draftGoalObjective\(input\)/,
    'ChatView must derive the draft objective from the live composer text')
  assert.match(chatView, /draftGoal !== null && <GoalDraftChip objective=\{draftGoal\} \/>/,
    'the draft chip must render only for an actual /goal draft')
  assert.match(chatCss, /\.chat__goal-draft\s*\{/,
    'the draft chip needs its frosted-card styling')
  assert.match(chatCss, /\.chat__row-dismiss\s*\{/,
    'the clear X needs its button styling')
})

// Exercise the mounted view's actual signal-drain callback with its I/O owners stubbed.
function invalidationHarness({ running = false, shared = false } = {}) {
  const callback = chatView.match(/const reconcileExternalActivity = useCallback\((async \(\) => \{[\s\S]*?\n  \}), \[/)[1]
  const state = {
    hiddenRef: { current: false }, activationSettledRef: { current: true },
    processedExternalSignalRef: { current: EMPTY_CHAT_RUN_SIGNAL },
    externalSignalRef: { current: EMPTY_CHAT_RUN_SIGNAL },
    externalReconcileInFlightRef: { current: false }, externalClaimedRunRef: { current: false },
    turnPhaseRef: { current: running ? 'running' : 'idle' }, isStreamingRef: { current: running },
    setTurnRunning: running => state.turnLearned?.(running),
    connectToStream: () => {}, hasUnloadedNewerRef: { current: false }, onExternalRunEventRef: { current: null },
    embedded: false, setEmbeddedRunActive: () => {}, shouldAttachRunningStream: () => false,
    retireReads: () => retire(),
    turnActiveNow: () => state.turnPhaseRef.current !== 'idle' || state.isStreamingRef.current,
    localStartRequestRef: { current: null }, fetchGenRef: { current: 0 }, transcriptReadRef: { current: null }, chatId: 'owner',
    handlingStopRef: { current: false }, sharedQueueRef: { current: shared },
    chatRunSignalDelta, invalidateSharedRuntimeRead: () => {},
    readRuntime: async () => {}, readDetail: async () => {},
    refreshRuntimeState: (...args) => state.readRuntime(...args),
    reconcileRuntimeState: (...args) => state.readRuntime(...args),
    fetchMessages: (...args) => state.readDetail(...args),
  }
  const retireReads = chatView.match(/const retireReads = useCallback\((\(\) => \{[\s\S]*?\n  \}), \[/)[1]
  const retire = new Function('state', `const { transcriptReadRef, fetchGenRef, invalidateSharedRuntimeRead, chatId } = state; return ${retireReads}`)(state)
  const drain = new Function('state', `const { ${Object.keys(state).join(', ')} } = state; return ${callback}`)(state)
  const handler = shellSource.split("} else if (ev.type === 'chat_wait_changed') {")[1]
    .split("} else if (ev.type === 'chat_run_started')")[0]
  const route = new Function('ev', 'markChatRunReconcile', 'refreshChatRows', handler)
  return { state, drain, invalidate(event = { type: 'chat_wait_changed', chat_id: 'owner', source: 'goal' }) {
    route(event, chatId => {
      if (chatId === state.chatId) {
        state.externalSignalRef.current = advanceChatRunSignal(state.externalSignalRef.current, 'chat_run_reconcile')
      }
    }, () => {})
  } }
}

test('idle invalidation reads runtime and its embedded plan without a turn or revision change', async () => {
  const owner = invalidationHarness()
  let snapshot = { running: false, goal: structuredClone(goal) }
  let displayed = goalPresentationFromRuntime(snapshot)
  let runtimeReads = 0
  let detailReads = 0
  owner.state.readRuntime = async () => { runtimeReads++; displayed = goalPresentationFromRuntime(snapshot) }
  owner.state.readDetail = async () => { detailReads++ }
  snapshot.goal.plan.summary.completed = 2
  snapshot.goal.plan.tasks[0].status = 'completed'
  owner.invalidate()
  await owner.drain()
  assert.equal(runtimeReads, 1)
  assert.equal(detailReads, 1)
  assert.equal(owner.state.fetchGenRef.current, 1, 'pre-invalidation reads are fenced out')
  assert.equal(displayed.plan.summary.completed, 2)
  assert.equal(displayed.plan.tasks[0].status, 'completed')
})

test('idle invalidation re-downloads the transcript only when the runtime read could not prove it current', async () => {
  // Every reconnect and wait/Goal change signals each visible chat. The
  // runtime read owns the durable-version check (and its own detail reread
  // when that version moved); only its proof lets the drain skip the page.
  const owner = invalidationHarness()
  let detailReads = 0
  owner.state.readDetail = async () => { detailReads++ }
  const drainWith = async runtime => {
    owner.state.readRuntime = async () => runtime
    owner.invalidate()
    await owner.drain()
  }
  await drainWith({ running: false, transcriptCurrent: true })
  assert.equal(detailReads, 0, 'a proven-current transcript is not fetched again')
  await drainWith({ running: false, transcriptCurrent: false })
  assert.equal(detailReads, 1, 'an adopted read without proof still falls back')
  await drainWith(null)
  assert.equal(detailReads, 2, 'a failed, superseded, or unadopted read still falls back')
})

test('an invalidation that retires a transcript read in flight issues that read again, even mid-reply', async () => {
  // After a restart the stream asks for the transcript (the reply it left
  // behind exists only there); the reconnect's invalidation retires that read
  // and, while a reply streams, would otherwise skip the detail page.
  const owner = invalidationHarness({ running: true })
  const reads = []
  owner.state.readDetail = async ({ isCurrent, ...options }) => { reads.push(options) }
  owner.state.readRuntime = async () => ({ running: true, transcriptCurrent: false })
  const options = { force: true, authoritative: true }
  owner.state.transcriptReadRef.current = { gen: owner.state.fetchGenRef.current, options }
  owner.invalidate()
  await owner.drain()
  assert.deepEqual(reads, [options], 'the retired read runs again with its own options')
  owner.state.transcriptReadRef.current = null
  owner.invalidate()
  await owner.drain()
  assert.equal(reads.length, 1, 'with nothing retired, a streaming chat still skips the page')
})

test('in a shared chat an invalidation mid-reply reads the page, for a row a guest’s agent added', async () => {
  const owner = invalidationHarness({ running: true, shared: true })
  const reads = []
  owner.state.readDetail = async ({ isCurrent, ...options }) => { reads.push(options) }
  owner.state.readRuntime = async () => ({ running: true, transcriptCurrent: false })
  owner.invalidate()
  await owner.drain()
  assert.deepEqual(reads, [{ force: true }], 'and not as the authority over the reply being drawn')
})

test('news that a turn started or ended retires every read sent before it', async () => {
  for (const [event, snapshot, expected] of [
    ['chat_run_started', { running: true }, [true]],
    ['chat_run_finished', { running: false }, ['read', false]],
    ['chat_run_finished', null, ['read', false]],
  ]) {
    const owner = invalidationHarness({ running: event === 'chat_run_finished' })
    const steps = [], reads = []
    owner.state.isStreamingRef.current = false
    owner.state.externalClaimedRunRef.current = event === 'chat_run_finished'
    owner.state.turnLearned = value => steps.push(value)
    const retired = owner.state.transcriptReadRef.current = { gen: 0, options: { force: true, terminal204: true } }
    owner.state.readDetail = async ({ isCurrent, ...options }) => {
      reads.push([owner.state.fetchGenRef.current, options])
      if (event === 'chat_run_finished') steps.push('read')
      return snapshot
    }
    owner.state.externalSignalRef.current = advanceChatRunSignal(owner.state.externalSignalRef.current, event)
    await owner.drain()
    assert.equal(await retired.replacement, snapshot, 'whoever waited for it gets the new answer')
    assert.deepEqual(steps, expected, 'a turn ends with what it left, never before the read that brings it')
    assert.deepEqual(reads, [[1, { force: true, terminal204: true, authoritative: true }]],
      'the read it replaces is issued again, newer than the news')
  }
})

test('a read overtaken by newer news shows nothing, and no news is lost with it', async () => {
  const running = { running: true }, idle = { running: false }
  // [first news, news arriving during its read, answers, phases learned]
  for (const [first, second, answers, expected] of [
    ['chat_run_finished', 'chat_run_started', [idle, running], ['running']],
    ['chat_run_finished', 'chat_run_reconcile', [idle, null], ['running', 'idle']],
    ['chat_run_started', 'chat_run_finished', [running, idle], ['running', 'idle']],
    ['chat_run_started', 'chat_run_reconcile', [running, running], ['running', 'running']],
  ]) {
    const wasRunning = first === 'chat_run_finished'
    const owner = invalidationHarness({ running: wasRunning })
    const phases = wasRunning ? ['running'] : []
    const signal = event => {
      owner.state.externalSignalRef.current = advanceChatRunSignal(owner.state.externalSignalRef.current, event)
    }
    const learn = value => {
      owner.state.turnPhaseRef.current = value ? 'running' : 'idle'
      phases.push(owner.state.turnPhaseRef.current)
    }
    owner.state.isStreamingRef.current = false
    owner.state.externalClaimedRunRef.current = wasRunning
    owner.state.turnLearned = learn
    const retired = owner.state.transcriptReadRef.current = { gen: 0, options: { force: true } }
    let reads = 0
    owner.state.readDetail = async ({ isCurrent }) => {
      const answer = answers[reads++]
      owner.state.transcriptReadRef.current = null
      if (reads === 1) signal(second)
      if (!isCurrent()) return undefined
      if (answer && answer.running !== (owner.state.turnPhaseRef.current === 'running')) learn(answer.running)
      return answer
    }
    signal(first)
    await owner.drain()
    assert.equal(reads, 2, `${first}, ${second}: the overtaken read is made again`)
    assert.equal(await retired.replacement, answers[1], 'whoever waited is answered by the read that counts')
    const shown = phases.filter((phase, i) => phase !== phases[i - 1])
    assert.deepEqual(shown, [...new Set(expected)], `${first}, ${second}`)
  }
})

// Runs the real refreshRuntimeState against a fake server, so the drain sees
// the same transcript proof the mounted chat would.
function runtimeRefreshHarness(owner, server, overrides = {}) {
  const callback = chatView.match(/const refreshRuntimeState = useCallback\((async \(\{ shared = false \} = \{\}\) => \{[\s\S]*?\n  \}), \[/)[1]
  const noop = () => {}
  const harness = { cache: chatDetailCacheValue(server.detail()), detailReads: 0 }
  const scope = {
    provisionalNewChatRef: { current: false }, chatIdStaleRef: { current: false },
    activationSettledRef: { current: true }, resumeRequestRef: { current: null },
    handlingStopRef: { current: false }, messagesRef: { current: [] },
    parkedQuestionHydrationRef: { current: null }, fetchGenRef: owner.state.fetchGenRef,
    localStartRequestRef: owner.state.localStartRequestRef, isStreamingRef: owner.state.isStreamingRef,
    turnPhaseRef: owner.state.turnPhaseRef, chatId: owner.state.chatId, CHAT_FETCH_TIMEOUT_MS: 1,
    apiFetch: async () => ({ json: async () => server.runtime() }), jsonOrThrow: res => res.json(), chatPath,
    sharedRuntimeRead: (_chatId, read) => read(), inspectRuntimeSnapshot: () => ({ adopt: true, settled: null }),
    shouldAdoptRuntimeAssistantOwner: () => false, shouldRecoverSettledRuntime: () => false,
    shouldRetireSettledRunMarker: () => false, shouldRefetchTranscriptForRuntime,
    liveStreamAssistantOwner: () => null,
    queryClient: { getQueryData: () => harness.cache }, chatMessagesQueryKey: chatId => ['chat', chatId],
    goalPresentationFromRuntime, normalizeBackgroundHelpers: value => value,
    hasPendingQuestionMessage: () => true, pendingQueue: { hydrate: noop },
    runtimeReadMergesQueue, sharedQueueRef: { current: false },
    fetchMessages: (...args) => owner.state.fetchMessages(...args),
    commitRuntimeSnapshot: noop, updateChatRuntimeCache: noop, onRuntimeSettledIdle: noop,
    setActiveAssistantMessageId: noop, setRecoveryRunId: noop, setContinuationWait: noop,
    setTurnPhase: noop, setGoalPresentationLocalState: noop,
    setLiveQuestionId: noop, applyOwnerProjection: noop, ownerRequestsOf: () => [], setArmedWaits: noop, setServerHandoff: noop,
    setChatCompacting: noop, setBackgroundHelpers: noop,
    runtimeTranscriptReconcile, hasUnloadedNewerRef: { current: false },
    latestDeferredRef: { current: false },
    ...overrides,
  }
  harness.scope = scope
  harness.refreshRuntimeState = new Function(...Object.keys(scope), `return ${callback}`)(...Object.values(scope))
  owner.state.readRuntime = harness.refreshRuntimeState
  owner.state.readDetail = async () => {
    harness.detailReads++
    // fetchMessages commits a composite page, which drops the version proof.
    harness.cache = { ...chatDetailCacheValue(server.detail()), updated_at: null }
    return { running: false }
  }
  return harness
}

test('an idle Wait cancelled with an unchanged transcript still refreshes its card', async () => {
  const owner = invalidationHarness()
  const server = {
    lifecycleKey: 'armed', waitSummaries: [],
    detail() {
      return {
        ...this.runtime(), offset: 0, total: 1,
        messages: [{ role: 'assistant', id: 'answer', content: 'Waiting on CI.',
          ...(this.waitSummaries.length ? { wait_summaries: this.waitSummaries } : {}) }],
      }
    },
    runtime() {
      return { running: false, updated_at: '2026-11-04T10:00:00',
        lifecycle_projection_key: this.lifecycleKey, pending_messages: [] }
    },
  }
  const harness = runtimeRefreshHarness(owner, server)
  assert.equal((await harness.refreshRuntimeState())?.transcriptCurrent, true)
  owner.state.isStreamingRef.current = true
  assert.equal((await harness.refreshRuntimeState())?.transcriptCurrent, false,
    'a locally owned stream proves nothing about the durable page')
  owner.state.isStreamingRef.current = false

  // A reconnect signals every visible chat; nothing changed for this one.
  owner.state.externalSignalRef.current = advanceChatRunSignal(owner.state.externalSignalRef.current, 'chat_run_reconcile')
  await owner.drain()
  assert.equal(harness.detailReads, 0, 'a proven-current page is not downloaded again')

  // POST /api/chat-waits/{id}/cancel leaves Chat.updated_at alone.
  server.lifecycleKey = 'cancelled'
  server.waitSummaries = [{ id: 'ci-wait', status: 'cancelled' }]
  owner.invalidate()
  await owner.drain()
  assert.equal(harness.detailReads, 1, 'the runtime proof reads the page once, and the drain trusts it')
  assert.deepEqual(harness.cache.messages[0].wait_summaries, [{ id: 'ci-wait', status: 'cancelled' }])
})

test('a window detached from the latest message settles a run that finished unseen without reading the transcript', async () => {
  const owner = invalidationHarness({ running: true })
  owner.state.isStreamingRef.current = false
  const server = {
    running: true, updatedAt: '2026-11-04T10:00:00',
    detail() {
      return { ...this.runtime(), offset: 0, total: 1,
        messages: [{ role: 'assistant', id: 'answer', content: 'Working.' }] }
    },
    runtime() {
      return { running: this.running, updated_at: this.updatedAt, run_id: 'run-1',
        pending_messages: [] }
    },
  }
  const calls = { phases: [], hydrated: 0, transcriptReads: 0 }
  const latestDeferredRef = { current: false }
  const harness = runtimeRefreshHarness(owner, server, {
    hasUnloadedNewerRef: { current: true },
    latestDeferredRef,
    setTurnPhase: value => calls.phases.push(value),
    pendingQueue: { hydrate: () => { calls.hydrated++ } },
    // ChatView's fetchMessages defers every read while the window is detached.
    fetchMessages: async () => {
      calls.transcriptReads++
      latestDeferredRef.current = true
      return undefined
    },
  })
  // The run finishes; this view never receives the finish event, so the
  // fallback poll's idle runtime read is the first to disprove the cache.
  server.running = false
  server.updatedAt = '2026-11-04T10:05:00'
  const runtime = await harness.refreshRuntimeState()
  assert.equal(runtime?.transcriptCurrent, false, 'the transcript is still behind')
  assert.equal(calls.transcriptReads, 0, 'the reader stays on the detached window')
  assert.equal(latestDeferredRef.current, true, 'attaching reads the transcript once')
  assert.deepEqual(calls.phases, ['idle'], 'Stop clears')
  assert.equal(calls.hydrated, 1, 'the queue is published')
  // Repeated polls keep the composer settled the same way.
  await harness.refreshRuntimeState()
  assert.deepEqual(calls.phases, ['idle', 'idle'])
  assert.equal(calls.transcriptReads, 0)
})

test('nested live invalidations arriving during a read drain again and keep the same Goal attached', async () => {
  const owner = invalidationHarness({ running: true })
  const snapshot = { running: true, goal: structuredClone(goal) }
  let reads = 0
  let displayed = goalPresentationFromRuntime(snapshot)
  snapshot.goal.plan.delegations = [{
    id: 'parent', task_key: 'internal.parent', plan_task: 'verify', title: 'Coordinate verification',
    provider: 'claude', status: 'running', question: null, children: [{
      id: 'child', task_key: 'internal.child', plan_task: 'verify', title: 'Verify the release',
      provider: 'codex', status: 'running', question: null, children: [],
    }],
  }]
  owner.state.readRuntime = async () => {
    reads++
    displayed = goalPresentationFromRuntime(structuredClone(snapshot))
    if (reads === 1) {
      snapshot.goal.plan.delegations[0].children[0].status = 'needs_input'
      snapshot.goal.plan.delegations[0].children[0].question = { id: 'q', text: 'Which release?', options: [] }
      owner.invalidate()
    }
  }
  owner.state.readDetail = async () => assert.fail('live invalidation must not replace the transcript')
  owner.invalidate()
  await owner.drain()
  assert.equal(reads, 2)
  assert.equal(displayed.id, goal.id)
  assert.equal(displayed.plan.delegations[0].children[0].question.text, 'Which release?')
})

test('Goal invalidation payload targets only the owning chat', async () => {
  const owner = invalidationHarness()
  owner.state.readRuntime = async () => assert.fail('another Goal chat cannot invalidate this view')
  owner.invalidate({ type: 'chat_wait_changed', chat_id: 'other-goal-chat', source: 'goal' })
  await owner.drain()
  assert.equal(owner.state.externalSignalRef.current.seq, 0)
})

test('parallel helpers and retries label their work once, not their execution rows', () => {
  const plan = {
    tasks: [{ id: 'check', title: 'Check result', status: 'pending' }],
    delegations: [
      { id: 'a', title: 'Helper work', plan_task: 'check', status: 'running' },
      { id: 'b', title: 'Helper work', plan_task: 'check', status: 'running' },
    ],
  }
  assert.deepEqual(visibleGoalTasks(plan).map(task => task.id), ['check'])
  assert.deepEqual(visibleGoalTasks({ tasks: [], delegations: plan.delegations }), [])
})

test('foreign card is purple Waiting rather than local owner-input attention', () => {
  const dependency = { id: 'card-dep', target_kind: 'owner_card', condition: 'Which release?', source_chat_title: 'Repair', automatic: true }
  const waiting = goalPresentationFromRuntime({ goal: { ...goal, status: 'paused', dependencies: [dependency], handoff: { kind: 'automatic', reason: 'dependency' } } })
  assert.equal(goalStatusLabel(waiting), 'Waiting')
  const history = [{ ...dependency, disposition: 'delivered', outcome: { kind: 'answered' } }]
  assert.deepEqual(goalPresentationFromRuntime({ goal: { ...goal, dependency_history: history } }).dependency_history, history)
})

test('a Goal in a shared chat waits for the owner only when they may answer', () => {
  const waiting = (...people) => normalizeGoalPresentation({ id: 'g', objective: 'Ship it', status: 'active',
    handoff: { kind: 'owner_input', reason: 'saved_card', waiting_for: people } })
  const [alice, bob] = ['@alice', '@bob'].map(handle => ({ role: 'guest', handle }))
  const owner = { role: 'owner', handle: '@sam' }
  assert.equal(goalStatusLabel(waiting(alice)), 'Waiting for @alice')
  assert.equal(goalStatusLabel(waiting(alice, bob)), 'Waiting for @alice and @bob')
  assert.equal(goalStatusLabel(waiting(owner, bob)), 'Waiting for you')
})

test('a Goal waiting only on muted questions says so quietly', () => {
  const goal = normalizeGoalPresentation({ id: 'g', objective: 'Ship it', status: 'active',
    handoff: { kind: 'owner_input', reason: 'saved_card' } })
  assert.equal(goalStatusLabel(goal), 'Waiting for you')
  const muted = normalizeGoalPresentation({ id: 'g', objective: 'Ship it', status: 'active',
    handoff: { kind: 'owner_input', reason: 'saved_card', muted: true } })
  assert.equal(goalStatusLabel(muted), 'Waiting (muted)')
  // Still the owner's move: nothing else treats it as anything but waiting on the owner.
  assert.equal(canResumeGoal({ ...muted, status: 'paused', resumable: true }), false)
})
