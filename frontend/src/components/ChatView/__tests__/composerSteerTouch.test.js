import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'

const inputBar = readFileSync(new URL('../ChatInputBar.jsx', import.meta.url), 'utf8')
const queuedMessages = readFileSync(new URL('../QueuedMessages.jsx', import.meta.url), 'utf8')
const chatView = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')

test('composer fast-forward dispatches immediately without an incidental blur', () => {
  const steerBlock = inputBar.match(
    /className="chat__action chat__steer"[\s\S]*?aria-label="Send queued message now"/,
  )?.[0] || ''
  assert.match(steerBlock, /onPointerDown=\{\(e\) => e\.preventDefault\(\)\}/)
  assert.match(
    steerBlock,
    /onTouchEnd=\{\(e\) => \{ e\.preventDefault\(\); onSteer\(\) \}\}/,
  )
  assert.match(steerBlock, /onClick=\{onSteer\}/)
})

test('ordinary live-turn submission stays a queued Send, never implicit Steer', () => {
  const primaryAction = inputBar.match(
    /function PrimaryAction\([\s\S]*?\n}\n\n\n\/\*\*\n \* The input bar/,
  )?.[0] || ''
  const sendBlock = primaryAction.match(
    /if \(holdsQueuedEdit \|\| \(hasInput && !listening\)\)[\s\S]*?<button[\s\S]*?<\/button>/,
  )?.[0] || ''

  assert.match(sendBlock, /className="chat__action chat__send"/)
  assert.match(sendBlock, /onClick=\{onSubmit\}/)
  assert.doesNotMatch(sendBlock, /onSubmitSteer|onSteer/)
  assert.doesNotMatch(
    primaryAction,
    /sending && hasInput && canSubmitSteer/,
    'typing during a live turn must not turn the primary Send action into Steer',
  )
})

test('Send, Steer, and Stop reuse one continuously visible primary action', () => {
  assert.match(
    inputBar,
    /if \(!holdsQueuedEdit && !questionBlocked && sending && !hasInput && showSteer\)[\s\S]*?key="primary"[\s\S]*?disabled=\{!steerReady\}/,
    'the semantic Steer identity must not wait for serverTs confirmation',
  )
  assert.match(
    chatView,
    /const showSteer = !hasPendingQuestion[\s\S]*?turnActive[\s\S]*?steerCandidates\.length > 0/,
    'an optimistic visible queue row should choose Steer immediately',
  )
  assert.match(
    chatView,
    /const queueWrites = \[\.\.\.queuedSendRequestsRef\.current\.values\(\)\][\s\S]*?await Promise\.allSettled\(queueWrites\)[\s\S]*?const snapshot = pendingQueue\.getSteerCandidates\(\)/,
    'an early Steer tap must await the queue write before reading steerable rows',
  )
  const steerBlock = inputBar.match(
    /if \(!holdsQueuedEdit && !questionBlocked && sending && !hasInput && showSteer\)[\s\S]*?<button[\s\S]*?<\/button>/,
  )?.[0] || ''
  const stopBlock = inputBar.match(
    /if \(stopOffered && !holdsQueuedEdit && \(questionBlocked \|\| \(sending && !hasInput\)\)\)[\s\S]*?<button[\s\S]*?<\/button>/,
  )?.[0] || ''
  const sendBlock = inputBar.match(
    /if \(holdsQueuedEdit \|\| \(hasInput && !listening\)\)[\s\S]*?<button[\s\S]*?<\/button>/,
  )?.[0] || ''

  assert.match(steerBlock, /key="primary"/)
  assert.match(stopBlock, /key="primary"/)
  assert.match(sendBlock, /key="primary"/)
})

test('per-row fast-forward appears with the optimistic row and dispatches on touchend', () => {
  assert.match(
    queuedMessages,
    /\{steerActive && !rejected && !inComposer && \(/,
    'the row action should render before serverTs confirmation, alongside cancel',
  )
  assert.doesNotMatch(
    queuedMessages,
    /steerActive && msg\.serverTs === true/,
    'server confirmation must not delay the row action from appearing',
  )
  const steerBlock = queuedMessages.match(
    /className="queued__action queued__steer"[\s\S]*?aria-label="Send this queued message now"/,
  )?.[0] || ''
  assert.match(steerBlock, /onPointerDown=\{\(e\) => e\.preventDefault\(\)\}/)
  assert.match(steerBlock, /onTouchEnd=\{\(e\) => \{/)
  assert.match(steerBlock, /e\.preventDefault\(\)[\s\S]*?onSteerOne\?\.\(cidOf\(msg\)\)/)
  assert.match(
    chatView,
    /async function handleSteerOne\(cid\) \{[\s\S]*?const queueWrite = queuedSendRequestsRef\.current\.get\(cid\)[\s\S]*?if \(queueWrite\) await Promise\.allSettled\(\[queueWrite\]\)[\s\S]*?const findRow/,
    'an early row tap should await that row\'s exact queue write before steering',
  )
})

test('fast-forward preserves press-time (else queue-time) scroll intent through layout reflow', () => {
  const steerPath = chatView.match(
    /async function steerRowsImpl\(steerRowsList, pressIntent = null\) \{[\s\S]*?\n  \/\/ STEER \(fast-forward\): inject/,
  )?.[0] || ''
  assert.match(
    steerPath,
    /previousSendIntent = sendIntentByCidRef\.current\.get\(steerCid\) \|\| null[\s\S]*?captureSendIntent\(\{[\s\S]*?previousIntent: pressIntent\?\.cid === steerCid[\s\S]*?: previousSendIntent,[\s\S]*?rememberSendIntent\(steerCid, explicitSteerIntent\)/,
  )
})

test('touch steer dismisses the keyboard only after its committed row is positioned', () => {
  assert.match(
    chatView,
    /async function steerRowsImpl\(steerRowsList, pressIntent = null\) \{[\s\S]*?explicitSteerIntent = captureSendIntent\(\{[\s\S]*?rememberSendIntent\(steerCid, explicitSteerIntent\)[\s\S]*?steerKeyboardDismissRequestRef\.current = \{[\s\S]*?pendingQueue\.reserveForSteer\(consumePendingCids\)/,
    'the tap should retain focus while the provider is still settling the cut',
  )
  const requestToCut = chatView.match(
    /async function steerRowsImpl\(steerRowsList, pressIntent = null\) \{[\s\S]*?\n  \/\/ STEER \(fast-forward\): inject/,
  )?.[0] || ''
  assert.doesNotMatch(
    requestToCut,
    /inputRef\.current\?\.blur\(\)|inputEl\.blur\(\)/,
    'request-time keyboard dismissal recreates the pre-cut resize jitter',
  )
  assert.match(
    chatView,
    /onSteeredIntoTurn: \(\{[\s\S]*?landSentMessage\(pinCid,[\s\S]*?setCommittedSteerKeyboardDismiss\(keyboardDismissRequest\)[\s\S]*?commitMessages\(prev => insertMessageBatchByTs/,
    'the authoritative cut should schedule dismissal in the same batch as the row',
  )
  assert.match(
    chatView,
    /useLayoutEffect\(\(\) => \{[\s\S]*?committedSteerKeyboardDismiss[\s\S]*?querySelector\([\s\S]*?chat__msg--user\[data-cid=[\s\S]*?document\.activeElement === inputEl[\s\S]*?inputValueRef\.current === request\.draft[\s\S]*?inputEl\.blur\(\)/,
    'blur must wait for the committed row and preserve newer focus/draft intent',
  )
})

test('a held queue turns the idle primary action into one empty Send of the queue', () => {
  assert.match(
    chatView,
    /const composerBusy = turnActive \|\| \(pendingQueue\.pendingMessages\.length > 0 && !queueHeld\)/,
    'a held queue no longer shows Stop when nothing runs',
  )
  assert.match(chatView, /const sendHeldQueue = queueHeld && !sharedGuest \? handleSendQueue : undefined/,
    'a held queue reads the same to a guest, but only the owner may send it')
  assert.match(chatView, /onSendQueue=\{sendHeldQueue\}/)
  assert.match(
    chatView,
    /async function handleSendQueue\(\) \{[\s\S]*?sendAfterSettingsSaved\('', undefined, \{ continuation: 'queue' \}\)/,
    'the empty Send asks the server to run its queue; the client sends no copy',
  )
  assert.match(
    chatView,
    /continuation: 'queue' \}\)[\s\S]{0,240}result\?\.status === 'queued'\) \{\s*pendingQueue\.releaseHolds\(\)/,
    'an accepted empty Send clears the local holds the server released',
  )
  assert.match(
    chatView,
    /!handlingStopRef\.current\s*&& \(endingGoal \|\| pendingQueue\.pendingMessagesRef\.current\.length > 0\)/,
    'the stream-end refetch (queue and Goal alike) waits while Stop promotes the partial',
  )
  assert.match(
    chatView,
    /if \(Array\.isArray\(serverQueue\.pending\)\) \{\s*pendingQueue\.hydrate\(serverQueue\.pending, \{ revision: serverQueue\.revision \}\)[\s\S]*?if \(!stoppedCleanly\) return/,
    'every Stop shows the queue the server settled, even when the interrupt failed',
  )
})
