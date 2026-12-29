import { readFileSync } from 'node:fs'
import { text } from 'node:stream/consumers'
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { prerenderToNodeStream } from 'react-dom/static'
import { mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { upsertTerminalErrorItem } from '../streamReducers.js'
import { ownsRecoveryAction } from '../recoveryCard.js'
import { isProviderLimitPause, pauseTiming } from '../resetTime.js'
import { isResourcePause, resourcePausePresentation } from '../waitingPresentation.js'

const vite = await createSsrRenderServer()
const { default: ErrorCard, LimitTimes } = await vite.ssrLoadModule(
  '/src/components/ChatView/ErrorCard.jsx',
)
const {
  canContinuePastResourceFloor,
  canStartRefusalFreshSession,
  refusalActionSentence,
} = await vite.ssrLoadModule('/src/components/ChatView/ErrorCard.jsx')
const { default: MsgContent } = await vite.ssrLoadModule(
  '/src/components/ChatView/MsgContent.jsx',
)
const { default: MessageCopyButton } = await vite.ssrLoadModule(
  '/src/components/ChatView/MessageCopyButton.jsx',
)

after(() => vite.close())
afterEach(unmountAll)

test('new, legacy, and unknown provider timestamps keep check and reset distinct', () => {
  const check = '2035-03-06T08:45:00Z'
  const reset = '2035-05-20T11:05:00Z'
  assert.deepEqual(pauseTiming({ kind: 'limit', check_at: check, resets_at: reset }), {
    checkAt: check, resetAt: reset,
  })
  assert.deepEqual(pauseTiming({ kind: 'limit', check_at: check }), {
    checkAt: check, resetAt: null,
  })
  assert.deepEqual(pauseTiming({ kind: 'limit', resets_at: check }), {
    checkAt: check, resetAt: null,
  })
  assert.deepEqual(pauseTiming({ kind: 'limit', check_at: 'bad', resets_at: reset }), {
    checkAt: null, resetAt: null,
  })
})

test('real producer limit kinds and legacy limit retain rate-limit recovery', () => {
  for (const kind of ['usage_limit', 'rate_limit', 'limit']) {
    assert.equal(isProviderLimitPause({ kind }), true)
    const block = {
      type: 'error', resumable: true,
      pause: { kind, check_at: '2099-09-14T12:00:00Z' },
    }
    const html = renderToStaticMarkup(createElement(MsgContent, {
      msg: { role: 'assistant', content: '', blocks: [block] },
      isLastMsg: true, onResume() {}, onAutoResumeChange() {},
      autoResumeAvailable: true,
    }))
    assert.match(html, /Provider limit reached/)
    assert.match(html, /Reset time unknown/)
    assert.match(html, />Auto-continue<\/label>/)
    assert.match(html, />Try now<\/button>/)
  }
  for (const kind of ['memory', 'storage', 'model_capacity', 'restart']) {
    assert.equal(isProviderLimitPause({ kind }), false)
  }
})

test('provider date beyond bounded check remains separate and elapsed checks do not prove usage', () => {
  const check = '2035-03-06T08:45:00Z'
  const reset = '2035-05-20T11:05:00Z'
  const block = { type: 'error', pause: { kind: 'limit', check_at: check, resets_at: reset } }
  const html = renderToStaticMarkup(createElement(ErrorCard, { block, resetElapsed: true }))
  assert.match(html, /Ready to retry/)
  assert.match(html, /<span>Resets <b>20th May 2035/)
  assert.doesNotMatch(html, /Usage is available again|at the reset/)

  const unknown = renderToStaticMarkup(createElement(ErrorCard, {
    block: { ...block, pause: { kind: 'limit', check_at: check } },
  }))
  assert.match(unknown, /Reset time unknown/)
  assert.match(unknown, /Next check <b>6th Mar 2035/)
  const legacy = renderToStaticMarkup(createElement(ErrorCard, {
    block: { ...block, pause: { kind: 'limit', resets_at: check } },
  }))
  assert.match(legacy, /Reset time unknown/)

  const past = new Date(Date.now() - 3 * 86400000).toISOString()
  const pastReset = renderToStaticMarkup(createElement(ErrorCard, {
    block: { ...block, pause: { kind: 'limit', check_at: check, resets_at: past } },
    resetElapsed: true,
  }))
  assert.match(pastReset, /Was due to reset </, 'a passed reset is not a promise that usage is back')
  assert.doesNotMatch(pastReset, /Usage is available again|Reset time unknown|>Resets/)
})

test('resource and model-capacity checks never claim provider quota resets', () => {
  const check_at = '2099-09-14T12:00:00Z'
  for (const kind of ['memory', 'storage', 'processes', 'model_capacity']) {
    const block = { type: 'error', pause: { kind, check_at } }
    const html = renderToStaticMarkup(createElement(ErrorCard, { block }))
    assert.doesNotMatch(html, /Resets |Reset time unknown|Rate limit/)
    if (kind === 'model_capacity') assert.match(html, /Trying again/)
  }
})

test('retry clocks and embedded arming use check_at, never the provider reset', () => {
  assert.match(chatView, /resetDeadlineState\(pendingLimitCheckAt\)/)
  assert.match(chatView, /resetDeadlineDelay\(pendingLimitCheckAt\)/)
  assert.match(chatView, /armedEmbeddedResetRef\.current = pendingLimitCheckAt/)
  assert.match(chatView, /enabled: Boolean\(pendingLimitPark && pendingLimitProvider\)/)
  assert.doesNotMatch(chatView, /resetDeadline(?:State|Delay)\(pendingLimitResetAt\)/)
})

for (const autoResumeEnabled of [true, false]) {
  test(`future limit exposes an explicit retry with auto-continue ${autoResumeEnabled}`, () => {
    const html = renderToStaticMarkup(createElement(MsgContent, {
      msg: { role: 'assistant', content: '', blocks: [{
        type: 'error', message: '', resumable: true,
        pause: { kind: 'limit', resets_at: '2099-09-14T12:00:00Z' },
      }] },
      isLastMsg: true, onResume() {}, limitResetElapsed: false,
      autoResumeEnabled, autoResumeAvailable: true, onAutoResumeChange() {},
    }))
    assert.match(html, />Try now<\/button>/)
  })
}

for (const [label, overrides, kind] of [
  ['historical card', { isLastMsg: false }, 'limit'],
  ['memory wait', {}, 'memory'],
  ['storage wait', {}, 'storage'],
  ['process wait', {}, 'processes'],
]) {
  test(`early retry does not bypass ${label} ownership`, () => {
    const html = renderToStaticMarkup(createElement(MsgContent, {
      msg: { role: 'assistant', content: '', blocks: [{
        type: 'error', message: '', resumable: true,
        pause: { kind, resets_at: '2099-09-14T12:00:00Z' },
      }] },
      isLastMsg: true, onResume() {}, autoResumeEnabled: true,
      ...overrides,
    }))
    assert.doesNotMatch(html, /class="chat__resume /)
  })
}

// Provider-limit parking (design §2.4): a limit-killed turn persists an error
// block carrying a single `pause` descriptor ({kind, resets_at?}), which
// renders as one calm queued/paused recovery card. That one
// field must survive all three client seams: the live stream reducer,
// promote-to-block, and the shared ErrorCard renderer. MsgContent owns the
// block tree for BOTH persisted and live data, so those sources cannot diverge.
const msgContent = readFileSync(new URL('../MsgContent.jsx', import.meta.url), 'utf8')
const recoveryActions = readFileSync(new URL('../RecoveryActions.jsx', import.meta.url), 'utf8')
const streamingMessage = readFileSync(new URL('../AssistantReply.jsx', import.meta.url), 'utf8')
const errorCard = readFileSync(new URL('../ErrorCard.jsx', import.meta.url), 'utf8')
const resetTime = readFileSync(new URL('../resetTime.js', import.meta.url), 'utf8')
const promotion = readFileSync(new URL('../streamPromotion.js', import.meta.url), 'utf8')
const css = readFileSync(new URL('../ChatView.css', import.meta.url), 'utf8')
const chatView = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
const shell = readFileSync(new URL('../../Shell/Shell.jsx', import.meta.url), 'utf8')
const shellChatRunLifecycle = readFileSync(
  new URL('../../Shell/useShellChatRunLifecycle.js', import.meta.url),
  'utf8',
)
const chatSettingsPanel = readFileSync(new URL('../ChatSettingsPanel.jsx', import.meta.url), 'utf8')
const continuationCard = readFileSync(
  new URL('../ContinuationCard.jsx', import.meta.url), 'utf8',
)
const settingsView = readFileSync(
  new URL('../../SettingsView/SettingsView.jsx', import.meta.url), 'utf8',
)
const waitingChip = readFileSync(new URL('../WaitingChip.jsx', import.meta.url), 'utf8')

test('the rendered limit card explains automatic and early recovery states', () => {
  const block = {
    type: 'error',
    message: '',
    pause: { kind: 'limit', resets_at: '2035-09-04T09:00:00Z' },
  }
  const automatic = renderToStaticMarkup(createElement(ErrorCard, {
    block,
    autoResume: true,
  }))
  assert.match(automatic, /Waiting for provider/)
  assert.doesNotMatch(automatic, /continues on its own/, 'a retry is not a guaranteed continuation')
  assert.doesNotMatch(automatic, /Added credits|check again|Next check/)
  // Legacy resets_at is the check time, so the reset is unknown: one note says so.
  assert.match(automatic, /Reset time unknown<\/span> <span>Next retry <b>4th Sep 2035/)
  assert.doesNotMatch(automatic, /Your work is s/, 'the card says when, not that the work is saved')
  const queuedHtml = renderToStaticMarkup(createElement(ErrorCard, {
    block: { ...block, message: 'raw', pause: { kind: 'limit', check_at: '2035-03-06T08:45:00Z', resets_at: '2035-03-06T08:45:00Z' } },
    autoResume: true,
    recoveryCredit: { label: 'Paid extra usage is available' },
  }))
  assert.match(queuedHtml, /chat__text--queued/)
  assert.match(queuedHtml, /Resets <b>/)
  assert.doesNotMatch(queuedHtml, /Next retry|Reset time unknown/, 'one moment is named once')
  assert.match(queuedHtml, /Paid extra usage is available\./)
  assert.ok(queuedHtml.lastIndexOf('Technical details') > queuedHtml.lastIndexOf('chat__error-status'))
  const differs = renderToStaticMarkup(createElement(ErrorCard, {
    block: { type: 'error', pause: { kind: 'limit', check_at: '2035-03-06T08:45:00Z', resets_at: '2035-05-20T11:05:00Z' } },
    autoResume: true,
  }))
  assert.match(differs, /Resets <b>20th May 2035[^<]*<\/b><\/span> <span>Next retry <b>6th Mar 2035/)

  const manual = renderToStaticMarkup(createElement(ErrorCard, {
    block,
    autoResume: false,
  }))
  assert.match(manual, /Reset time unknown<\/span> <span>Next check </)
  assert.doesNotMatch(manual, /Next retry/, 'nothing retries while auto-continue is off')

  const withCredits = renderToStaticMarkup(createElement(ErrorCard, {
    block,
    autoResume: false,
    recoveryCredit: { label: 'Paid extra usage is available' },
  }))
  assert.match(withCredits, /Paid extra usage is available/)
  assert.match(withCredits, /Continuing now may use it/)

  const spendsLater = renderToStaticMarkup(createElement(ErrorCard, {
    block, autoResume: true, resetElapsed: true, recoveryCredit: { label: 'Paid extra usage is available' },
  }))
  assert.match(spendsLater, /Paid extra usage is available/, 'an elapsed check never hides that a retry may cost money')

  const elapsed = renderToStaticMarkup(createElement(ErrorCard, {
    block: { ...block, pause: { kind: 'limit', resets_at: '2026-09-04T09:00:00Z' } },
    autoResume: false,
    resetElapsed: true,
  }))
  assert.match(elapsed, /Ready to retry/)
  assert.match(elapsed, /Reset time unknown/, 'an elapsed check does not prove usage is back')
  assert.doesNotMatch(elapsed, /Next check/, 'a check in the past is not called next')
})

test('a restart pause promises continuation only until it falls back to manual', () => {
  const block = {
    type: 'error', message: 'Paused for a platform update.', resumable: true,
    pause: { kind: 'restart' },
  }
  const planned = renderToStaticMarkup(createElement(ErrorCard, { block }))
  assert.match(planned, /continue automatically when the restart is complete/)

  const manual = renderToStaticMarkup(createElement(ErrorCard, {
    block: { ...block, pause: { kind: 'restart', manual: true } },
  }))
  assert.match(manual, /Your work is saved\. Resume to continue\./)
  assert.doesNotMatch(manual, /continue automatically/)
})

test('a busy selected-model card explains its short automatic retry', (t) => {
  const previousWindow = globalThis.window
  globalThis.window = { location: { href: 'https://mobius.test/' } }
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window
    else globalThis.window = previousWindow
  })
  const html = renderToStaticMarkup(createElement(ErrorCard, {
    block: {
      type: 'error',
      message: 'Selected model is at capacity. Please try a different model.',
      pause: { kind: 'model_capacity', resets_at: '2099-09-14T12:00:00Z' },
    },
  }))
  assert.match(html, /Trying again/)
  assert.match(html, /up to five times/)
  assert.match(html, /choose another model/)
  assert.doesNotMatch(html, /Paid extra usage|Auto-continue/)
})

test('an exhausted busy-model card stops promising retries and offers Resume', () => {
  const html = renderToStaticMarkup(createElement(MsgContent, {
    msg: { role: 'assistant', content: '', blocks: [{
      type: 'error', resumable: true,
      message: 'The selected model is still busy after five automatic retries.',
      pause: { kind: 'model_capacity_exhausted' },
    }] },
    isLastMsg: true,
    onResume() {},
  }))
  assert.match(html, /Model still busy/)
  assert.match(html, /Five automatic retries were used/)
  assert.match(html, />Resume<\/button>/)
  assert.doesNotMatch(html, /Trying again/)
})

const refusalBlock = {
  type: 'error', resumable: true,
  message: 'API Error: safeguards flagged this message. Details: `[category]`',
  pause: { kind: 'provider_refusal', provider: 'claude' },
}

function withWindow(t) {
  const previousWindow = globalThis.window
  globalThis.window = { location: { href: 'https://mobius.test/' } }
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window
    else globalThis.window = previousWindow
  })
}

test('a provider refusal offers moves that change the request, never a timed retry', (t) => {
  withWindow(t)
  const html = renderToStaticMarkup(createElement(MsgContent, {
    msg: { role: 'assistant', content: '', blocks: [refusalBlock] },
    isLastMsg: true,
    onResume() {},
    onChooseModel() {},
    onRefusalFreshSession() {},
  }))
  assert.match(html, /This model declined to continue/)
  assert.match(html, /usually fails again/)
  assert.match(html, />Switch model<\/button>/)
  assert.match(html, />Start fresh session<\/button>/)
  assert.match(html, />Resume<\/button>/)
  // The provider's raw report stays available but is not the headline.
  assert.match(html, /Technical details/)
  assert.doesNotMatch(html, /Trying again|auto-continue|role="alert"/)
})

test('a refusal card away from the transcript tail offers no actions', (t) => {
  withWindow(t)
  const html = renderToStaticMarkup(createElement(MsgContent, {
    msg: { role: 'assistant', content: '', blocks: [refusalBlock] },
    isLastMsg: false,
    onResume() {},
    onChooseModel() {},
    onRefusalFreshSession() {},
  }))
  assert.match(html, /This model declined to continue/)
  assert.doesNotMatch(html, /Switch model<\/button>|Start fresh session<\/button>|>Resume</)
})

function withPathname(t, pathname) {
  const previousLocation = globalThis.location
  globalThis.location = { pathname }
  t.after(() => {
    if (previousLocation === undefined) delete globalThis.location
    else globalThis.location = previousLocation
  })
}

// ChatView passes the fresh-session action only through this gate, because
// POST /compact is owner lifecycle control: a chat embed or a shared-workspace
// guest gets a 403, so the button would only ever produce an error.
function refusalCardFor(viewer) {
  const freshSession = canStartRefusalFreshSession({ embedded: viewer.embedded })
  return renderToStaticMarkup(createElement(MsgContent, {
    msg: { role: 'assistant', content: '', blocks: [refusalBlock] },
    isLastMsg: true,
    onResume() {},
    onChooseModel: viewer.showPicker ? () => {} : undefined,
    onRefusalFreshSession: freshSession ? () => {} : undefined,
  }))
}

test('the owner is offered a fresh session after a refusal, and the copy says so', (t) => {
  withWindow(t)
  withPathname(t, '/shell/')
  assert.equal(canStartRefusalFreshSession(), true)
  const html = refusalCardFor({ embedded: false, showPicker: true })
  assert.match(html, />Start fresh session<\/button>/)
  assert.match(html, /Switch model, then Resume, or start a fresh session from a summary of this chat\./)
})

for (const [viewer, pathname, embedded] of [
  ['an embedded chat', '/shell/', true],
  ['a shared-workspace guest', '/shell/shared', false],
]) {
  test(`${viewer} is never offered a fresh session it cannot start`, (t) => {
    withWindow(t)
    withPathname(t, pathname)
    assert.equal(canStartRefusalFreshSession({ embedded }), false)
    const html = refusalCardFor({ embedded, showPicker: true })
    assert.doesNotMatch(html, /Start fresh session|fresh session/)
    assert.match(html, />Switch model<\/button>/)
    assert.match(html, /Your work is saved\. Switch model, then Resume\./)
  })
}

test('a refusal card with no moves on offer promises none', (t) => {
  withWindow(t)
  withPathname(t, '/shell/shared')
  const html = refusalCardFor({ embedded: true, showPicker: false })
  assert.doesNotMatch(html, /Switch model|fresh session/)
  assert.match(html, /usually fails again\. Your work is saved\.<\/div>/)
})

test('the refusal sentence names exactly the offered actions', () => {
  assert.equal(refusalActionSentence({}), '')
  assert.equal(refusalActionSentence({ switchModel: true }), 'Switch model, then Resume.')
  assert.equal(refusalActionSentence({ freshSession: true }), 'Start a fresh session from a summary of this chat.')
  assert.match(refusalActionSentence({ switchModel: true, freshSession: true }), /^Switch model.*fresh session/)
})

test('the one block renderer owns ErrorCard for both active sources', () => {
  // The live/catch-up surface once hardcoded a red "Error" card, so a benign
  // pause flashed red until promotion. AssistantReply owns the stable
  // source rows and delegates all blocks to MsgContent.
  assert.match(msgContent, /import ErrorCard(?:, \{[^}]*\})? from '\.\/ErrorCard\.jsx'/,
    'MsgContent must consume the shared ErrorCard')
  assert.match(streamingMessage, /import MsgContent from '\.\/MsgContent\.jsx'/,
    'the active row shell must delegate both DB and live payloads to MsgContent')
  assert.doesNotMatch(streamingMessage, /import (ErrorCard|ToolBlock|QuestionCard)/,
    'the active row shell must not grow a second block renderer')
  assert.doesNotMatch(streamingMessage, /chat__error-label/,
    'the live surface must not hand-roll its own error card body')
  assert.doesNotMatch(msgContent, /chat__error-label/,
    'the persisted surface must not hand-roll its own error card body')
})

test('streamItemToBlock carries the pause descriptor through promote', () => {
  assert.match(
    promotion,
    /item\.pause \? \{ pause: item\.pause \}/,
    'promote must carry the whole pause descriptor — the card would vanish otherwise',
  )
  assert.match(
    promotion,
    /item\.resumable \? \{ resumable: true \}/,
    'promote must carry resumable (the one-tap Resume gate)',
  )
  assert.doesNotMatch(promotion, /parked_until|park_reason|pause_kind/,
    'the old flat park fields must be gone from the promote seam')
})

test('the live stream reducer carries the pause descriptor', () => {
  const block = upsertTerminalErrorItem([], {
    message: 'Usage limit reached.',
    resumable: true,
    pause: { kind: 'limit', resets_at: '2026-08-24T09:00:00Z' },
  })[0]
  assert.deepEqual(block, {
    type: 'error',
    message: 'Usage limit reached.',
    resumable: true,
    pause: { kind: 'limit', resets_at: '2026-08-24T09:00:00Z' },
  }, 'a live limit note must render as the pause card before promote too')
})

test('the parked card has styling distinct from a plain error', () => {
  assert.match(css, /\.chat__text--parked\s*\{/,
    'a .chat__text--parked style must exist (wait state, not failure)')
  assert.match(css, /\.chat__recovery-title\s*\{/,
    'the authoritative recovery outcome has its own hierarchy')
})

test('the rate-limit card keeps automatic recovery and an explicit early retry', async () => {
  assert.match(msgContent, /recoveryOwner && parked && !modelCapacity\s+&& autoResumeAvailable && !!onAutoResumeChange/,
    'the action must require the tail resumable rate-limit state')
  for (const enabled of [false, true]) {
    const card = createElement(MsgContent, {
      msg: { role: 'assistant', blocks: [{ type: 'error', resumable: true, message: 'raw', pause: { kind: 'usage_limit' } }] },
      isLastMsg: true, onResume() {}, onAutoResumeChange() {}, autoResumeAvailable: true, autoResumeEnabled: enabled,
      handoff: enabled ? { kind: 'automatic' } : null,
    })
    const html = await text((await prerenderToNodeStream(card)).prelude)
    assert.match(html, new RegExp(`<div class="chat__limit-options"><details[\\s\\S]*?</details><div class="chat__auto-continue"><label for="([^"]+)">Auto-continue</label>[\\s\\S]*?role="switch" aria-checked="${enabled}"[^>]*id="\\1"`),
      'the persistent policy shares the Technical details row, in the same place on or off')
  }
  const earlyRetry = renderToStaticMarkup(createElement(MsgContent, {
    msg: { role: 'assistant', blocks: [{ type: 'error', resumable: true, pause: { kind: 'usage_limit' } }] },
    isLastMsg: true, onResume() {}, handoff: { kind: 'automatic' },
  }))
  assert.match(earlyRetry, /class="chat__resume chat__recovery-action"/,
    'manual continuation remains available when credits restore usage early')
  assert.match(errorCard, /Continuing now may use it/,
    'paid recovery makes potential provider charges explicit')
  assert.doesNotMatch(msgContent + recoveryActions, /<Switch/,
    'the switch sits in the card\'s options row, never among its actions')
  assert.match(css, /\.chat__recovery-actions\s*\{/,
    'the in-card action has a dedicated layout')
  assert.doesNotMatch(settingsView, /auto_resume_on_limit|Auto.?resume/i,
    'the removed global automatic option must not reappear in Settings')
  assert.match(chatSettingsPanel, /Automatically continue<br \/>after usage limits/,
    'the paid-usage policy remains manageable in chat settings')
  assert.doesNotMatch(chatSettingsPanel, /Continue after planned restarts/,
    'restart continuation is always on and exposes no toggle')
  assert.doesNotMatch(chatSettingsPanel, /On for this chat|Off for this chat/,
    'the switch color communicates state without redundant state copy')
  assert.match(chatSettingsPanel, /className="chat-policy-switch"/,
    'the settings surface uses the same full-size black/purple switch treatment')
  assert.match(css, /\.chat-policy-switch button\[role="switch"\]\[data-state="checked"\]/,
    'the chat switch restores the SDK checked track after the button reset')
})

test('only the visible tail block owns recovery controls', () => {
  const block = { type: 'error', resumable: true, pause: { resets_at: 'later' } }
  const context = {
    block,
    lastEntryIndex: 3,
    isLastMessage: true,
    canResume: true,
  }
  assert.equal(ownsRecoveryAction({ ...context, entryIndex: 2 }), false)
  assert.equal(ownsRecoveryAction({ ...context, entryIndex: 3 }), true)
  assert.equal(
    ownsRecoveryAction({ ...context, entryIndex: 3, questionOwnsTurn: true }),
    false,
    'an unanswered question owns the turn ahead of a resumable tail pause',
  )
  assert.equal(ownsRecoveryAction({ ...context, entryIndex: 3, isLastMessage: false }), false)
  assert.equal(ownsRecoveryAction({ ...context, entryIndex: 3, canResume: false }), false)
})

test('continuations render as product markers, not user bubbles', () => {
  assert.match(msgContent, /isContinuationMessage\(msg\)/,
    'legacy automatic and current continuation rows share the marker branch')
  assert.match(msgContent, /<ContinuationCard msg=\{msg\}/,
    'manual, restart, and limit continuations share the marker renderer')
  assert.match(continuationCard, /Resumed manually/)
  assert.match(continuationCard, /restart: 'Server restarted'/)
  assert.match(continuationCard, /Retry check due — trying the provider again/)
  assert.match(msgContent, /onClick: \(\) => onResume\(\{ allowLowStorage: continueAnywayAvailable \}\)/,
    'Resume delegates the lifecycle action instead of manufacturing owner text')
  assert.match(chatView, /const markerRow = isContinuationMessage\(msg\)/,
    'continuation rows are marker rows')
  assert.match(chatView, /chat__msg--\$\{markerRow \? 'marker' : msg\.role\}/,
    'the row shell must not inherit owner-user alignment')
  assert.match(chatView, /supersedeResumedPauseBlocks\(messages,/,
    'a completed continuation replaces its stale actionable pause in the render projection')
})

test('an enabled policy stays cancellable after the viewer clock reaches reset', () => {
  assert.match(
    chatView,
    /\(!limitResetElapsed \|\| autoResumeEnabled\)/,
    'an enabled policy must remain visible until the server starts the turn',
  )
  assert.match(chatView, /!embedded[\s\S]*chatInfo !== null[\s\S]*pendingLimitResetAt/,
    'the owner-only switch waits for chat policy hydration and a real limit card')
})

test('a system-announced auto-resume reconnects the mounted chat surface', () => {
  // Every mounted chat surface is now a PaneChatView (one per visible chat pane,
  // including the single-pane case): Shell selects per-chat run activity BEFORE
  // the memo boundary, so another chat's Map update cannot rerender this pane.
  assert.match(shell, /externalRunSignal=\{chatRunSignalFor\(chatId\)\}/,
    'Shell must forward only this pane chat’s monotonic run activity')
  assert.match(
    shellChatRunLifecycle,
    /chatId => chatRunSignal\(chatRunSignals, chatId\)/,
    'the lifecycle owner must select one chat before the pane memo boundary',
  )
  assert.doesNotMatch(shell, /chatRunSignals=\{chatRunSignals\}/,
    'the replacement run-signal Map must not cross every pane memo boundary')
  assert.match(shell, /openAppWithIntent=\{openAppWithIntent\}/,
    'the stable app-intent navigator must not defeat the pane memo boundary')
  assert.doesNotMatch(chatView, /onStreamEndRef\.current\?\.\(\)/,
    'system finish reconciliation must not duplicate the stream completion callback')
})

test('a benign pause (no reset time) renders the calm "Paused" family, not red Error', () => {
  // A drain-restart carries pause.kind but no resets_at; it must get
  // the soft .chat__text--parked treatment and a "Paused" label. Red "Error"
  // is reserved for genuine failures (no pause at all).
  assert.match(errorCard, /benign = !!block\.pause/,
    'ANY pause gets the soft treatment')
  assert.match(errorCard, /block\.pause \? 'Paused' : 'Error'/,
    'a benign pause reads "Paused"; only genuine failures read "Error"')
  assert.match(errorCard, /\) : vm\.benign \? \([\s\S]*chat__recovery-title--paused/,
    'a benign pause uses the neutral recovery hierarchy rather than the red error label')
  assert.match(css, /\.chat__recovery-title--paused\s*\{\s*color: var\(--text\);\s*\}/,
    'the Paused heading is plain text; only the icon carries the tone')
  assert.match(errorCard, /Möbius will continue automatically when the restart is complete\./,
    'the restart pause briefly states its expected automatic outcome')
  assert.match(errorCard, /block\.pause\.manual\s*\?\s*'Your work is saved\. Resume to continue\.'/,
    'a crash or manual-fallback restart pause offers Resume instead of promising continuation')
  assert.match(chatView, /pause\?\.kind === 'restart' && !pendingResumeBlock\.pause\.manual/,
    'the status and nudge fall back to Resume wording for a manual restart pause')
  assert.match(errorCard, /block\.resumable[\s\S]*?This response is paused\./,
    'a question-held restart cannot promise continuation before the owner answers')
  assert.match(chatView, /Response paused for restart\. Möbius will continue automatically\./,
    'the screen-reader status matches the visible automatic continuation promise')
  assert.match(chatView, /Paused for restart — continuing automatically/,
    'the offscreen-card nudge keeps the same concise informational language')
  assert.match(errorCard, /role=\{vm\.benign \? undefined : 'alert'\}/,
    'the global live region announces waits; only genuine failures alert here')
  for (const kind of ['usage_limit', 'restart']) {
    const body = mount(createElement(ErrorCard, {
      block: { type: 'error', resumable: true, message: 'raw', pause: { kind } },
    }, createElement('button', { className: 'slot' }, 'Resume'))).container
    assert.ok(body.querySelector('.slot'))
    assert.equal(body.querySelector('.chat__error-status').querySelector('button'), null,
      'interactive recovery controls must remain separate from the error body')
  }
})

test('resource parks appear in the standard Waiting surface', () => {
  assert.match(chatView, /const resourcePause = isResourcePause\(pendingResumeBlock\)/,
    'the durable tail pause must drive the live waiting presentation')
  assert.match(chatView, /classifyChatHandoff\(\{[\s\S]*resourcePause: pendingResumeBlock,[\s\S]*authoritativeHandoff: serverHandoff,[\s\S]*\}\)/,
    'resource waits must share the self-resuming handoff visibility rule')
  assert.match(chatView, /const footResourcePause = turnActive[\s\S]*resourcePause \|\| \(modelCapacityPause[\s\S]*<WaitingChip[\s\S]*resourcePause=\{footResourcePause\}/,
    'the standard Waiting component must receive the resource handoff')
  assert.match(waitingChip, /function ResourceCard/,
    'the shared Waiting surface should explain resource ownership and wake-up')
  assert.match(chatView, /const hasPendingResume = !!pendingResumeBlock[\s\S]*&& !resourcePause/,
    'an automatically managed resource wait must not advertise a manual resume nudge')
  assert.match(chatView, /resourcePausePresentation\(resourcePause\)\.summary\}\. This chat will resume automatically\./,
    'the screen-reader status must describe the actual automatic handoff for every resource kind')
})

test('a queued retry shows its time once, and the auto-continue policy once', async () => {
  const block = { type: 'error', resumable: true, message: 'raw',
    pause: { kind: 'usage_limit', check_at: '2035-03-06T08:45:00Z', resets_at: '2035-03-06T08:45:00Z' } }
  const card = createElement(MsgContent, {
    msg: { role: 'assistant', content: '', blocks: [block] },
    isLastMsg: true, onResume() {}, onChooseModel() {}, onAutoResumeChange() {},
    autoResumeAvailable: true, autoResumeEnabled: true, handoff: { kind: 'automatic' },
  })
  // The switch downloads with the first card that shows it: wait for it.
  const html = await text((await prerenderToNodeStream(card)).prelude)
  assert.equal(html.match(/6th Mar 2035/g)?.length, 1, 'one time, with its date when it is a later day')
  assert.equal(html.match(/Auto-continue</g)?.length, 1, 'the policy is offered once')
  assert.match(html, /role="switch" aria-checked="true"/,
    'the enabled policy reads as on and is reversible from the card')
  const status = html.slice(html.indexOf('chat__error-status'), html.indexOf('chat__limit-options'))
  assert.doesNotMatch(status, /<button/, 'the policy sits outside the status body')
  const order = ['Technical details', 'chat__auto-continue', '>Switch provider<', '>Try now<'].map(label => html.indexOf(label))
  assert.ok(order.every(index => index > 0))
  assert.deepEqual([...order].sort((a, b) => a - b), order,
    'keyboard order follows the visual order: details, policy, switch, retry')
})

test('a queued retry is compact: one line for the time, no countdown or bar', () => {
  const html = renderToStaticMarkup(createElement(MsgContent, {
    msg: { role: 'assistant', content: '', blocks: [{ type: 'error', resumable: true, message: 'raw',
      pause: { kind: 'usage_limit', check_at: new Date(Date.now() + 3600000).toISOString(),
        parked_at: new Date(Date.now() - 3600000).toISOString() } }] },
    isLastMsg: true, onResume() {}, onChooseModel() {}, onAutoResumeChange() {},
    autoResumeAvailable: true, autoResumeEnabled: true, handoff: { kind: 'automatic' },
  }))
  assert.match(html, /Next retry <b>[^<]*\d{1,2}:\d{2}/, 'the row names the clock time')
  assert.doesNotMatch(html, /chat__retry-progress|>in (59m|1h)</, 'the time is said once, without a timer')
  assert.match(css, /@media \(any-pointer: coarse\) \{\s*\.chat__auto-continue \{ min-height: 44px; \}/,
    'the auto-continue row is a full touch target')
  assert.match(css, /\.chat__auto-continue > label \{[^}]*align-self: stretch;/,
    'the label fills the row, so a tap anywhere on it toggles the switch')
  assert.match(html, /class="m-notice chat__text--error chat__text--parked chat__text--limit chat__text--queued" data-tone="warning"/,
    'a limit card is a warning Notice')
  const mark = html.slice(html.indexOf('chat__lifecycle-icon'), html.indexOf('chat__error-status'))
  assert.match(mark, /<svg/, 'it keeps the warning mark')
  assert.doesNotMatch(html.slice(0, html.indexOf('chat__error-status')), /chat__limit-times/, 'the time has its own line, not beside the title')
  assert.match(css, /:root \.chat__text--limit \+ \.chat__wait-history \{ margin-top: 0; \}/,
    'a finished wait sits as close under the card as the card sits under the reply')
  assert.doesNotMatch(css, /\.chat__recovery-actionbar[^{]*\{[^}]*grid-template-columns/,
    'Try now and Switch provider are as wide as their labels')
})

test('a retry named for tomorrow is renamed at midnight while the chat sits idle', t => {
  t.mock.timers.enable({ apis: ['setInterval', 'Date'], now: new Date(2035, 2, 6, 22, 0).getTime() })
  const row = mount(createElement(LimitTimes, { autoResume: true, pause: { check_at: new Date(2035, 2, 7, 9, 0).toISOString() } }))
  assert.match(row.container.textContent, /Next retry tomorrow at 09:00$/)
  act(() => t.mock.timers.tick(3 * 60 * 60 * 1000))
  assert.match(row.container.textContent, /Next retry today at 09:00$/)
})

test('on touch, action rows keep a 44px target clear of the next one (Review Bot, #2930)', () => {
  assert.match(css, /@media \(any-pointer: coarse\) \{\s*\.chat__recovery-actions,[^{]*\{ row-gap: 12px; \}\s*\.chat__recovery-actions \+ \.chat__recovery-actionbar \{ margin-top: 12px; \}\s*\.chat__text--limit \.chat__recovery-actionbar \{ margin-top: 6px; \}/)
})

test('limit-card styling and mark stay on provider-limit cards (Review Bot, #2732)', () => {
  // Every benign pause shares .chat__text--parked; the limit card's own rules
  // key on .chat__text--limit, so a storage card's Continue anyway is untouched.
  for (const rule of css.match(/^[^{}\n]*\.chat__(resume|auto-continue|limit-options|recovery-actionbar|limit-times)\b[^{}\n]*\{/gm) || []) {
    assert.doesNotMatch(rule, /\.chat__text--parked/, `limit-card rule on the shared pause class: ${rule}`)
  }
  // The warning mark is for a queued retry; a manual limit card keeps the clock.
  const manual = renderToStaticMarkup(createElement(ErrorCard, {
    block: { type: 'error', resumable: true, message: 'raw', pause: { kind: 'usage_limit', check_at: '2035-03-06T08:45:00Z' } },
  }))
  const queued = renderToStaticMarkup(createElement(ErrorCard, {
    block: { type: 'error', resumable: true, message: 'raw', pause: { kind: 'usage_limit', check_at: '2035-03-06T08:45:00Z' } },
    autoResume: true,
  }))
  const mark = (html) => html.slice(html.indexOf('chat__lifecycle-icon'), html.indexOf('chat__error-status'))
  assert.notEqual(mark(manual), mark(queued), 'manual and queued limit cards carry different marks')
  assert.match(errorCard, /icon=\{<LifecycleIcon>\{queued\s*\? <ExclamationMarkCircle[\s\S]*?: vm\.parked \|\| vm\.resourceWait\s*\? <Clock/,
    'the clock stays on every card but the queued limit card')
})

test('under a provider-limit card the waits it blocks fold into one Activity line', async () => {
  const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
  const waits = [
    { id: 'a', kind: 'condition', description: 'Review bot re-reviews', status: 'met', delivery_pending: true, resume_blocker: 'provider_park' },
    { id: 'b', kind: 'condition', description: 'PR checks', interval_secs: 300 },
  ]
  const folded = renderToStaticMarkup(createElement(WaitingChip, { waits, foldWaits: true, chatId: 'fold', handoff: { kind: 'automatic' } }))
  assert.match(folded, /class="chat__wait-text">Activity · 2 waits</)
  assert.doesNotMatch(folded, /Provider usage limit/, 'the card in the transcript is the one place the limit lives')
  const plain = renderToStaticMarkup(createElement(WaitingChip, { waits, chatId: 'plain', handoff: { kind: 'automatic' } }))
  assert.doesNotMatch(plain, /chat__handoff-summary/, 'without the card two waits still show as themselves')
  assert.match(chatView, /const footResourcePause = turnActive\s*\? null\s*: resourcePause \|\| \(modelCapacityPause \? pendingResumeBlock : null\)/,
    'a provider-limit park is not repeated above the composer')
  assert.match(chatView, /foldWaits=\{footFoldWaits\}/)
})

test('a provider-limit card shows one primary action and finished waits read as history', () => {
  assert.doesNotMatch(css, /\.chat__resume(?![\w-])[^{}]*\{/,
    'the retry is drawn like every other card action, never in a louder fill of its own')
  assert.match(css, /\.chat__recovery-details summary \{\s*flex-direction: row-reverse;/,
    'Technical details starts on the title edge, its chevron after the label')
  assert.match(css, /:root \.chat__wait-history:has\(> \.chat__goal-history-copy\) \{[^}]*border-color: transparent;[^}]*background-color: transparent;/,
    'a finished wait is one quiet line, over any theme surface')
  assert.match(css, /\.chat__goal-history-objective:has\(\+ \.chat__goal-history-meta\)::after \{\s*content: ' ·';/,
    'the separator closes its line, so a wrapped line never starts with a dot')
})


test('Goal handoff pauses use calm actionable copy, including saved legacy notes', () => {
  for (const block of [
    { type: 'error', resumable: true, pause: { kind: 'goal_handoff' } },
    { type: 'error', resumable: true, message: 'This Goal paused repeatedly without a visible owner for the next action. Resume it to continue; before pausing again, use a question card, a durable wait, or a wake-enabled helper.' },
  ]) {
    const html = renderToStaticMarkup(createElement(ErrorCard, { block }))
    assert.match(html, /chat__text--parked/)
    assert.match(html, /Goal paused/)
    assert.match(html, /Your progress is saved/)
    assert.match(html, /Resume to continue this Goal/)
    assert.doesNotMatch(html, /wake-enabled|visible owner|role="alert"|continue automatically/)
  }
})

test('a genuine resumable failure remains an error, not a Goal pause', (t) => {
  const previousWindow = globalThis.window
  globalThis.window = { location: { href: 'https://mobius.test/' } }
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window
    else globalThis.window = previousWindow
  })
  const html = renderToStaticMarkup(createElement(ErrorCard, {
    block: { type: 'error', resumable: true, message: 'Connection failed' },
  }))
  assert.match(html, /role="alert"/)
  assert.match(html, /Connection failed/)
  assert.doesNotMatch(html, /chat__text--parked|Goal paused/)
})


test('restart card promises automatic continuation after the restart', () => {
  const msg = { role: 'assistant', content: '', blocks: [{
    type: 'error', message: 'Paused for a platform update.', resumable: true,
    pause: { kind: 'restart' },
  }] }
  const html = renderToStaticMarkup(createElement(MsgContent, {
    msg, isLastMsg: true, onResume() {},
    handoff: { kind: 'automatic', reason: 'restart' },
  }))
  assert.match(html, /continue automatically when the restart is complete/)
  assert.doesNotMatch(html, /chat__recovery-title[^>]*>Error/)
})

test('manual restart recovery never promises automatic continuation', () => {
  const html = renderToStaticMarkup(createElement(ErrorCard, {
    block: { type: 'error', resumable: true, pause: { kind: 'restart', manual: true } },
  }))
  assert.match(html, /Your work is saved. Resume to continue/)
  assert.doesNotMatch(html, /automatically|Waiting for a server restart/)
})

test('manual recovery remains available while only storage and process waits offer a warned override', () => {
  for (const kind of ['memory', 'storage', 'processes', 'busy_host', 'model_capacity']) {
    const props = {
      msg: { role: 'assistant', blocks: [{ type: 'error', resumable: true, pause: { kind } }] },
      isLastMsg: true, onResume() {}, resumeState: {}, canContinueAnyway: true,
    }
    const manual = renderToStaticMarkup(createElement(MsgContent, { ...props, handoff: { kind: 'recovery' } }))
    assert.match(manual, /class="chat__resume chat__recovery-action"/)
    assert.doesNotMatch(manual, /will continue automatically|Trying again shortly/)
    const unknown = renderToStaticMarkup(createElement(MsgContent, props))
    assert.doesNotMatch(unknown, /class="chat__resume chat__recovery-action"/)
    const automatic = renderToStaticMarkup(createElement(MsgContent, { ...props, handoff: { kind: 'automatic', reason: kind } }))
    if (kind === 'storage' || kind === 'processes') {
      assert.match(automatic, />Continue anyway<\/button>/)
      assert.match(manual, />Continue anyway<\/button>/)
      assert.match(automatic, kind === 'storage'
        ? /If the disk fills completely, saving may fail\./
        : /If the limit is reached, tools may fail to start\./)
      assert.match(automatic, /continue automatically/)
      assert.doesNotMatch(manual, />Resume<\/button>/)
    } else {
      assert.doesNotMatch(automatic, /class="chat__resume chat__recovery-action"/)
    }
    const answered = renderToStaticMarkup(createElement(MsgContent, {
      ...props,
      msg: { ...props.msg, blocks: [{ type: 'question', question_id: 'open-question', questions: [] }, ...props.msg.blocks] },
      liveQuestionId: 'open-question', onQuestionAnswer() {}, handoff: { kind: 'recovery' },
    }))
    assert.doesNotMatch(answered, /class="chat__resume chat__recovery-action"/)
  }
})

for (const [name, overrides] of [
  ['historical', { isLastMsg: false }],
  ['earlier error block', { msg: { role: 'assistant', blocks: [
    { type: 'error', resumable: true, pause: { kind: 'storage' } },
    { type: 'error', resumable: false, pause: { kind: 'memory' } },
  ] } }],
  ['working', { handoff: { kind: 'working' } }],
]) {
  test(`${name} storage pause cannot offer Continue anyway`, () => {
    const html = renderToStaticMarkup(createElement(MsgContent, {
      msg: { role: 'assistant', blocks: [{ type: 'error', resumable: true, pause: { kind: 'storage' } }] },
      isLastMsg: true, onResume() {}, handoff: { kind: 'automatic', reason: 'storage' },
      canContinueAnyway: true, ...overrides,
    }))
    assert.doesNotMatch(html, /Continue anyway/)
  })
}

test('only the installation owner is offered Continue anyway; guests and embeds keep Resume', () => {
  // Any embed, even one that may condense its own chat: a project member's
  // chat holds `chat:lifecycle`, and was offered a button the server refuses.
  assert.match(chatView, /const canContinueAnyway = canContinuePastResourceFloor\(\{ embedded \}\)/)
  assert.match(chatView, /canContinueAnyway=\{canContinueAnyway\}/)
  const props = {
    msg: { role: 'assistant', blocks: [{ type: 'error', resumable: true, pause: { kind: 'storage' } }] },
    isLastMsg: true, onResume() {}, resumeState: {}, handoff: { kind: 'recovery' },
  }
  for (const viewer of [{ embedded: true }, { ownerWorkspace: false }]) {
    const html = renderToStaticMarkup(createElement(MsgContent, {
      ...props, canContinueAnyway: canContinuePastResourceFloor(viewer),
    }))
    assert.doesNotMatch(html, /Continue anyway|If the disk fills completely/)
    assert.match(html, /class="chat__resume chat__recovery-action"[^>]*>(Resume|Try now)<\/button>/)
  }
  const owner = renderToStaticMarkup(createElement(MsgContent, {
    ...props, canContinueAnyway: canContinuePastResourceFloor({ embedded: false, ownerWorkspace: true }),
  }))
  assert.match(owner, />Continue anyway<\/button>/)

  // Nor is the owner, when continuing could not start the turn either.
  const hopeless = renderToStaticMarkup(createElement(MsgContent, {
    ...props, canContinueAnyway: true,
    msg: { role: 'assistant', blocks: [{ type: 'error', resumable: true, pause: { kind: 'storage', can_continue: false } }] },
  }))
  assert.doesNotMatch(hopeless, /Continue anyway|If the disk fills completely/)
  assert.match(hopeless, />(Resume|Try now)<\/button>/)
})

for (const state of [{ pending: true }, { unavailable: true }]) {
  test(`storage override respects ${Object.keys(state)[0]} acknowledgement state`, () => {
    const html = renderToStaticMarkup(createElement(MsgContent, {
      msg: { role: 'assistant', blocks: [{ type: 'error', resumable: true, pause: { kind: 'storage' } }] },
      isLastMsg: true, onResume() {}, handoff: { kind: 'automatic', reason: 'storage' }, resumeState: state,
      canContinueAnyway: true,
    }))
    assert.match(html, /disabled=""/)
    assert.match(html, state.pending ? /Continuing…/ : /Reconnecting…/)
  })
}

for (const kind of ['memory', 'storage', 'model_capacity', 'restart']) {
  for (const [name, props] of [
    ['historical', { isLastMsg: false, handoff: { kind: 'recovery' } }],
    ['awaiting runtime', { isLastMsg: true }],
    ['stale active snapshot', { isLastMsg: true, handoff: { kind: 'working' } }],
  ]) {
    test(`${name} ${kind} pause does not invent a manual recovery failure`, () => {
      const html = renderToStaticMarkup(createElement(MsgContent, {
        msg: { role: 'assistant', content: '', blocks: [{ type: 'error', resumable: true, pause: { kind } }] },
        onResume() {}, ...props,
      }))
      assert.doesNotMatch(html, /recovery is unavailable|recovery needs attention|This restart needs manual recovery|Recovery needed/)
      assert.match(html, /Trying again|continue automatically/)
    })
  }
}

test('an error card’s Copy hands its button the raw error message', () => {
  // MessageCopyButton reads its payload at tap time through `read(button)`;
  // a card still passing the old `text` prop threw on tap and copied nothing.
  const message = 'Provider returned 500: upstream reset'
  const found = []
  const walk = node => {
    if (Array.isArray(node)) return node.forEach(walk)
    if (!node || typeof node !== 'object') return
    if (node.type === MessageCopyButton) found.push(node.props)
    walk(node.props?.children)
  }
  walk(ErrorCard({ block: { type: 'error', message } }))
  assert.equal(found.length, 1)
  assert.deepEqual(found[0].read({}), { plainText: message })
})

test('process-headroom waits present as an automatic Möbius resource wait', () => {
  const block = { type: 'error', resumable: true, pause: { kind: 'processes' } }
  assert.equal(isResourcePause(block), true)
  const view = resourcePausePresentation(block)
  assert.equal(view.summary, 'Waiting for process headroom')
  assert.equal(view.owner, 'Möbius resource monitor')
  assert.equal(view.manual, false)
  assert.equal(view.wakeUp, 'This chat resumes automatically when pressure clears')
})
