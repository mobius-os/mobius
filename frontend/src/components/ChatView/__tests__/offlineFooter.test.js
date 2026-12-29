import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'

const chatView = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
const chatInputBar = readFileSync(new URL('../ChatInputBar.jsx', import.meta.url), 'utf8')
const streamConnection = readFileSync(new URL('../useStreamConnection.js', import.meta.url), 'utf8')
const connectionStatus = readFileSync(new URL('../ConnectionStatus.jsx', import.meta.url), 'utf8')
const chatCss = readFileSync(new URL('../ChatView.css', import.meta.url), 'utf8')
const scrollMode = readFileSync(new URL('../useScrollMode.js', import.meta.url), 'utf8')
const shell = readFileSync(new URL('../../Shell/Shell.jsx', import.meta.url), 'utf8')
const shellCss = readFileSync(new URL('../../Shell/Shell.css', import.meta.url), 'utf8')
const apiClient = readFileSync(new URL('../../../api/client.js', import.meta.url), 'utf8')
const systemStream = readFileSync(new URL('../../../hooks/useSystemEventStream.js', import.meta.url), 'utf8')
const settingsView = readFileSync(new URL('../../SettingsView/SettingsView.jsx', import.meta.url), 'utf8')

test('only transient nudges float above the measured rail → connection → queued → composer stack', () => {
  const footStart = chatView.indexOf('<div ref={footRef} className="chat__foot">')
  const composer = chatView.indexOf('<ChatInputBar', footStart)
  const foot = chatView.slice(footStart, composer)
  const rail = foot.indexOf('<ProgressRail')
  const queued = foot.indexOf('<QueuedMessages')
  const connection = foot.indexOf('<ConnectionStatus')

  assert.ok(
    footStart >= 0 && composer > footStart && rail >= 0 && queued >= 0
      && connection >= 0,
    'the complete footer stack must be present',
  )
  assert.ok(rail < connection, 'the progress rail stacks above connection/retry')
  assert.ok(connection < queued, 'connection/retry stacks directly above the queued input tray')
  const floatingActions = foot.indexOf('className="chat__floating-actions"')
  assert.ok(floatingActions >= 0 && floatingActions < rail,
    'transient post-turn actions must render in the separate floating layer')
  const transientLane = foot.indexOf('className="chat__floating-transients"')
  const offscreenNudges = foot.indexOf('className="chat__offscreen-nudges"')
  assert.ok(
    transientLane > floatingActions
      && offscreenNudges > transientLane,
    'every transient footer action must stay in the one short-lived lane',
  )
  assert.doesNotMatch(
    foot,
    /ContributionReviewCard|contrib-card-stack/,
    'durable contribution state must not persist above the composer',
  )
  assert.match(
    chatCss,
    /\.chat__floating-actions\s*\{[\s\S]*?position:\s*absolute;[\s\S]*?bottom:\s*calc\(100% - var\(--chat-foot-pad-block\) \+ var\(--chat-foot-card-gap\)\);[\s\S]*?pointer-events:\s*none;/,
    'transient-only actions must stay clear of the composer and outside measured footer flow',
  )
  assert.doesNotMatch(chatCss, /\.chat__floating-actions:has\(> \.contrib-card-stack\)/)
  assert.match(
    chatCss,
    /\.chat__foot\s*\{[\s\S]*?--chat-foot-pad-block:\s*8px;[\s\S]*?padding:\s*var\(--chat-foot-pad-block\) 12px;/,
    'floating and measured footer surfaces must share the same top-padding owner',
  )
  assert.match(
    chatCss,
    /\.chat__floating-transients\s*\{[\s\S]*?display:\s*flex;[\s\S]*?flex-direction:\s*column;[\s\S]*?gap:\s*var\(--chat-foot-card-gap\);/,
    'transient footer actions must share one explicit stack',
  )
  assert.doesNotMatch(chatView, /className="chat__open-app"/)
  assert.doesNotMatch(chatCss, /\.chat__open-app(?:-btn)?\s*\{/)
  assert.doesNotMatch(
    scrollMode,
    /floatingAction|floatingActions/,
    'floating cards must not add or retain transcript spacer height',
  )
})

test('desktop pointers keep the composer clear of the screen edge while the embed keeps its gutter', () => {
  assert.match(
    chatCss,
    /@media \(hover: hover\) and \(pointer: fine\) \{\s*\.chat__foot \{ padding-bottom: 20px; \}\s*\}/,
    'an auto-hiding dock or taskbar must not be one overshoot away from the composer',
  )
  assert.match(
    chatCss,
    /\.chat-embed:not\(\.chat-embed--project\) \.chat__foot\s*\{[^}]*padding-bottom:\s*8px;/,
    'the more specific app-embedded composer rule keeps its flat 8px gutter (a project chat keeps the owner\'s)',
  )
})

test('the shell is the one persistent connection owner while send failures stay contextual', () => {
  assert.match(shell, /connectionStatusState = restartPending \? 'restarting'/)
  assert.match(shell, /connectionStatusState === 'restarting' \? 'Restarting…'/)
  assert.match(shell, /ReachabilityPhase\.OFFLINE \? 'offline'/)
  assert.match(shell, /showReconnectNotice \? 'reconnecting'/)
  assert.match(shell, /connectionStatusState === 'offline' \? 'Offline'/)
  assert.match(shell, /connectionStatusState === 'reconnecting' \? 'Reconnecting…'/)
  assert.match(shell, /useDelayedConnectionNotice\([\s\S]*?!deliveryReady/)
  assert.match(shell, /\{connectionStatusLabel && \([\s\S]*?className="shell__connection-status"[\s\S]*?data-state=\{connectionStatusState\}[\s\S]*?tabIndex=\{0\}[\s\S]*?shell__sr-only">\{connectionStatusLabel\}/)
  assert.match(
    shellCss,
    /\.shell__connection-status\s*\{[\s\S]*?width:\s*28px;[\s\S]*?flex:\s*0 0 28px;[\s\S]*?\}[\s\S]*?\.shell__connection-status-icon\s*\{[\s\S]*?background:\s*var\(--accent\)[\s\S]*?animation:\s*shell-connection-pulse 1\.4s ease-in-out infinite;/,
    'every connection interruption uses the same compact pulsing accent dot',
  )
  assert.match(
    shellCss,
    /@keyframes\s+shell-connection-pulse\s*\{\s*50%\s*\{\s*opacity:\s*0\.48;\s*\}\s*\}/,
    'the dot pulses without changing its physical size',
  )
  assert.match(shellCss, /\.shell__connection-status:hover \.shell__connection-status-label,[\s\S]*?\.shell__connection-status:focus \.shell__connection-status-label[\s\S]*?visibility:\s*visible;/)
  assert.match(shellCss, /prefers-reduced-motion:\s*reduce[\s\S]*?\.shell__connection-status-icon\s*\{\s*animation:\s*none !important;/)
  assert.doesNotMatch(chatView, /You're offline — chat needs a connection\./)
  assert.doesNotMatch(chatInputBar, /You're offline — chat needs a connection\./)
  assert.match(
    chatInputBar,
    /\{sendFailure && \([\s\S]*?chat__offline-note--error[\s\S]*?\{sendFailure\}/,
    'moving the persistent offline state must not remove a failed-send explanation',
  )
})

test('the composer accepts an offline send so it can queue in the durable outbox', () => {
  // The primary Send button must NOT gate on `offline`: an offline tap has to
  // reach doSend so the send is recorded in the durable outbox (chatOutbox) and
  // auto-replays on reconnect, exactly like the Enter path (canSubmit ignores
  // offline). Gating it on offline silently swallowed offline taps.
  assert.match(
    chatInputBar,
    /aria-label=\{holdsQueuedEdit \? 'Save queued message' : 'Send'\}[\s\S]{0,700}?disabled=\{holdsQueuedEdit \? queuedEditBlocked : \(\(hasUploading && !resendsHistory\) \|\| submissionBlocked\)\}/,
    'the Send button must gate only on uploads the send would take / provider-switch, not offline',
  )
  assert.doesNotMatch(
    chatInputBar,
    /disabled=\{hasUploading \|\| offline \|\| submissionBlocked\}/,
    'the old offline-gated Send button swallowed offline taps',
  )
  assert.match(
    chatInputBar,
    /const canSubmit = !submissionBlocked && !questionBlocked/,
    'the keyboard submit path must stay offline-agnostic so the two align',
  )
  const sendFailure = readFileSync(new URL('../sendFailure.js', import.meta.url), 'utf8')
  assert.match(
    sendFailure,
    /queued and will send when you reconnect/,
    'the offline copy must promise the durable auto-replay, not a manual resend',
  )
  assert.match(shell, /useOutboxDrain\(\)/)
  assert.match(
    streamConnection,
    /outboxRetained = await enqueueIntent\([\s\S]*?err\.outboxRetained = true/,
    'automatic-replay copy must be gated by the successful durable write',
  )
})

test('retained sends move into the tray while authoritative failures restore the draft', () => {
  const freshStart = chatView.indexOf('// FRESH SEND PATH: no active turn, no queue.')
  const silentStart = chatView.indexOf('const doSendSilent = useCallback')
  const freshSend = chatView.slice(freshStart, silentStart)
  assert.match(
    freshSend,
    /const keepQueued = shouldKeepQueuedAfterSendFailure[\s\S]*?pendingQueue\.add\(\{ \.\.\.queuedUserMsg, queued: true \}, \{ inFlight: false \}\)[\s\S]*?clearComposerFailedAttempt\(\)/,
    'a retained fresh send must leave the composer empty and own one queued cid row',
  )
  assert.match(
    freshSend,
    /else \{[\s\S]*?keepFailedDraft\(failedAttempt, err\)/,
    'only the non-retained branch may restore the composer',
  )
  // A helper's chat refuses every owner send, so that refusal settles any
  // remembered attempt instead of keeping one to reconcile; the draft still
  // comes back.
  assert.match(chatView, /function keepFailedDraft\(failedAttempt, error\) \{\n\s+if \(!fromComposer\) return\n(?:\s+\/\/.*\n)*\s+if \(isHelperChatSendFailure\(error\)\) clearFailedAttempt\(\)\n\s+else rememberFailedAttempt\(failedAttempt\)\n\s+restoreComposerAfterFailedSend\(\)/)
  assert.match(chatView, /if \(keepQueued\) \{[\s\S]*?status: 'locally_queued', cid: silentCid/,
    'a retained answer must return a local receipt, not pretend server acceptance')
  assert.doesNotMatch(chatView, /queuedAnswerMsg|const silentUserMsg/,
    'answers stay on their original card, never become visible queued user rows')
})

test('restart events verify shared connectivity so recovery generation advances', () => {
  assert.match(
    shell,
    /ev\.type === 'server_restarting'[\s\S]*?setRestartPending\(ev\.boot_id\)/,
    'restart readiness must retain the old boot identity before the new server answers',
  )
  assert.match(
    streamConnection,
    /getRecoverySnapshot[\s\S]*?subscribeRecovery[\s\S]*?retryCount\.current = 0[\s\S]*?wantsReconnectRef\.current[\s\S]*?connectRef\.current\?\.\(true\)/,
    'the stream hook must reopen a latched stream on a recovery generation',
  )
  assert.doesNotMatch(
    chatView,
    /useEffect\(\(\) => \{\s*if \(hidden\) return\s*let cancelled = false\s*let observedRecoveryGeneration/,
    'recovery subscription must remain active for hidden retained panes',
  )
})

test('credential expiry preserves principal-bound intent while explicit logout wipes it', () => {
  assert.match(
    apiClient,
    /function clearOwnerClientState\(\{ preserveChatOutbox \}\)/,
  )
  assert.match(
    apiClient,
    /preserveChatOutbox[\s\S]*?\? \[\][\s\S]*?: \[clearChatOutbox\(\)\]/,
    'explicit cleanup must clear through the live outbox store, not a blocked deleteDatabase',
  )
  assert.match(
    apiClient,
    /async function endExpiredOwnerSession\([^)]*\) \{\s*await clearExpiredOwnerSession\(\)/,
    'every expiry must retire the credential through the outbox-preserving cleanup',
  )
  assert.match(
    apiClient,
    /status === 401[\s\S]*?await endExpiredOwnerSession\(\{ credential: ownerTokenAtSend \}\)/,
  )
  assert.match(
    systemStream,
    /res\.status === 401[\s\S]*?await endExpiredOwnerSession\(\{ credential \}\)/,
  )
  assert.match(
    settingsView,
    /await clearExplicitOwnerSession\(/,
    'owner-invoked logout must use the explicit session owner that performs the full outbox wipe',
  )
})

test('the chat footer stays quiet through transient trouble and shows only an actionable lost connection', () => {
  // Reattaching, retrying, a failed older page, and a failed or preparing
  // activation recover without a footer note.
  assert.match(connectionStatus, /if \(!error \|\| error === 'retrying'\) return null/,
    'a retrying stream never shows a chat-level Reconnecting note; the shell badge owns it')
  assert.doesNotMatch(connectionStatus, />\s*Reconnecting|connection-status--reattach|\{ error, reconnecting/,
    'the chat has no separate reattach note')
  assert.match(connectionStatus, /Connection lost[\s\S]*?connection-status__retry/,
    'a stream the chat gave up on keeps its Retry')
  assert.doesNotMatch(streamConnection, /armReconnectingNote|reconnecting:/,
    'the stream hook no longer carries note-only reconnect state')
  for (const retiredNote of [
    /Earlier messages didn’t load/,
    /chat__history-retry/,
    /chat__activation-retry/,
    /Chat activation (?:still )?needs a retry/,
    /Preparing this chat…/,
  ]) {
    assert.doesNotMatch(chatView, retiredNote, `retired footer note ${retiredNote} must not return`)
  }
  const historyFailure = chatView.slice(chatView.indexOf('const failPage = error =>'),
    chatView.indexOf('    apiFetch(', chatView.indexOf('const failPage = error =>')))
  assert.match(chatView, /\.catch\(failPage\)/,
    'network failures use the same quiet retry owner as the progressive page')
  assert.match(historyFailure,
    /retry\.timer = setTimeout\([\s\S]{0,400}olderHistoryShouldLoad\(scrollEl, \{ userDriven: true \}\)[\s\S]{0,120}loadOlderMessages\(before, \{ readerDriven \}\)[\s\S]{0,80}olderHistoryRetryDelayMs\(retry\.attempts\)/,
    'a failed older page retries quietly while the reader still waits near the top')
  assert.match(chatView,
    /function loadOlderMessages\([^)]*\) \{[\s\S]{0,300}if \(olderHistoryRetryRef\.current\.timer\) return/,
    'while a quiet retry is pending, scroll and resize triggers cannot storm a failing page (#833)')
})

test('connection failure preserves the local queue and disables composer steering', () => {
  assert.doesNotMatch(chatView, /\{connectionError !== 'disconnected' && \([\s\S]*?<QueuedMessages/,
    'connection failure must never hide durable locally queued input')
  assert.match(chatView, /const showSteer = !hasPendingQuestion\s*&& deliveryReady/,
    'transport reachability is insufficient for steering')
  assert.match(chatView, /const showSteer = !hasPendingQuestion[\s\S]*?connectionError !== 'disconnected'[\s\S]*?turnActive[\s\S]*?steerCandidates\.length > 0/,
    'the visible composer steer identity must be gated by pending QA and connection health')
  assert.match(chatView, /const canSteer = canRequestSteer[\s\S]*?canFastForwardQueue/,
    'server-confirmed steering must remain stricter than the optimistic visual identity')
  assert.match(chatView, /const canSubmitSteer = !hasPendingQuestion[\s\S]*?connectionError !== 'disconnected'[\s\S]*?!steerBusy[\s\S]*?turnActive/,
    'the composed-text keyboard steer path must be gated by pending QA and connection health too')
  assert.match(chatView, /const canRequestSteer = showSteer && !steerBusy/,
    'the empty-composer keyboard path must share the optimistic visible steer gate')
})

test('connection status matches the composer column while send failures stay compact', () => {
  assert.match(
    chatCss,
    /\.connection-status\s*\{[\s\S]*?width:\s*100%;[\s\S]*?max-width:\s*calc\(720px \* var\(--m-chat-width-scale, 1\)\);/,
    'connection status should fill the bounded composer column',
  )
  assert.match(
    chatCss,
    /\.chat__form\s*\{[\s\S]*?max-width:\s*calc\(720px \* var\(--m-chat-width-scale, 1\)\);/,
    'connection status and composer must share the same maximum width',
  )
  assert.match(
    chatCss,
    /\.chat__offline-note\s*\{[\s\S]*?box-sizing:\s*border-box;[\s\S]*?width:\s*fit-content;[\s\S]*?max-width:\s*min\(680px,\s*100%\);/,
    'the contextual send failure must be bounded by its pane rather than the global viewport',
  )
})

test('Retry is a keyboard-safe non-submitting button with a visible focus ring', () => {
  assert.match(
    connectionStatus,
    /<button[\s\S]*?type="button"[\s\S]*?className="connection-status__retry"/,
  )
  assert.match(
    connectionStatus,
    /className="connection-status__retry"[\s\S]{0,160}?\{\.\.\.composerAdjacentActionProps\(onRetry\)\}/,
    'Retry must share the composer-adjacent activation policy',
  )
  assert.doesNotMatch(
    connectionStatus,
    /activateOnTouchEnd/,
    'the stable in-flow Retry waits for native click instead of adding a touch-only dispatch',
  )
  assert.match(
    chatCss,
    /\.connection-status__retry:focus-visible\s*\{[\s\S]*?outline:\s*2px solid var\(--accent\);/,
  )
})


test('handoff motion is isolated from connection, queued input and the composer', () => {
  const start = chatView.indexOf('<div ref={footHandoffsRef} className="chat__foot-handoffs">')
  const end = chatView.indexOf('</div>', start)
  const layer = chatView.slice(start, end)
  assert.ok(start >= 0 && end > start)
  assert.match(layer, /<ProgressRail/)
  assert.match(layer, /<WaitingChip/)
  assert.doesNotMatch(layer, /<ConnectionStatus|<QueuedMessages|<ChatInputBar/)
  assert.match(chatView, /useFootReveal\(scrollRef, footRef, footHandoffsRef, !showEmpty && !showLoadError\)/)
  const rule = chatCss.match(/\.chat__foot-handoffs\s*\{([^}]+)\}/)[1]
  assert.match(rule, /transform:\s*translateY\(var\(--foot-hide\)\)/)
  assert.match(rule, /z-index:\s*-1/)
  assert.doesNotMatch(rule, /opacity:|clip-path:|height:/,
    'the viewport clips the rows; hiding must not collapse their layout clearance')
  assert.match(chatCss, /transform:\s*translateY\(min\(var\(--foot-hide, 0px\), var\(--foot-rows-travel, 0px\)\)\)/,
    'floating navigation shares the motion but stops above input')
})
