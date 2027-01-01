import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { keepUnchangedMessages } from '../chatMessageList.js'
import { endingError, ownsRecoveryAction } from '../recoveryCard.js'

// The one-tap Resume affordance (design §2.2): a turn paused by a drain-gated
// restart (or interrupted by a crash) persists a `resumable` error note; the
// tail note renders an acknowledged lifecycle action, not an owner send.
const msgContent = readFileSync(new URL('../MsgContent.jsx', import.meta.url), 'utf8')
const chatView = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
const resumeButton = readFileSync(new URL('../ResumeButton.jsx', import.meta.url), 'utf8')
const css = readFileSync(new URL('../ChatView.css', import.meta.url), 'utf8')

// Slice ONE JSX element's own text, from its tag to the matching close of that
// tag. A source assertion about an element's props is worthless without this:
// with an unbounded `[\s\S]*?` between the tag and the prop, a DIFFERENT
// element's props further down the file satisfy the match, so "both render
// paths pass the ref" can pass with one of them not passing it at all.
// Scan the opening tag that begins at `start` (source[start] === '<'), skipping
// over quoted strings ('...', "...", `...`) and balanced { } JSX expression
// containers so that a '>' inside an arrow prop (onClick={() => ...}), a
// comparison, or a comment does NOT prematurely end the tag. Returns the index
// of the tag-closing '>' and whether the tag is self-closing ('/>').
function scanOpeningTag(source, start) {
  for (let i = start + 1, brace = 0; i < source.length; i++) {
    const c = source[i]
    if (c === '"' || c === "'" || c === '`') {
      i++
      while (i < source.length && source[i] !== c) i++
      continue
    }
    if (c === '{') { brace++; continue }
    if (c === '}') { brace--; continue }
    if (brace > 0) continue
    if (c === '/' && source[i + 1] === '>') return { gt: i + 1, selfClosing: true }
    if (c === '>') return { gt: i, selfClosing: false }
  }
  return { gt: -1, selfClosing: false }
}

function openingTagWithClass(source, className) {
  const marker = `className="${className}"`
  const markerAt = source.indexOf(marker)
  assert.ok(markerAt >= 0, `expected to find ${marker}`)
  const start = source.lastIndexOf('<', markerAt)
  assert.ok(start >= 0, `expected an opening tag before ${marker}`)
  const opening = scanOpeningTag(source, start)
  assert.notEqual(opening.gt, -1, `unterminated opening tag for ${className}`)
  const tag = source.slice(start, opening.gt + 1)
  assert.ok(tag.includes(marker), `${marker} must belong to the sliced tag`)
  return tag
}

function sliceElement(source, openTag) {
  const from = source.indexOf(openTag)
  assert.ok(from >= 0, `expected to find ${openTag}`)
  // Recover the tag name from the opening tag (e.g. '<button' -> 'button',
  // '<div\n className=...' -> 'div') so we can find its real close.
  const nameMatch = /^<\s*([A-Za-z][\w.]*)/.exec(openTag)
  assert.ok(nameMatch, `openTag must start with a tag name: ${openTag}`)
  const tagName = nameMatch[1]

  const opening = scanOpeningTag(source, from)
  assert.notEqual(opening.gt, -1, `unterminated opening tag ${openTag}`)

  if (opening.selfClosing) {
    const slice = source.slice(from, opening.gt + 1)
    assert.ok(slice.endsWith('/>'),
      `self-closing slice for ${openTag} must end with '/>'`)
    return slice
  }

  // Not self-closing: walk forward, quote/brace aware, tracking nesting of
  // same-named tags, until the matching '</tagName>' close.
  const close = `</${tagName}`
  const nestedOpen = new RegExp(`^<\\s*${tagName}[\\s/>]`)
  let depth = 1
  for (let i = opening.gt + 1, brace = 0; i < source.length; i++) {
    const c = source[i]
    if (c === '"' || c === "'" || c === '`') {
      i++
      while (i < source.length && source[i] !== c) i++
      continue
    }
    if (c === '{') { brace++; continue }
    if (c === '}') { brace--; continue }
    if (brace > 0) continue
    if (c !== '<') continue
    if (source.startsWith(close, i)) {
      depth--
      if (depth === 0) {
        const gt = source.indexOf('>', i)
        assert.notEqual(gt, -1, `unterminated close for ${openTag}`)
        const slice = source.slice(from, gt + 1)
        const tail = slice.replace(/\s+/g, ' ')
        assert.ok(tail.endsWith(`${close}>`) || tail.endsWith(`${close} >`),
          `slice for ${openTag} must end with ${close}>`)
        return slice
      }
      continue
    }
    // A nested opening tag of the same name deepens the nesting — unless it is
    // self-closing, which needs no matching close.
    if (nestedOpen.test(source.slice(i))) {
      const nested = scanOpeningTag(source, i)
      if (nested.gt !== -1 && !nested.selfClosing) depth++
    }
  }
  assert.fail(`unterminated element ${openTag}`)
}

test('MsgContent gates the Resume button on a resumable tail note', () => {
  assert.match(msgContent, /onResume/,
    'MsgContent must accept an onResume prop')
  assert.equal(ownsRecoveryAction({
    block: { type: 'error', resumable: true },
    entryIndex: 4,
    lastEntryIndex: 4,
    isLastMessage: true,
    canResume: true,
  }), true, 'the resumable visible tail owns the action')
  assert.equal(ownsRecoveryAction({
    block: { type: 'error', resumable: true },
    entryIndex: 3,
    lastEntryIndex: 4,
    isLastMessage: true,
    canResume: true,
  }), false, 'an earlier resumable block cannot own a second action')
  assert.match(resumeButton, /className="chat__resume chat__recovery-action"/)
  assert.match(
    msgContent,
    /<RecoveryActions[\s\S]*?onClick: \(\) => onResume\(\{ allowLowStorage: continueAnywayAvailable \}\)/,
    'the Resume control delegates an action without manufacturing message text',
  )
})

test('the error a reply ended with is the chat’s own until its next turn', () => {
  const error = { type: 'error', message: 'Sign in again.' }
  const broke = { role: 'assistant', blocks: [{ type: 'text', content: 'Half' }, error] }
  const said = ['side_question', 'guest_ask', 'guest_agent'].map(kind => ({ role: 'user', kind, content: 'Is Saturday free?' }))
  assert.equal(endingError([broke, { role: 'user', content: '', hidden: true }, ...said]), error)
  assert.equal(endingError([broke, { role: 'user', content: 'Again, please.' }]), null)
  assert.equal(endingError([{ role: 'assistant', blocks: [error, { type: 'text', content: 'Done.' }] }]), null)
  assert.equal(endingError([{ role: 'assistant' }]), null)
  assert.equal(endingError(said), null)
  assert.equal(endingError([]), null)
})

test('restart recovery waits for a durable run identity instead of showing a false Resume', () => {
  const resumeHook = readFileSync(new URL('../hooks/useResume.js', import.meta.url), 'utf8')
  assert.match(resumeHook, /unavailable: !hasTarget/,
    'the resume state records when a restart has not published its replacement run')
  assert.match(resumeHook, /onRefresh\(\)\s*\n\s*return false/,
    'an unavailable recovery identity refreshes without an owner-facing failure')
  assert.match(resumeButton, /resumeState\?\.unavailable \? 'Reconnecting…'/,
    'the interrupted-turn card explains the short restart handoff')
  assert.match(resumeButton, /resumeState\?\.pending \|\| resumeState\?\.unavailable/,
    'the recovery action cannot be invoked before its identity is durable')
  assert.match(chatView, /goalResumeState\.pending \|\| goalResumeState\.unavailable/,
    'the exact-Goal rail action cannot run before its identity is durable')
})

test('MsgContent memo compares onResume so a stable ref skips re-render', () => {
  assert.match(msgContent, /prev\.onResume === next\.onResume/,
    'the memo comparator must include onResume')
})

test('ChatView wires the shared live/saved recovery surface to the separate Resume transaction', () => {
  {
    const element = sliceElement(chatView, '<Reply')
    assert.match(element, /onResume=\{[^}]*handleResume\}/)
    assert.match(element, /resumeState=\{resumeState\}/)
    assert.doesNotMatch(element, /onResume=\{[^}]*doSend/)
  }
})

test('Resume button clears the 44px touch floor with press feedback', () => {
  const block = css.match(/\.chat__recovery-action\s*\{[\s\S]*?\}/)?.[0] ?? ''
  // Drawn at the card action height; on a touch screen its tap area reaches
  // past the drawn edge above and below, so a thumb still gets 44px.
  assert.match(block, /min-height:\s*var\(--card-action-height\)/,
    'the Resume button is drawn at the shared card action height')
  assert.match(block, /position:\s*relative/, 'the tap area is placed against the button')
  // Outlined: its band is placed from the padding box, inside the 1px
  // border, so it reaches one border further (cardActionSize.test.js
  // measures the 44px in Chromium).
  assert.match(css, /@media \(any-pointer: coarse\) \{\s*\.chat__recovery-action::after \{\s*content: "";\s*position: absolute;\s*(?:\/\*[^*]*\*\/\s*)?inset: calc\(-1 \* var\(--card-action-outlined-reach\)\) 0;/,
    'on a touch screen the Resume tap area reaches past the drawn button and its border')
  const tokens = readFileSync(new URL('../../../index.css', import.meta.url), 'utf8')
  const px = name => Number(tokens.match(new RegExp(`--${name}:\\s*(\\d+)px`))?.[1])
  assert.ok(px('card-action-height') + 2 * px('card-action-touch-reach') >= 44,
    'the drawn height plus the reach above and below is at least the 44px touch floor')
  assert.match(tokens, /--card-action-outlined-reach:\s*calc\(var\(--card-action-touch-reach\) \+ 1px\)/,
    'an outlined action reaches one 1px border further')
  assert.match(block, /background:\s*var\(--btn-fill\b/,
    'Resume carries the neutral button fill so it reads as the primary action')
  assert.match(block, /font-weight:\s*6\d\d/,
    'Resume has a bold label, so primary differs from the outline action without colour')
  assert.match(css, /\.chat__recovery-action:active:not\(:disabled\)\s*\{\s*transform:\s*scale\(0\.97\)/,
    'the Resume button has :active press feedback')
})

test('ChatView routes both offscreen attention nudges through the controller', () => {
  assert.match(chatView, /hasPendingResume/,
    'ChatView detects a tail resumable pause/park block')
  assert.match(chatView, /const pendingResumeBlock = hasUnloadedNewer \? null : tailResumableBlock\(recoveryMessages\)/,
    'the recovery cue uses the same superseded pause projection as the visible transcript, '
    + 'and a window detached from the latest message has no tail to resume')
  assert.match(chatView, /hasPendingResume && resumeCardOffscreen/,
    'the nudge shows only when the resume card is offscreen')
  assert.match(chatView, /Turn paused — tap to resume/,
    'the non-park nudge copy names the pause')
  assert.match(chatView, /Queued to retry/,
    'an automatic park nudge names the queued outcome')
  assert.match(chatView, /Ready to retry — availability unconfirmed/,
    'an elapsed manual park offers a retry without claiming restored quota')
  assert.match(
    openingTagWithClass(chatView.slice(chatView.indexOf('{questionNudgeShown && (')), 'chat__question-nudge'),
    /revealPendingQuestion\(pendingQuestionEl\)/,
    'the question nudge reveals the card from its top through the scroll controller',
  )
  assert.match(
    openingTagWithClass(chatView, 'chat__question-nudge chat__resume-nudge'),
    /revealConversationTail/,
    'the resume nudge routes through the scroll controller',
  )
  assert.doesNotMatch(chatView, /scrollIntoView/,
    'nearest-element scrolling can strand either primary action behind the composer')
  assert.doesNotMatch(css, /\.chat__resume-nudge[^{}]*\{/,
    'the resume nudge is drawn as the question nudge, with no look of its own')
})

test('floating composer controls share the keyboard-safe activation contract', () => {
  const controls = [
    ['chat__question-nudge', /revealPendingQuestion\(/],
    ['chat__question-nudge chat__resume-nudge', /revealConversationTail/],
    ['chat__jump-latest', /followLatest/],
  ]
  for (const [className, action] of controls) {
    const tag = openingTagWithClass(chatView, className)
    assert.match(tag, /\{\.\.\.composerAdjacentActionProps\(/,
      `${className} must use the shared composer-adjacent interaction policy`)
    assert.match(tag, /activateOnTouchEnd:\s*true/,
      `${className} can move before a delayed click, so it must activate at touchend`)
    assert.match(tag, action,
      `${className} must keep its existing action`)
  }
})

test('viewport-derived nudges never participate in footer geometry', () => {
  const layer = sliceElement(chatView, '<div className="chat__offscreen-nudges">')
  assert.match(layer, /className="chat__question-nudge"/,
    'the question cue belongs to the geometry-neutral layer')
  assert.match(layer, /className="chat__question-nudge chat__resume-nudge"/,
    'the resume cue shares the same geometry owner')
  const order = ['jumpToLatestVisible', 'resumeNudgeShown', 'blockNudgeShown', 'questionNudgeShown', 'ownerRequestNudgeShown']
    .map(shown => layer.indexOf(`{${shown} && (`))
  assert.ok(order[0] >= 0 && order.every((at, i) => i === 0 || at > order[i - 1]),
    'the question cues sit last, nearest the composer')

  const layerCss = css.match(/\.chat__offscreen-nudges\s*\{[\s\S]*?\}/)?.[0] ?? ''
  assert.doesNotMatch(layerCss, /position:\s*absolute|bottom:/,
    'the cue uses the shared floating stack instead of overlapping sibling cards')
  assert.match(layerCss, /width:\s*min\(100%,\s*var\(--chat-footer-width\)\)/,
    'the cue stays inside the composer column')
  assert.match(layerCss, /pointer-events:\s*none/,
    'the overlay lane itself must not block transcript interaction')

  const stackCss = css.match(/\.chat__floating-actions\s*\{[\s\S]*?\}/)?.[0] ?? ''
  assert.match(stackCss, /position:\s*absolute/,
    'the shared parent keeps every cue outside measured footer geometry')
  assert.match(
    stackCss,
    /bottom:\s*calc\(100% - var\(--chat-foot-pad-block\) \+ var\(--chat-foot-card-gap\)\)/,
    'the transient stack stays geometry-neutral, one gap above the foot’s first row',
  )

  const nudgeCss = css.match(
    /\n\.chat__question-nudge\s*\{[\s\S]*?\}/,
  )?.[0] ?? ''
  assert.match(nudgeCss, /margin:\s*0 auto/,
    'the absolute lane, not a flow margin, owns nudge placement')
  assert.doesNotMatch(nudgeCss, /margin:\s*0 auto 8px/,
    'a viewport-derived nudge cannot reserve footer height')
})

test('both attention nudges observe a node published by the card, not a lookup', () => {
  // The nudges track a card that changes DOM node mid-turn: the live streaming
  // surface renders the pending question while the turn runs, the durable
  // message row renders it once the turn parks. A querySelector taken when the
  // observer binds cannot see that swap, so the observer was left on a detached
  // node — and with the turn parked awaiting the answer nothing re-renders, so
  // the pill stuck forever. Node identity has to be the hook's input.
  assert.doesNotMatch(chatView, /querySelectorAll\('\.qcard|querySelectorAll\('\.chat__resume/,
    'neither nudge may locate its card by query')
  assert.match(chatView, /const \[pendingQuestionEl, pendingQuestionRef\] = useNudgeTargetRef\(\)/,
    'the pending question card publishes its node through a callback ref')
  assert.match(chatView, /useOffscreenNudge\(\s*scrollRef, !hidden && hasPendingQuestion, pendingQuestionEl,/,
    'the question nudge observes the published node')
  assert.match(chatView, /const \[resumeCardEl, resumeCardRef\] = useNudgeTargetRef\(\)/,
    'the resume card publishes its node the same way — no parallel mechanism')
  assert.match(chatView, /useOffscreenNudge\(\s*scrollRef, !hidden && hasPendingResume, resumeCardEl,/,
    'the resume nudge observes the published node')

  // BOTH render paths must publish through the SAME ref so the live→durable
  // handoff reaches the observer as an ordinary node swap. Each element is
  // sliced to its OWN text first: an unbounded wildcard between the tag and the
  // prop lets one call site satisfy both patterns, which makes deleting the
  // refs from the shared live/saved reply — the reported bug — undetectable.
  const replyElement = sliceElement(chatView, '<Reply')
  assert.match(replyElement, /pendingQuestionRef=\{pendingQuestionRef\}/,
    'all live and saved replies must publish the pending question through the shared ref')
  assert.match(replyElement, /resumeCardRef=\{resumeCardRef\}/,
    'all live and saved replies must publish the resume card through the shared ref')
  // One reply boundary forwards both publishers straight to the block renderer.
  const reply = readFileSync(new URL('../AssistantReply.jsx', import.meta.url), 'utf8')
  // (Its rows, not the copy inside a finished reply's block of work, which
  // never holds a card.)
  const replyBody = sliceElement(reply.slice(reply.indexOf('data-active-assistant')), '<MsgContent')
  for (const prop of ['pendingQuestionRef', 'resumeCardRef']) {
    assert.match(replyBody, new RegExp(`${prop}=\\{${prop}\\}`),
      `the reply renderer must forward ${prop} directly to the block renderer`)
  }
  // Only the card that actually blocks the turn registers: an answered question
  // or a scrolled-back history card is not somewhere to send the owner back to.
  assert.match(msgContent, /pendingCardRef=\{answerable \? pendingQuestionRef : undefined\}/,
    'only the answerable tail question publishes its node')
  // ONE publisher per ref. The same pure tail-owner decision gates both the
  // action and its card ref, so a historical block cannot null the shared slot.
  assert.match(msgContent, /cardRef=\{recoveryOwner \? resumeCardRef : undefined\}/,
    'only the TAIL resumable note publishes the complete recovery card')
  const questionCard = readFileSync(new URL('../QuestionCard.jsx', import.meta.url), 'utf8')
  const qcard = sliceElement(questionCard, '<div\n      className={`qcard')
  assert.match(qcard, /ref=\{answered \? (null|undefined) : pendingCardRef\}/,
    'a submitted card retires itself from the cue')
})

test('ariaStatus announces the recovery state instead of "Response ready."', () => {
  assert.match(chatView, /Turn paused — Resume available\./,
    'a paused turn announces the recovery state, not readiness')
  assert.match(chatView, /Next retry check \$\{label\}\./,
    'an automatic park announces the bounded retry check')
  assert.match(chatView, /Ready to retry; availability is not confirmed\./,
    'an elapsed manual park announces a retry, not restored quota')
  assert.match(chatView, /recoveryStatus: resumeStatus/,
    'the shared current-work announcement receives recovery before its ready fallback')
})

test('message equality compares the error-card fields (stale-red-card guard)', () => {
  // A warm DB refresh can deliver a message differing ONLY in the error-card
  // fields (boot reconcile stamps resumable + a pause descriptor onto an
  // existing drain note). If equality ignores them, commitMessages skips
  // setMessages and a stale red card stays on screen until a remount. The
  // refreshed JSON object must therefore compare unequal.
  const oldRows = [{
    role: 'assistant', content: '',
    blocks: [{ type: 'error', message: 'Interrupted', resumable: false }],
  }]
  const recoveredRows = [{
    role: 'assistant', content: '',
    blocks: [{
      type: 'error', message: 'Paused', resumable: true,
      pause: { kind: 'rate_limit', resets_at: '2026-07-15T00:00:00Z' },
    }],
  }]
  assert.equal(keepUnchangedMessages(oldRows, recoveredRows), recoveredRows)
})


test('Resume stays compact at the trailing edge of its card, like a question Submit', () => {
  assert.match(resumeButton, /className="chat__resume chat__recovery-action"/)
  const bar = css.match(/\n\.chat__recovery-actionbar\s*\{[\s\S]*?\}/)?.[0] ?? ''
  assert.match(bar, /display:\s*flex/, 'a flex row never stretches the button across the card')
  assert.match(bar, /justify-content:\s*flex-end/)
  const action = css.match(/\n\.chat__recovery-action\s*\{[\s\S]*?\}/)?.[0] ?? ''
  assert.match(action, /min-width:\s*var\(--card-action-min-width\)/)
  assert.match(action, /max-width:\s*100%/)
})

test('runtime-only refresh waits for Resume acknowledgement without blocking transcript reconciliation', () => {
  const runtimeRead = chatView.slice(
    chatView.indexOf('const refreshRuntimeState ='),
    chatView.indexOf('const reconcileRuntimeState ='),
  )
  assert.match(runtimeRead, /resumeRequestRef\.current\?\.chatId === String\(chatId\)/)
  assert.ok(runtimeRead.indexOf('resumeRequestRef.current') < runtimeRead.indexOf('inspectRuntimeSnapshot(data)'))
  const transcriptRead = chatView.slice(
    chatView.indexOf('const fetchMessages ='),
    chatView.indexOf('const settleAmbiguousSendConfirmation ='),
  )
  assert.doesNotMatch(transcriptRead, /resumeRequestRef/)
})

test('Resume from a window detached from the latest message installs that message first', () => {
  const sendResume = chatView.match(/const sendResume = useCallback\(async[\s\S]*?\n  \]\)/)?.[0] || ''
  assert.match(sendResume,
    /const latestFailure = await installLatestBeforeSend\(\)\s*if \(latestFailure\) throw new Error\(latestFailure\)/,
    'the transcript card and the Goal rail resume through sendResume, so its started rows '
    + 'and stream must land at the real tail, as a composer send does')
  assert.ok(sendResume.indexOf('installLatestBeforeSend()') < sendResume.indexOf('sendRecoveryResume('),
    'the latest message is installed before the resume request is sent')
})

test('Every turn-starting path installs the latest message first and says why when it cannot', () => {
  const install = chatView.match(/const installLatestBeforeSend = useCallback\(async[\s\S]*?\n  \}, \[/)?.[0] || ''
  assert.match(install, /LATEST_STILL_LOADING_MESSAGE : LATEST_LOAD_FAILED_MESSAGE/,
    'a concurrent load and a failed load each get their own reason')
  for (const [name, start] of [
    ['composer send', 'const doSend = useCallback('],
    ['owner-request answers', 'const submitOwnerAnswers = useCallback('],
    ['queue continuation', 'async function handleSendQueue('],
    ['steer', 'async function steerRows('],
  ]) {
    const at = chatView.indexOf(start)
    assert.ok(at >= 0, `${name} exists`)
    const body = chatView.slice(at, at + 4000)
    assert.match(body, /await installLatestBeforeSend\(\)/, `${name} installs the latest message first`)
  }
})

test('Installing the latest page cancels history pages still loading in either direction', () => {
  const follow = chatView.match(/const followLatestIncludingUnloaded = useCallback\(async[\s\S]*?\n  \]\)/)?.[0] || ''
  const install = follow.indexOf('applyMessagesToView(latest.messages')
  for (const pageRef of ['newerPageRef', 'olderPageRef']) {
    const cancel = follow.indexOf(`cancelOlderPageWork({\n      pageRef: ${pageRef},`)
    assert.ok(cancel >= 0 && cancel < install,
      `${pageRef} work is cancelled before the latest page replaces the window, `
      + 'so no batch of the old window lands on top of the latest messages')
  }
})
