/** Pure intent transitions and input classification for chat scroll. */

import {
  _pinnedUserEl,
  _topmostVisibleMsg,
  _scrollTopOf,
  anchorModeDisplaced,
  anchorModeForElement,
  anchorModeFromScroll,
  contentHoldModeFromScroll,
  isQuestionSubmissionMode,
  physicalBottomAnchorModeFromScroll,
} from './geometry.js'
import { PIN_OFFSET } from '../chatContract.js'
import { dpx, dpxTolerance } from '../../../lib/desktopDensity.js'

const PHYSICAL_BOTTOM_EPSILON_PX = 4
const NESTED_SCROLL_EPSILON_PX = 0.5
// Sub-pixel scrollTop rounding only; any real movement exceeds it.
const AUTOSCROLL_POSITION_EPSILON_PX = 0.5
const NESTED_SCROLL_SELECTOR = '[data-chat-scroll-region], .chat__scroll'
export const FOLLOW_STICK_BAND_PX = 70
// Scroll distances were tuned against scroll positions in the old zoomed
// layout space, where they measured 0.9 on screen; read them through dpx() so
// the dense desktop shell keeps the same feel.
export const followStickBand = () => dpxTolerance(FOLLOW_STICK_BAND_PX)
export const HISTORY_PREFETCH_MIN_PX = 240
export const HISTORY_PREFETCH_VIEWPORTS = 4

const HISTORY_RETRY_DELAYS_MS = [1000, 3000, 8000, 15000, 30000]

/** Delay before quietly re-requesting a failed older-history page. There is no
 * retry control: the page is requested again while the reader still waits at
 * the top for it, backing off to a steady cap. */
export function olderHistoryRetryDelayMs(attempt) {
  const index = Math.min(Math.max(0, attempt), HISTORY_RETRY_DELAYS_MS.length - 1)
  return HISTORY_RETRY_DELAYS_MS[index]
}

function historyPrefetchDistance(viewportHeight) {
  return Math.max(dpx(HISTORY_PREFETCH_MIN_PX), viewportHeight * HISTORY_PREFETCH_VIEWPORTS)
}

export function olderHistoryShouldLoad(scrollEl, { userDriven = false } = {}) {
  if (!scrollEl) return false
  const viewportHeight = Number(scrollEl.clientHeight) || 0
  return scrollEl.scrollHeight <= viewportHeight + 1
    || (userDriven && scrollEl.scrollTop <= historyPrefetchDistance(viewportHeight))
}

/** Mirror of olderHistoryShouldLoad for a window detached from the latest
 * message: fill a page with no scroll range, otherwise prefetch newer rows
 * only while the reader's own gesture approaches the loaded bottom. */
export function newerHistoryShouldLoad(scrollEl, { userDriven = false } = {}) {
  if (!scrollEl) return false
  const viewportHeight = Number(scrollEl.clientHeight) || 0
  const distanceToBottom = scrollEl.scrollHeight - viewportHeight - scrollEl.scrollTop
  return scrollEl.scrollHeight <= viewportHeight + 1
    || (userDriven && distanceToBottom <= historyPrefetchDistance(viewportHeight))
}

/** Historical rows are inserted because of the reader's own upward gesture.
 * Their same-frame compensation may preserve that exact viewport even while
 * the gesture/touch gate remains closed, but only while no newer scroll intent
 * has landed since the coordinate was captured. */
export function paginationViewportCompensationAllowed({
  capturedVersion,
  currentVersion,
}) {
  return capturedVersion === currentVersion
}

/** The single submit-time rule used by direct, queued, and steered user rows.
 *  A row moves to the top (PIN_USER_MSG) only when it was the first visible
 *  user message, or the reader was at the physical autoscroll tail when
 *  submitted.
 *
 *  Dynamic spacer remains part of this geometry. It is reserved reply room,
 *  but it is also the range through which a reader moves upward after leaving
 *  autoscroll. Subtracting it made a message sitting mid-screen look like a
 *  bottom send and yanked the reader back to the top. Exact physical geometry
 *  remains synchronous even while ScrollMode settlement trails by a frame;
 *  ScrollMode alone is a DOM-less fallback only.
 *
 *  Live output can temporarily increase the raw gap. A reply commits
 *  between frames and FOLLOW_BOTTOM reaches the new tail only at the next
 *  layout observation, so for that interval the physical gap includes output
 *  the follower has not been moved past yet (several lines when a backlog is
 *  revealed quickly). `followTailTop` is the scrollTop FOLLOW_BOTTOM itself
 *  last wrote; a viewport still exactly there is at the autoscroll tail. Any
 *  reader movement or clamp changes scrollTop, so a stale FOLLOW_BOTTOM still
 *  falls back to the physical geometry.
 */
export function shouldPinSend({
  scrollEl,
  mode,
  isFirstUserMsg,
  followTailTop = null,
  keyboardPinViewport = null,
}) {
  if (isFirstUserMsg) return true
  if (!scrollEl) return mode?.kind === 'FOLLOW_BOTTOM'
  // A send from the untouched pin uses its pre-keyboard height: is the tail
  // within that height? (A pin reserves exactly that much room; a queued
  // hold only what the keyboard leaves.) Check the actual row too: scroll
  // events can lag the DOM.
  const pinCid = pinCidOf(mode)
  if (pinCid != null && keyboardPinViewport?.element === scrollEl
      && keyboardPinViewport.width === scrollEl.clientWidth
      && keyboardPinViewport.pinHeight > scrollEl.clientHeight
      && scrollEl.scrollHeight - scrollEl.scrollTop - keyboardPinViewport.pinHeight <= 1) {
    const row = _pinnedUserEl(scrollEl, pinCid)
    if (row && Math.abs(scrollEl.scrollTop - Math.max(0, row.offsetTop - PIN_OFFSET))
        <= AUTOSCROLL_POSITION_EPSILON_PX) return true
  }
  return isNearPhysicalBottom(scrollEl)
    || (mode?.kind === 'FOLLOW_BOTTOM'
      && Number.isFinite(followTailTop)
      && Math.abs(scrollEl.scrollTop - followTailTop) <= AUTOSCROLL_POSITION_EPSILON_PX)
}


/** The prompt this mode rests at the top: a pin's own, or the one a queued
 *  send froze in place. Null for any other hold. */
export function pinCidOf(mode) {
  return (mode?.kind === 'PIN_USER_MSG' ? mode.cid : mode?.queuedOverPinCid) ?? null
}


/** Layout may change bottom geometry without changing reader intent. Preserve
 *  the queued decision within its generation; after real reader movement,
 *  Fast-forward's current geometry wins. */
export function delayedSendWillPin({
  previousIntent,
  readerIntentVersion,
  willPinNow,
}) {
  return previousIntent?.readerIntentVersion === readerIntentVersion
    ? previousIntent.willPin
    : willPinNow
}


/** Position-based check against the one physical tail. Reserved spacer stays
 * in the range: scrolling upward through it is an explicit exit from
 * autoscroll, not a second kind of bottom. */
export function isNearPhysicalBottom(
  scrollEl,
  threshold = dpxTolerance(PHYSICAL_BOTTOM_EPSILON_PX),
) {
  if (!scrollEl) return false
  const gap = scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight
  return gap < threshold
}


/** Whether the reader is at the conversation's tail at the open
 * owner-requests block: no transcript row other than a folded-aside trace
 * follows the block (an engaged block stays at the reply it was pinned to
 * while a turn writes on below it), and some of its Submit shows between the
 * top of the transcript and the composer foot that overlays its bottom. */
export function entrySubmitAtTail(scrollEl, footEl = null) {
  const submit = scrollEl?.querySelector?.('.owner-requests-row .qcard__submit')
  if (!submit) return false
  const row = submit.closest?.('.owner-requests-row')
  for (let next = row?.nextElementSibling; next; next = next.nextElementSibling) {
    if (next.matches?.('.chat__msg:not(.owner-requests-row--aside)')) return false
  }
  const view = scrollEl.getBoundingClientRect()
  const visibleBottom = Math.min(view.bottom, footEl?.getBoundingClientRect?.().top ?? Infinity)
  const rect = submit.getBoundingClientRect()
  return rect.height > 0 && rect.bottom > view.top && rect.top < visibleBottom
}


/** Advance an armed live pin to tail-follow exactly when its reserved reply
 * room is exhausted. Settled/restored pins omit `followWhenFilled`, so later
 * viewport or lazy-layout changes cannot manufacture follow intent. */
export function modeAfterSpacerResize(mode, spacerH) {
  if (mode?.kind !== 'PIN_USER_MSG' || !mode.followWhenFilled) return mode
  return spacerH <= 1 ? { kind: 'FOLLOW_BOTTOM' } : mode
}


/** A short stream ended before filling its reservation: retain the pin
 * identity but retire its live-only automatic-follow handoff. */
export function settledPinMode(mode) {
  if (mode?.kind !== 'PIN_USER_MSG' || !mode.followWhenFilled) return mode
  return { kind: 'PIN_USER_MSG', cid: mode.cid }
}

/** Terminal promotion may commit before the final buffered text has changed
 * DOM geometry. A positive spacer is conclusive only after the layout is
 * stable; zero is immediately conclusive and hands off to follow. */
export function modeAfterTerminalLayout(mode, spacerH, layoutStable) {
  if (mode?.kind !== 'PIN_USER_MSG' || !mode.followWhenFilled) return mode
  const advanced = modeAfterSpacerResize(mode, spacerH)
  if (advanced !== mode) return advanced
  return layoutStable ? settledPinMode(mode) : mode
}


/** Resolve the quiet edge of a real reader gesture.
 *
 * A gesture enters FOLLOW_BOTTOM only after it reaches the physical tail. The
 * mode that happened to own the viewport before the gesture is deliberately
 * irrelevant: once the reader moves off the tail, even a later direction
 * correction far up-thread remains an exact hold. Stream growth may preserve a
 * tail arrival already expressed by the reader, but it may never manufacture
 * one from prior follow state. */
export function modeAfterReaderGesture({
  escaped,
  reachedNearBottom,
  holdMode,
}) {
  const stick = !escaped && reachedNearBottom
  if (stick) return { kind: 'FOLLOW_BOTTOM' }
  return holdMode || { kind: 'INITIAL' }
}


/** The direction a raw reader input implies. Scrolling UP escapes follow;
 * scrolling DOWN may express tail intent, but physical tail geometry remains
 * the only authority that can actually re-enter follow. Returns null for input
 * with no vertical scroll intent. */
export function readerInputEscapeDirection(
  type,
  { deltaY = 0, key = '', shiftKey = false } = {},
) {
  if (type === 'wheel' || type === 'touchmove') {
    if (deltaY < 0) return 'up'
    if (deltaY > 0) return 'down'
    return null
  }
  if (type === 'keydown') {
    if (['ArrowUp', 'PageUp', 'Home'].includes(key)
        || (shiftKey && [' ', 'Spacebar'].includes(key))) return 'up'
    if (['ArrowDown', 'PageDown', 'End'].includes(key)
        || (!shiftKey && [' ', 'Spacebar'].includes(key))) return 'down'
    return null
  }
  return null
}


/** An end-directed input at the physical tail is meaningful even when the
 * browser is already clamped and therefore cannot emit a `scroll` event.
 * Wheel/keyboard and touch all use this predicate before claiming FOLLOW_BOTTOM
 * so a repeated "keep going" gesture has one semantic meaning on every input
 * path. */
export function readerInputClaimsPhysicalTail(
  escapeDirection,
  distanceToBottom,
) {
  return escapeDirection === 'down'
    && Number.isFinite(distanceToBottom)
    && distanceToBottom < dpxTolerance(PHYSICAL_BOTTOM_EPSILON_PX)
}


/** Infer the same reader direction from an actual scroll position.
 * Wheel, keyboard, and touch inputs expose direction before scrolling, but a
 * mouse scrollbar drag does not. Comparing consecutive owned positions keeps
 * that native path inside the same latch instead of snapping an upward drag
 * back to FOLLOW_BOTTOM at settlement. */
export function readerScrollEscapeDirection(
  previousScrollTop,
  nextScrollTop,
  epsilon = 0.5,
) {
  if (!Number.isFinite(previousScrollTop) || !Number.isFinite(nextScrollTop)) {
    return null
  }
  if (nextScrollTop < previousScrollTop - epsilon) return 'up'
  if (nextScrollTop > previousScrollTop + epsilon) return 'down'
  return null
}


/** A primary composer press or direct edit at the physical tail is an explicit
 * request to keep the latest content visible while the keyboard or composer
 * changes the viewport. The edit case covers paste/typing while the textarea
 * is already focused, so there may be no new pointer event to retire an older
 * scroll gesture. Read the tail before the foot observer publishes the new
 * composer height; edits higher in the transcript preserve their anchor. */
export function composerTailIntentRequestsFollow(event, scrollEl) {
  const primaryPress = event?.type === 'pointerdown' && event?.button === 0
  const directEdit = event?.type === 'input'
  const inComposer = event?.target?.matches?.('textarea.chat__input, .chat__editor-content')
    || event?.target?.closest?.('.chat__editor-content')
  if ((!primaryPress && !directEdit)
      || !inComposer
      || !scrollEl) return false
  return isNearPhysicalBottom(scrollEl)
}


const FOLLOW_ENTRY_EVENTS = new Set([
  'reader:scroll-bottom',
  'reader:composer-bottom',
  // An answer typed in the owner-requests block hands back the following its
  // entry hold replaced (followAfterEntryAnswer), or follows the reply from
  // the tail its Submit held (entrySubmitFollow, modeAfterEntryAnswerResponse).
  'reader:answer-follows-reply',
  'layout:reservation-filled',
  'terminal:reservation-filled',
])

/** Enforce the state machine's narrow entry authority.
 *
 * Only a send can create a pin. FOLLOW_BOTTOM can be entered only by explicit
 * tail intent (a real bottom gesture or a composer press already at the
 * physical tail), or by an already-armed pin consuming its reservation. Other
 * events may preserve the current mode, demote it to an anchor/initial hold,
 * or retire an armed pin, but cannot manufacture automatic scroll ownership.
 */
export function modeForScrollTransition(previousMode, proposedMode, event) {
  if (!proposedMode) return previousMode
  const restoresQuestionSubmissionBase = (
    event === 'stream:question-response-follow'
    && proposedMode?.kind === 'FOLLOW_BOTTOM'
  )
    && isQuestionSubmissionMode(previousMode)
    && previousMode.questionSubmitBaseMode === proposedMode
  const restoresQuestionPreparationBase = (
    event === 'send:question-prepare-cancel'
    && isQuestionSubmissionMode(previousMode)
    && previousMode.questionPrepareCancelMode === proposedMode
  )
  // The other view already owned live follow for this same visible chat;
  // Shell captured it at the physical tail before transferring ownership.
  const transfersLiveTail = event === 'lifecycle:same-chat-tail-handoff'
    && previousMode?.kind === 'INITIAL'
    && proposedMode.kind === 'FOLLOW_BOTTOM'
  if (restoresQuestionSubmissionBase || restoresQuestionPreparationBase || transfersLiveTail) {
    return proposedMode
  }

  const samePin = previousMode?.kind === 'PIN_USER_MSG'
    && proposedMode.kind === 'PIN_USER_MSG'
    && previousMode.cid === proposedMode.cid

  if (proposedMode.kind === 'PIN_USER_MSG'
      && !samePin
      && event !== 'send:pin-user-message') {
    return previousMode
  }

  if (proposedMode.kind === 'FOLLOW_BOTTOM'
      && previousMode?.kind !== 'FOLLOW_BOTTOM') {
    if (!FOLLOW_ENTRY_EVENTS.has(event)) return previousMode
    if (!event.startsWith('reader:')
        && !(previousMode?.kind === 'PIN_USER_MSG'
          && previousMode.followWhenFilled)) {
      return previousMode
    }
  }

  return proposedMode
}


/** A layout plan may commit only while it owns time, generation, and touch.
 * Gesture timing blocks work during the active handoff; the monotonic reader
 * generation prevents work captured before a later gesture from regaining
 * authority when that timing gate eventually opens; live touch contact holds
 * ownership even after the timing gate closes (contract R5, v1.23).
 */
export function scrollAuthorityAllowsCommit({
  capturedVersion,
  currentVersion,
  gestureWindowUntil,
  now,
  touchContactActive = false,
}) {
  return capturedVersion === currentVersion
    && layoutMayOwnScroll(gestureWindowUntil, now, touchContactActive)
}


/** Reduce one scroll frame into the current input sequence's intent.
 * A sequence advances the monotonic generation once and latches physical-tail
 * arrival through layout drift. An explicit upward reader move clears that
 * latch; a later downward correction cannot recreate it until geometry proves
 * the reader reached the tail again. A newer sequence also starts a fresh tail
 * decision even when several nearby gestures share one quiet-edge layout pass.
 */
export function readerIntentAfterScroll({
  gestureSequence,
  claimedSequence,
  version,
  reachedBottom = false,
  atBottom = false,
  movementDirection = null,
}) {
  const sameSequence = gestureSequence === claimedSequence
  const leftTail = movementDirection === 'up'
  return {
    claimedSequence: gestureSequence,
    version: sameSequence ? version : version + 1,
    reachedBottom: !leftTail && (atBottom || (sameSequence && reachedBottom)),
  }
}


/** Terminal rAF work distinguishes a no-scroll input from actual reader
 * movement. A closed gesture gate or live touch contact with the same
 * generation means wait; only a newer actual-scroll generation makes the old
 * terminal plan permanently stale.
 */
export function terminalLayoutAuthority({
  capturedVersion,
  currentVersion,
  gestureWindowUntil,
  now,
  touchContactActive = false,
}) {
  if (capturedVersion !== currentVersion) return 'stale'
  return layoutMayOwnScroll(gestureWindowUntil, now, touchContactActive)
    ? 'commit'
    : 'wait'
}


/** Layout observers may own scrollTop only outside the gesture-intent window
 * AND while no touch pointer is physically on the transcript (contract R5,
 * v1.23). Input events precede the browser's first `scroll` event; without the
 * timing gate, a streaming ResizeObserver can re-pin/follow in that gap and
 * throw the reader back before onScroll has a chance to stamp ANCHOR_AT.
 * Without the contact gate, a finger resting on the glass mid-gesture — a
 * reading pause longer than the quiet edge or the no-scroll dead-man — let
 * the same observers write scrollTop under live touch. Contact is ownership
 * by itself: the browser's own `scrollend` never fires during contact, and
 * this predicate must not be less careful than the primitive it emulates. */
export function layoutMayOwnScroll(gestureWindowUntil, now, touchContactActive = false) {
  return !touchContactActive && now >= gestureWindowUntil
}


/** Return a retry delay only once reader ownership has a finite release point.
 * Infinity is the input/scroll/quiet-settle handoff, not a timer duration
 * (browsers clamp an infinite setTimeout unpredictably). */
export function gestureLayoutRetryDelay(gestureWindowUntil, now) {
  if (!Number.isFinite(gestureWindowUntil)) return null
  return Math.max(0, gestureWindowUntil - now) + 1
}


/** Only keys whose default action can move the chat begin reader ownership.
 * Text entry and activating controls inside a message must not freeze layout
 * until the no-scroll dead-man expires. */
export function readerInputMayScroll(type, key = '', ctrlKey = false) {
  if (type === 'wheel' && ctrlKey) return false
  if (type !== 'keydown') return true
  return [
    'ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', 'Tab', ' ',
    'Spacebar',
  ].includes(key)
}


/** Nested controls keep the keys and scroll range they can consume. Once an
 * explicitly marked nested scroller reaches its matching edge, native scroll
 * chaining may hand the same wheel/swipe to the transcript. */
export function nestedReaderTargetOwnsInput({
  type,
  key = '',
  target = null,
  scrollEl = null,
  direction = null,
} = {}) {
  if (type === 'keydown') {
    const editingControl = target?.closest?.(
      'textarea, input, select, [contenteditable]:not([contenteditable="false"]), '
      + '[role="textbox"], [role="searchbox"], [role="combobox"], '
      + '[role="listbox"], [role="spinbutton"], [role="slider"]',
    )
    if (editingControl) return true
    if ([' ', 'Spacebar'].includes(key)) {
      return !!target?.closest?.(
        'button, a[href], summary, [role="button"], [role="menuitem"], [role="option"]',
      )
    }
    return false
  }

  if (!['wheel', 'pointermove', 'touchmove'].includes(type)
      || !['up', 'down'].includes(direction)) return false
  const range = nestedScrollRange(target, scrollEl)
  if (!range) return false
  const { scrollTop, maxScrollTop } = range
  return direction === 'up'
    ? scrollTop > NESTED_SCROLL_EPSILON_PX
    : scrollTop < maxScrollTop - NESTED_SCROLL_EPSILON_PX
}


/** Resolve the marked nested reader's remaining range for input ownership.
 * Browser-native scrolling owns the movement and edge handoff. */
export function nestedScrollRange(target, scrollEl) {
  const nested = target?.closest?.(NESTED_SCROLL_SELECTOR)
  if (!nested || nested === scrollEl || !scrollEl?.contains?.(nested)) return null

  const scrollTop = Number(nested.scrollTop)
  const scrollHeight = Number(nested.scrollHeight)
  const clientHeight = Number(nested.clientHeight)
  if (![scrollTop, scrollHeight, clientHeight].every(Number.isFinite)) return null
  const maxScrollTop = Math.max(0, scrollHeight - clientHeight)
  if (maxScrollTop <= NESTED_SCROLL_EPSILON_PX) return null
  return { nested, scrollTop, maxScrollTop, clientHeight }
}


/** A disclosure activation owns the input window even when it produces no
 * native scroll event. Historical expansion snapshots the tapped anchor;
 * current-response expansion at the physical tail retains live follow. */
export function readerInputDisclosureTarget(
  type,
  key = '',
  target = null,
  pointerButton = 0,
) {
  const activates = (type === 'pointerdown' && pointerButton === 0)
    || type === 'touchstart'
    || type === 'click'
    || (type === 'keydown' && ['Enter', ' ', 'Spacebar'].includes(key))
  if (!activates) return null
  const disclosure = target?.closest?.(
    'button.chat__activity-header, button.chat__activity-think-toggle, button.chat__tool-header, button.chat__marker-header',
  )
  return disclosure || null
}


/** A press on the owner-requests block's Submit. It cannot scroll the
 * transcript, but it folds the block's unanswered entries away at once, and
 * the browser clamps the scroll position to that shrink: layout, not the
 * reader moving. So it opens no reader gesture, and the reader's mode
 * (following the bottom, or a hold) stays the reader's. A touch or pen
 * press may still begin a pan, so it keeps its gesture until its click
 * (which a pan never produces) proves it was a press. */
export function readerInputIsLayoutPress(type, target = null, { pointerType = 'mouse', button = 0, key = '' } = {}) {
  const press = type === 'click'
    // A primary mouse button only: a middle press starts autoscroll.
    || (type === 'pointerdown' && pointerType === 'mouse' && button === 0)
    // The keys that press a button; the scroll keys stay the reader's.
    || (type === 'keydown' && ['Enter', ' ', 'Spacebar'].includes(key))
  return press && !!target?.closest?.('.owner-requests-row .qcard__submit')
}


/** Submitting the owner-requests block ends the hold on the entry worked in
 * (entryHoldOnWork) instead of letting the fold carry it. A reader at the
 * physical bottom, or whose hold replaced following, follows again at once
 * ('now'), as after a send, so the answered block and the reply below stay in
 * view. A reader at the tail (entrySubmitAtTail) when the block folds follows
 * the reply once it starts ('on-response', modeAfterEntryAnswerResponse): a
 * finger scroll that stops a few pixels short of the physical bottom is not
 * reading history, but following from the press would move the view before
 * the reply has anything to show. When the block stays open (the owner is
 * still in an unanswered entry), the hold moves to that entry instead
 * (entryHoldAfterRemoval). A reader scrolled up keeps their hold. Null when
 * nothing changes. */
export function entrySubmitFollow({ mode, followedAt = null, intentVersion, atBottom = false, atTail = false, folds = true }) {
  if (mode?.kind !== 'ANCHOR_AT' || isQuestionSubmissionMode(mode)) return null
  if (!String(mode.targetKey || '').startsWith('request:')) return null
  const holdReplacedFollowing = followedAt != null && followedAt === intentVersion
  if (holdReplacedFollowing || atBottom) return 'now'
  return folds && atTail ? 'on-response' : null
}


/** The reply an owner-requests answer started rendered its first content
 * (entrySubmitFollow's 'on-response'): the held tail follows it, unless the
 * reader scrolled or chose a place since Submit. The hold may have moved
 * with the block's fold (entryHoldAfterRemoval), so any ordinary hold still
 * counts; a send pin, a question submission or following keep their rule.
 * Null when nothing changes. */
export function modeAfterEntryAnswerResponse({ currentMode, submission, currentReaderIntentVersion }) {
  if (submission?.readerIntentVersion !== currentReaderIntentVersion) return null
  if (currentMode?.kind !== 'ANCHOR_AT' || isQuestionSubmissionMode(currentMode)) return null
  return { kind: 'FOLLOW_BOTTOM' }
}


/** Wheel and keyboard input have no pointer/touch release event. They get a
 * next-frame no-scroll release only when their requested direction is exactly
 * clamped at the corresponding edge (or cannot move this vertical scroller).
 * A proximity epsilon is not sufficient: browser-owned wheel and keyboard
 * scrolling can arrive after rAF. When movement is possible, the actual scroll
 * event owns the release.
 *
 * `readGeometry` is a THUNK, not a value, because only wheel and scroll-key
 * branches below ever read it.
 *
 * This function is called from the shared user-input handler. Passing an
 * eagerly-built object meant `scrollTop`/`scrollHeight`/`clientHeight` were read
 * on touch input and then discarded - and reading `scrollHeight` forces a
 * synchronous layout of the whole (unvirtualized) transcript. Wheel and the
 * comparatively rare scroll keys genuinely need the values; pointer input does
 * not.
 *
 * Deferring is deliberately done HERE rather than by guarding the call site.
 * Which input types need geometry is this function's own
 * rule; duplicating it at the caller would let the two drift apart silently.
 */
export function readerInputNeedsFrameRelease(
  type,
  readGeometry,
  key = '',
  shiftKey = false,
) {
  if (type !== 'wheel' && type !== 'keydown') return false

  let towardStart = false
  let towardEnd = false
  if (type === 'keydown') {
    towardStart = ['ArrowUp', 'PageUp', 'Home'].includes(key)
      || (shiftKey && [' ', 'Spacebar'].includes(key))
    towardEnd = ['ArrowDown', 'PageDown', 'End'].includes(key)
      || (!shiftKey && [' ', 'Spacebar'].includes(key))
    // Tab may reveal a newly-focused control, but has no stable direction to
    // prove against this scroller. Keep its old fast no-scroll release; focus
    // management owns any later reveal. It does not need a layout read.
    if (!towardStart && !towardEnd) return true
  }

  const {
    deltaY = 0,
    scrollTop = 0,
    scrollHeight = 0,
    clientHeight = 0,
  } = (typeof readGeometry === 'function' ? readGeometry() : readGeometry) || {}

  const maxScrollTop = Math.max(0, scrollHeight - clientHeight)

  if (type === 'keydown') {
    return towardStart ? scrollTop <= 0 : scrollTop >= maxScrollTop
  }

  if (!Number.isFinite(deltaY) || deltaY === 0) return true

  if (deltaY < 0) return scrollTop <= 0
  return scrollTop >= maxScrollTop
}


/** Foreground return (visibilitychange/pageshow/online) is not a reading
 *  gesture. Freeze the exact visible anchor even when the chat was following
 *  before it left: content may have grown while inactive, and returning must
 *  never jump to that newer tail. Manual scrolling to the bottom re-enables
 *  FOLLOW_BOTTOM afterward. */
export function modeForForegroundReturn(scrollEl) {
  if (!scrollEl) return null
  return contentHoldModeFromScroll(scrollEl)
}


/** Leaving a chat is different from actively watching its tail. Persist the
 *  exact visible reading position — even when that position is currently the
 *  physical bottom — so new content that arrives while the chat is inactive
 *  appears below the restored viewport instead of redefining "bottom" and
 *  yanking the reader to the latest tail. */
export function modeForChatExit(scrollEl) {
  if (!scrollEl) return null
  return contentHoldModeFromScroll(scrollEl)
}

// Aside and peer lines are laid out near transcript rows but can have
// different keys in the two mounts; the server can't reopen by that key.
const UNADDRESSABLE_ROWS = '.owner-requests-row, .chat__msg--peer'

/** Hold the line visible before a same-chat mode switch. `viewportTopShift`
 * is how far the incoming view's top sits below the outgoing one's; the
 * anchor describes the line at that incoming top, so it keeps its place on
 * screen. Physical top and live tail have stronger meanings than a
 * particular rendered row. Null leaves the incoming view to its saved
 * position. */
export function captureChatModePosition(scrollEl, viewportTopShift) {
  // A view still entering has no reading position of its own to hand over.
  if (!scrollEl || scrollEl.dataset.scrollMode === 'INITIAL') return null
  if (scrollEl.scrollTop < 1) {
    const first = scrollEl.querySelector(`.chat__msg[data-key]:not(${UNADDRESSABLE_ROWS})`)
    if (!first) return null
    return { kind: 'ANCHOR_AT', key: first.dataset.key, offset: _scrollTopOf(scrollEl, first) }
  }
  if (scrollEl.dataset.scrollMode === 'FOLLOW_BOTTOM' && isNearPhysicalBottom(scrollEl)) {
    return { kind: 'FOLLOW_BOTTOM' }
  }
  const top = scrollEl.scrollTop + viewportTopShift
  const mode = contentHoldModeFromScroll(scrollEl, top)
  if (mode?.kind !== 'ANCHOR_AT') return mode
  const rows = [...scrollEl.querySelectorAll('.chat__msg[data-key]')]
  if (!rows.find(el => el.dataset.key === mode.key)?.matches?.(UNADDRESSABLE_ROWS)) return mode
  // The line at the top has no server address: hold the nearest row that has
  // one at its own distance from that top, so the screen still doesn't move.
  let nearest = null
  for (const row of rows) {
    if (row.matches?.(UNADDRESSABLE_ROWS)) continue
    const offset = _scrollTopOf(scrollEl, row) - top
    if (!nearest || Math.abs(offset) < Math.abs(nearest.offset)) {
      nearest = { kind: 'ANCHOR_AT', key: row.dataset.key, offset }
    }
  }
  return nearest
}


/** Whether a surface relinquishing the reading coordinate must re-measure it
 *  from physical geometry instead of transferring its settled address.
 *
 *  Live FOLLOW/PIN modes always freeze. A settled ANCHOR_AT transfers by its
 *  semantic address, because a world reflow (the viewport box changed size)
 *  makes a fresh measurement lose its nested part. With the viewport box
 *  unchanged there is no reflow to protect against: if the viewport has moved
 *  off the anchor anyway, the reader moved it without an owned gesture, and
 *  what is on screen is the only true reading location. */
export function handoffNeedsPhysicalFreeze(scrollEl, mode, observedViewport) {
  if (mode?.kind !== 'ANCHOR_AT') return true
  if (!scrollEl || observedViewport?.element !== scrollEl) return false
  const viewportUnchanged = scrollEl.clientHeight > 0
    && Math.abs(scrollEl.clientHeight - observedViewport.height) < 1
    && Math.abs(scrollEl.clientWidth - observedViewport.width) < 1
  return viewportUnchanged && anchorModeDisplaced(scrollEl, mode)
}


/** A disclosure toggle obeys the existing reading mode instead of inventing a
 * second scroll policy. Current-response detail opened at the physical tail
 * stays in FOLLOW_BOTTOM; the current response is the whole active reply, whose
 * live activity may be presented in an earlier row than the streaming one; historical detail freezes the tapped header before
 * it grows. Other modes always freeze their current anchor, and collapse
 * preserves the existing mode because it reveals no new reading surface. */
export function modeForDisclosureToggle(
  scrollEl,
  currentMode,
  { target = null, nextOpen = false } = {},
) {
  if (currentMode?.kind === 'FOLLOW_BOTTOM') {
    if (!nextOpen) return currentMode
    const opensLiveTail = isNearPhysicalBottom(scrollEl)
      && !!target?.closest?.('[data-current-response="true"]')
    if (opensLiveTail) return currentMode
    const disclosure = target?.closest?.(
      'button.chat__activity-header, button.chat__activity-think-toggle, button.chat__tool-header, button.chat__marker-header',
    )
    return anchorModeForElement(scrollEl, disclosure)
      || anchorModeFromScroll(scrollEl)
      || currentMode
  }
  return anchorModeFromScroll(scrollEl) || currentMode
}


/** Submitting an in-message question answer resumes output inside the same
 * assistant row and may replace the card's controls immediately. Freeze the
 * exact card/offset during that card-to-stream handoff. The overlay
 * remembers the mode that owned the unanswered card: an accepted same-turn
 * answer may restore its prior FOLLOW_BOTTOM, while a reading hold remains a
 * hold. Keyboard, toolbar, pane, and orientation changes preserve the overlay;
 * only visible response activity or newer reader intent releases it. */
export function modeForQuestionSubmission(scrollEl, currentMode, questionCard = null) {
  if (!scrollEl) return currentMode
  // A question submission promises that the QUESTION stays put. A generic
  // viewport anchor can target an activity block hundreds of pixels above the
  // card—and, in a 10k-pixel assistant row, historically fell back to the row
  // itself. Address the actual card when activation supplies it; retained
  // legacy callers still get the ordinary visible-content hold.
  const anchor = anchorModeForElement(scrollEl, questionCard)
    || anchorModeFromScroll(scrollEl)
  if (!anchor) return currentMode
  // questionSubmitBaseMode records the reader's intent behind the unanswered
  // card so a continuation can restore it. A reader parked at the physical tail
  // is "watching the tail" whether the live mode is FOLLOW_BOTTOM or a settled
  // PIN / at-bottom anchor whose automatic follow-arm was already retired — the
  // common case where a short intro + question card ends the stream before its
  // reservation fills, settling the pin (settledPinMode) at the bottom. Only
  // FOLLOW_BOTTOM used to count as follow intent, so answering such a card left
  // the continuation stranded without autoscroll. Normalize an at-tail base to
  // FOLLOW_BOTTOM here (the layer that still has the live scroll position) so
  // the existing resume path re-follows; a hold up-thread stays a hold.
  const baseMode = currentMode?.questionSubmitBaseMode
    || (currentMode?.kind !== 'FOLLOW_BOTTOM' && isNearPhysicalBottom(scrollEl)
      ? { kind: 'FOLLOW_BOTTOM' }
      : currentMode)
  return {
    ...anchor,
    questionSubmitBaseMode: baseMode,
  }
}


/** Restore live following when the first post-answer activity starts only
 * when the submitted card was itself being followed and no newer reader
 * scroll or semantic location has replaced that temporary hold. Acceptance
 * alone leaves the card anchored: it is not yet a visible continuation. */
export function modeAfterQuestionResponseStart({
  currentMode,
  submission,
  currentReaderIntentVersion,
}) {
  const submittedMode = submission?.mode
  const baseMode = submittedMode?.questionSubmitBaseMode
  if (baseMode?.kind !== 'FOLLOW_BOTTOM'
      || submission?.readerIntentVersion !== currentReaderIntentVersion) {
    return currentMode
  }
  if (currentMode === baseMode) return currentMode
  return currentMode === submittedMode ? baseMode : currentMode
}


/** A queued send changes composer/footer layout but does not add a transcript
 * row. Freeze the visible anchor before that reflow; its separately-captured
 * submit intent still decides what happens when the row is later promoted.
 * A hold taken over a pinned prompt remembers it, so another send before the
 * reader moves is still a send from that pin (shouldPinSend). */
export function modeForQueuedSubmission(scrollEl, currentMode) {
  if (!scrollEl) return currentMode
  const visible = _topmostVisibleMsg(scrollEl)
  if (!visible) return currentMode

  // A live assistant row can be split by fast-forward: its rendered content
  // is sealed into history, the steered user row is inserted, and a new live
  // assistant row continues below it. The active shell therefore cannot own a
  // queue-time anchor even though its data-key is stable during ordinary
  // streaming. Anchor to the nearest preceding transcript row instead; that
  // row survives the split and its (possibly negative) visual offset preserves
  // the exact reading position.
  let anchor = visible
  if (visible.hasAttribute?.('data-active-assistant')) {
    const rows = [...scrollEl.querySelectorAll('.chat__msg[data-key]')]
    const index = rows.indexOf(visible)
    if (index > 0) anchor = rows[index - 1]
  }

  const pinCid = pinCidOf(currentMode)
  return anchor?.dataset?.key
    ? {
        kind: 'ANCHOR_AT',
        key: anchor.dataset.key,
        offset: _scrollTopOf(scrollEl, anchor) - scrollEl.scrollTop,
        submissionLayoutHold: true,
        ...(pinCid == null ? {} : { queuedOverPinCid: pinCid }),
      }
    : currentMode
}
