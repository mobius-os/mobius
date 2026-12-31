// The live reply shares one surface and lifecycle across stream, reconnect and saved rows.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const chatViewSource = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
const streamHookSource = readFileSync(new URL('../useStreamConnection.js', import.meta.url), 'utf8')
const activeAssistantSource = readFileSync(
  new URL('../AssistantReply.jsx', import.meta.url),
  'utf8',
)

test('active DB, live deltas, and reconnect snapshots share one assistant surface', () => {
  assert.match(activeAssistantSource, /<MsgContent[\s\S]*msg=\{row\.message\}/,
    'the stable active <li> must always delegate its selected payload to MsgContent')
  assert.doesNotMatch(activeAssistantSource, /ToolBlock|QuestionCard|ErrorCard/,
    'AssistantReply must not mount a competing assistant block tree')
  assert.match(activeAssistantSource, /streamItemsToAssistantPayload\(streamItems, \{ finalize: false \}\)/,
    'the live source must feed the same DB-shaped payload consumed by MsgContent')
  assert.match(chatViewSource, /activeKey: streamingDataKey/,
    'the active source row must retain its display key across live and DB selection')
  assert.match(activeAssistantSource, /<li\s+key=\{row\.key\}[\s\S]*data-key=\{row\.key\}/,
    'each physical row must use the same React key and scroll-anchor data-key')
  assert.match(streamHookSource, /\/stream[\s\S]*?'X-Mobius-Stream-Snapshot': '1'/,
    'new clients must opt into snapshot catch-up without changing the stable stream URL')
  assert.match(
    streamHookSource,
    /event\.type === 'stream_snapshot'[\s\S]*catchUpItems = Array\.isArray\(event\.items\)[\s\S]*event\.items\.filter\(Boolean\)/,
    'the trusted snapshot must seed the off-screen catch-up buffer before tail events reduce',
  )
  assert.match(
    streamHookSource,
    /seededByServerSnapshot[\s\S]*event\.type === 'steered_into_turn'[\s\S]*if \(!seededByServerSnapshot\) \{[\s\S]*catchUpItems = Array\.isArray\(event\.items\)/,
    'a reconnect snapshot already sits after prior steer cuts and must retain its continuation',
  )
})

test('R6: answering in-process keeps the active bridge through settlement', () => {
  const start = chatViewSource.indexOf('const doSendSilent = useCallback')
  const end = chatViewSource.indexOf('\n  function handleSubmit', start)
  const answerPath = chatViewSource.slice(start, end)
  const sendIndex = answerPath.indexOf('const response = await streamSend')
  const ownershipIndex = answerPath.indexOf(
    'const keepsCurrentTurn = noAnswerTurn || answerKeepsCurrentTurn(response)',
  )
  const retireIndex = answerPath.indexOf('if (!keepsCurrentTurn)', ownershipIndex)
  const markIndex = answerPath.indexOf('bridgeHook.markBridged()', retireIndex)

  assert.ok(sendIndex >= 0 && ownershipIndex > sendIndex
    && retireIndex > ownershipIndex && markIndex > retireIndex,
    'the bridge may retire only after the backend says recovery started a new turn')
  assert.doesNotMatch(answerPath.slice(0, sendIndex), /bridgeHook\.markBridged\(\)/,
    'an in-process answer must not retire the same-turn bridge before its POST result')
})

test('a hidden-pane finish routes stale local activity through runtime settlement', () => {
  const start = chatViewSource.indexOf('const reconcileExternalActivity = useCallback')
  const end = chatViewSource.indexOf('\n  const ensureRuntimeStreamConnected', start)
  const reconciliation = chatViewSource.slice(start, end)
  const activeBranchStart = reconciliation.indexOf('if (locallyActive)')
  const activeBranchEnd = reconciliation.indexOf('\n        }\n', activeBranchStart)
  const activeBranch = reconciliation.slice(activeBranchStart, activeBranchEnd)

  assert.match(activeBranch, /await reconcileRuntimeState\(\)/,
    'a retained local stream must reach the authoritative idle recovery path')
  // Only a read this news retired runs again, after the runtime has settled.
  assert.match(activeBranch, /await reconcileRuntimeState\(\)[\s\S]*await read\(unanswered\.options\)/)
  assert.equal(activeBranch.match(/await read\(/g).length, 1,
    'the non-authoritative transcript read intentionally preserves local activity')
  // Runtime recovery now lives in the bounded request owner; the public
  // reconcile callback only coalesces callers onto that same promise.
  const runtimeStart = chatViewSource.indexOf('const refreshRuntimeState = useCallback')
  const recovery = chatViewSource.indexOf('if (shouldRecoverSettledRuntime({', runtimeStart)
  const revisionedSettlement = chatViewSource.indexOf(
    'settledRun: runtimeTransition.settled', recovery,
  )
  const refresh = chatViewSource.indexOf('const settled = await fetchMessages({', recovery)
  const authoritative = chatViewSource.indexOf('authoritative: true', refresh)
  const retire = chatViewSource.indexOf('retireSettledStreamRef.current?.()', authoritative)
  const runtimeEnd = chatViewSource.indexOf('\n  const handleCompactionStored', runtimeStart)
  assert.ok(
    runtimeStart >= 0
      && recovery > runtimeStart
      && revisionedSettlement > recovery
      && revisionedSettlement < refresh
      && refresh > recovery
      && authoritative > refresh
      && retire > authoritative
      && retire < runtimeEnd,
    'idle runtime truth must refresh the final row before retiring stale stream state',
  )
  assert.doesNotMatch(chatViewSource, /observedRunningRunIdRef/,
    'runtime ordering belongs to the server lifecycle cursor, not a browser latch')
})
