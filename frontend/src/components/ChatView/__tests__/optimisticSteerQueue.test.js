import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'

const source = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')

test('accepted deferred steers leave the queue and appear inline immediately', () => {
  assert.match(
    source,
    /pendingQueue\.reserveForSteer\(consumePendingCids\)[\s\S]*?await streamSend/,
    'the tray should reserve steered rows before the request without removing them',
  )
  assert.doesNotMatch(
    source,
    /pendingQueue\.promoteManyByCid\(consumePendingCids\)/,
    'starting a steer must not mutate the durable queue merely to hide its tray rows',
  )
  const acceptedAt = source.indexOf(
    "if (result?.status === 'steered') {", source.indexOf('async function steerRowsImpl'))
  assert.ok(acceptedAt >= 0, 'expected the accepted-steer branch')
  const deferred = source.slice(
    acceptedAt, source.indexOf("if (result?.status !== 'steered') {", acceptedAt))
  assert.doesNotMatch(
    deferred,
    /releaseSteerReservation|hydrate|promote|cancelByCid/,
    'an accepted deferred cut should keep its reservation until the cut lands',
  )
  assert.match(
    source,
    /if \(result\?\.status !== 'steered'\)[\s\S]*?pendingQueue\.releaseSteerReservation\(consumePendingCids\)/,
    'a rejected steer must make the unchanged queue visible again',
  )
  assert.match(
    source,
    /const reservedSteerMessage = combineOwnerMessagesForDisplay\([\s\S]*?pendingQueue\.steerReservedMessages/,
    'reserved steering rows need one immediate inline presentation',
  )
  const activeSurfaceAt = source.indexOf('...(activeMirrorMsgIdx < 0 && activeAssistantSurface')
  const pendingSteerAt = source.indexOf('  reservedSteerMessage && (() => {')
  const footerAt = source.indexOf('<div ref={footRef} className="chat__foot">')
  assert.ok(
    activeSurfaceAt >= 0 && pendingSteerAt > activeSurfaceAt && pendingSteerAt < footerAt,
    'the provisional user row belongs after the active assistant and before the footer',
  )
  assert.match(
    source,
    /data-steer-pending="true"[\s\S]*?<MsgContent[\s\S]*?messageKey=\{dataKey\}/,
    'the provisional row uses the ordinary user-message renderer and stable cid target',
  )
})

test('Stop leaves the queue to the server; steer bails under a committed Stop', () => {
  // Stop holds the durable queue server-side, so it neither snapshots nor
  // resends rows and an in-flight steer cannot change what Stop would send.
  // A steer still refuses to start once a Stop owns the teardown.
  const stopBody = source.match(/async function handleStop\(\) \{[\s\S]*?\n  \}\n/)?.[0] || ''
  assert.ok(stopBody, 'handleStop exists')
  assert.doesNotMatch(stopBody, /pendingMessagesRef|doSend\(/,
    'Stop must not read the local queue or resend it')
  assert.match(
    source,
    /async function steerRows\(steerRowsList, \{ pressIntent = null \} = \{\}\) \{[\s\S]*?if \(handlingStopRef\.current\) return/,
    'steerRows must bail when a Stop has already committed to the teardown',
  )
})

test('durable queued input stays visible through transient and terminal disconnect', () => {
  // 'retrying' is a ~300ms transparent auto-reconnect; gating on it would
  // blank and pop the rail/tray on every mobile blip (review 2026-07-17).
  assert.doesNotMatch(
    source,
    /connectionError !== 'disconnected' && \(/,
    'disconnection must not hide the owner’s locally saved queue',
  )
  assert.doesNotMatch(
    source,
    /\{!connectionError && \(\s*<>/,
    'the broad !connectionError gate must not return',
  )
})

test('a steer request disables sibling row actions until it settles', () => {
  assert.match(source, /const \[steerBusy, setSteerBusy\] = useState\(false\)/)
  assert.match(source, /handlingSteerRef\.current = true\s+setSteerBusy\(true\)/)
  assert.match(source, /handlingSteerRef\.current = false\s+setSteerBusy\(false\)/)
  assert.match(source, /steerBusy=\{steerBusy\b/,
    'the queued tray should receive the in-flight state for its row buttons')
})

test('the modified-Enter submit uses one direct request and presents it inline', () => {
  assert.match(
    source,
    /const directSteer = opts\.directSteer === true && queuesBehindActiveTurn/,
    'the send path must distinguish direct steering from ordinary queueing',
  )
  assert.match(
    source,
    /directSteer\s*\? \{ directSteer: true, cid \}\s*: \{ queueOnly: true, cid, together, deferDelivery: queuesBehindLocalAnswer, stagedFiles \}/,
    'Cmd/Ctrl+Enter must make one direct-steer POST instead of queue then force-steer',
  )
  assert.match(
    source,
    /if \(directSteer\) \{[\s\S]*?pendingQueue\.releaseSteerReservation\(\[cid\]\)/,
    'a rejected direct steer moves the same durable row back to the queue',
  )
  assert.doesNotMatch(
    source,
    /steerAfterQueue|handleSteerOneRef/,
    'the former two-request queue-then-steer mechanism must be gone',
  )
  assert.match(
    source,
    /function handleSubmitSteer\(e[^)]*\) \{[\s\S]*?if \(submitSteerInFlightRef\.current\) return[\s\S]*?submitSteerInFlightRef\.current = true[\s\S]*?doSend\(input\.trim\(\), \{\s*directSteer: true,[^}]*\}\)[\s\S]*?\.finally\(\(\) => \{ submitSteerInFlightRef\.current = false \}\)/,
    'the keyboard handler must synchronously guard the one direct request',
  )
})

test('ChatView routes queued edits, cancels, and Send now through one per-message order', () => {
  // The ordering itself is tested behaviourally in
  // hooks/__tests__/queuedEditOrder.test.js; this pins only the wiring.
  assert.match(
    source,
    /const handleUpdatePending = useCallback\(\(cid, content, chips = \[\]\) => \(\s*queuedEditOrder\.run\(cid, async \(\) => \{\s*const result = await updateQueuedContent\(cid, content, chips\)/,
  )
  assert.match(
    source,
    /const handleCancelPending = useCallback\(\(cid\) => queuedEditOrder\.run\(cid, async \(\) => \{/,
    'the cancellation itself runs on the per-message chain',
  )
  assert.match(
    source,
    /async function handleSteerOne\(cid\) \{[\s\S]*?await queuedEditOrder\.run\(cid, async \(\) => \{[\s\S]*?const findRow/,
    'Send now runs on the per-message chain too',
  )
})

test('every queue write the server acknowledges hands its revision to the queue', () => {
  for (const [pattern, message] of [
    [/pendingQueue\.confirmQueued\(cid, \{[^}]*revision: result\.pending_revision,\s*\}\)/,
      'a queued send confirms its row at the acknowledged revision'],
    [/Queued-message cancellation failed'\)\s*pendingQueue\.cancelByCid\(cid, \{ revision: data\.pending_revision \}\)/,
      'a confirmed cancel retires its row at the acknowledged revision'],
    [/pendingQueue\.confirmQueued\(cid, \{ serverMsg, revision: data\.pending_revision \}\)/,
      'a saved queued edit confirms its row at the acknowledged revision'],
    [/pendingQueue\.hydrate\(serverPending, \{ revision: data\.pending_revision \}\)/,
      'the runtime poll applies its list only at its own revision'],
  ]) assert.match(source, pattern, message)
})
