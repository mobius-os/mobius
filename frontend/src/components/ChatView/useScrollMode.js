/**
 * useScrollMode — the entire scroll state machine for ChatView.
 *
 * One ref holds the current mode; one function (applyMode) is the
 * single funnel that turns a mode into a concrete `scrollTop`.
 * Layout changes (RO, content mutation, spacer recompute, keyboard)
 * re-apply the mode but never mutate it. Only user gestures and
 * explicit semantic events (send, composer intent, mount restore) mutate it.
 *
 * Modes:
 *   { kind: 'INITIAL' }           — pre-restore default; no-op
 *   { kind: 'PIN_USER_MSG', cid, followWhenFilled? }
 *                                  — user msg at top (post-send), keyed on
 *                                    the stable client `cid` (data-cid)
 *   { kind: 'FOLLOW_BOTTOM' }     — sticky-bottom for streaming
 *   { kind: 'ANCHOR_AT', key, offset, part?, targetKey?,
 *     questionSubmitBaseMode?, questionPrepareCancelMode?, submissionLayoutHold?,
 *     queuedOverPinCid? }
 *                                  — anchored at a message and, when that row
 *                                    is taller than the viewport, an ordered
 *                                    child-index path within it (including
 *                                    layout-transparent wrappers); `offset` is
 *                                    measured from the addressed element's
 *                                    top. `targetKey` gives question cards a
 *                                    stable identity across sibling changes.
 *                                    An in-message question may
 *                                    temporarily preserve its submit-time
 *                                    position across responsive geometry
 *
 * Send pinning has one rule for direct, queued, and steered messages: the
 * first visible user message always pins; every later message pins only at the
 * physical bottom/autoscroll tail at submit time. Reserved reply room is real
 * scroll distance for this decision: once the reader moves upward into it,
 * their next send must hold the exact reading position. A send, queued send,
 * or steer from an untouched pin discounts the same-width keyboard resize.
 * A live pin leaves FOLLOW_BOTTOM while its dynamic spacer is being consumed,
 * then hands off to FOLLOW_BOTTOM exactly when that reservation reaches zero.
 * A short reply never reaches the handoff and remains pinned after settle.
 * Ordinary dynamic spacer room belongs to the latest user row and is derived
 * from tail geometry, not from whether a gesture has already scrolled that row
 * into view. That keeps scrollHeight stable while the reader approaches the
 * final turn: short replies keep the remaining room, while reply/tool
 * expansion consumes it and collapse restores it. The reservation uses the
 * active scroll-box height, so a keyboard first removes now-hidden blank room;
 * only content that no longer fits makes FOLLOW_BOTTOM move. PIN_USER_MSG alone
 * keeps the largest already-observed same-width height reachable, preventing
 * keyboard close from clamping the sent row for a frame before ResizeObserver
 * can react. The other explicit exception is the transient
 * question-submit anchor: it reserves exactly enough tail room to preserve the
 * same visible card offset through keyboard, toolbar, pane, and orientation
 * changes. Only visible response activity or newer reader intent releases it.
 * Gesture-driven bottom detection reads the scroll container's geometry in
 * the scroll event itself. There is no second sentinel/observer authority
 * that can lag behind the reader and contradict the current viewport.
 *
 * User-gesture detection: pointerdown/wheel/keydown hold
 * reader ownership until the first scroll event actually arrives. Real scrolls
 * keep that ownership until scrolling settles. Physical touch contact is
 * ownership by itself (contract v1.23): while any finger is on the transcript
 * — tracked through touch events, since pointer delivery stops at the
 * `pointercancel` a native pan fires — the quiet edge cannot settle, the
 * no-scroll dead-man cannot release, and every gated layout commit waits; the
 * lift restarts the quiet edge so one contact episode settles exactly once.
 * Native `scrollend` can finish
 * the handoff early; the same 250ms quiet edge guarantees it when browsers
 * advertise that event but fail to deliver it: the hot event path records
 * intent and exact physical-tail arrival only, then derives and persists the
 * final anchor and resizes reservation once after momentum stops. Wheel input
 * is released early only when its direction is exactly clamped at the matching
 * edge; elapsed frames cannot prove that an in-range gesture was a no-op under
 * renderer load. Outside that handoff/settle window, scrolls come from our
 * applyMode or browser clamps and are ignored.
 *
 * See ARCHITECTURE.md "Chat scroll + steer contract" for the full design.
 */


import { dpx } from '../../lib/desktopDensity.js'
import { useState, useRef, useLayoutEffect, useCallback, useMemo } from 'react'
import { flushSync } from 'react-dom'
import { softKeyboardShowing } from '../../lib/softKeyboard.js'
import { isTouchPrimary } from '../../lib/pointerPrimary.js'
import { BEFORE_SHELL_RELOAD_EVENT } from '../../lib/shellReloadEvents.js'
import { captureLayoutSpace, clientLengthToLayout } from '../../lib/layoutSpace.js'
import {
  _anchorEl,
  answerPlaceFromScroll,
  conversationEndRoom,
  _anchorReapplyNeeded,
  _anchorRow,
  _computeSpacerH,
  _lastUserRowEl,
  _pinReapplyNeeded,
  _pinnedUserEl,
  _scrollTopOf,
  anchorModeFromScroll,
  applyMode,
  contentHoldModeFromScroll,
  conversationPlaceFromScroll,
  readPlaceFromScroll,
  readPlaceTop,
  replyHoldAfterFold,
  answerRecordPending,
  entryHoldAfterRemoval,
  entryHoldOnWork,
  followTopAboveQuestion,
  isQuestionSubmissionMode,
  modeForInlineEditorGrowth,
  modeForInlineEditorReveal,
  modeForInlineEditorTailResize,
  modeForQuestionEditingViewportChange,
  nextPinViewportHeight,
  openQuestionCount,
  physicalBottomAnchorModeFromScroll,
  questionAtTail,
  questionFootHeight,
  requestInView,
  topRevealAnchorMode,
} from './scroll/geometry.js'
import {
  followStickBand,
  composerTailIntentRequestsFollow,
  entrySubmitAtTail,
  isNearPhysicalBottom,
  delayedSendWillPin,
  gestureLayoutRetryDelay,
  handoffNeedsPhysicalFreeze,
  layoutMayOwnScroll,
  modeAfterQuestionResponseStart,
  modeAfterReaderGesture,
  modeAfterSpacerResize,
  modeAfterTerminalLayout,
  modeForChatExit,
  modeForDisclosureToggle,
  modeForForegroundReturn,
  modeForQuestionSubmission,
  modeForQueuedSubmission,
  modeForScrollTransition,
  nestedReaderTargetOwnsInput,
  paginationViewportCompensationAllowed,
  readerInputDisclosureTarget,
  readerInputClaimsPhysicalTail,
  readerInputEscapeDirection,
  readerInputMayScroll,
  readerInputNeedsFrameRelease,
  readerIntentAfterScroll,
  readerInputIsLayoutPress,
  entrySubmitFollow,
  modeAfterEntryAnswerResponse,
  readerScrollEscapeDirection,
  scrollAuthorityAllowsCommit,
  settledPinMode,
  pinCidOf,
  shouldPinSend,
  terminalLayoutAuthority,
} from './scroll/policy.js'
import {
  _modeForPersistence,
  entryRestoreDecision,
  readingLayoutPending,
} from './scroll/restore.js'
import {
  forgetReadingPosition,
  hasReadingPosition,
  readingPositionFor,
  writeReadingPosition,
} from './scroll/readingPositions.js'
import { restingFootHeight } from './footHeight.js'


// Mount/gesture timing belongs to the browser coordinator, not scroll policy.
const REVEAL_CAP_MS = 1500
const PREPARING_REVEAL_CAP_MS = 5000
const GESTURE_SETTLE_MS = 250
const PENDING_GESTURE_CAP_MS = 2000
const QUESTION_PREPARE_MAX_AGE_MS = 2000
// Breathing room above a question card's top edge when the question nudge
// reveals it, so its prompt sits just below the top fade rather than flush
// against the viewport edge.
const QUESTION_REVEAL_TOP_GAP = 16

// Bounded, content-free diagnostics. Recurring scroll bugs used to require
// reconstructing races from screenshots and guesses; this keeps the last
// controller transitions and actual automatic writes without recording any
// message text, message keys, or pin cids.
const SCROLL_TRACE_LIMIT = 80

export function _scrollModeForDiagnostics(mode) {
  if (!mode?.kind) return { kind: 'NONE' }
  return {
    kind: mode.kind,
    ...(mode.kind === 'PIN_USER_MSG'
      ? { armed: !!mode.followWhenFilled }
      : {}),
  }
}

function _scrollGeometryForDiagnostics(scrollEl) {
  if (!scrollEl) return null
  const spacerH = scrollEl.querySelector?.('.spacer-dynamic')?.offsetHeight || 0
  return {
    top: Math.round(scrollEl.scrollTop || 0),
    height: Math.round(scrollEl.scrollHeight || 0),
    viewport: Math.round(scrollEl.clientHeight || 0),
    spacer: Math.round(spacerH),
  }
}

// Full reset of the reader's gesture-intent record (chat change / surface
// replacement). Mutates in place so every closure holding the ref's object
// keeps observing the one live gesture.
function _resetReaderGesture(gesture) {
  gesture.dirty = false
  gesture.reachedBottom = false
  gesture.escaped = false
  gesture.lastScrollTop = null
  gesture.claimedSequence = null
  gesture.disclosureOwns = false
  gesture.touchStartY = null
  gesture.touchStartTarget = null
  gesture.touchEndChecked = false
}

function _appendScrollTrace(bucket, entry) {
  if (typeof window === 'undefined') return
  const existing = window.__mobiusChatScrollTrace
  const trace = existing?.version === 1
    ? existing
    : { version: 1, transitions: [], writes: [], events: [] }
  const rows = Array.isArray(trace[bucket])
    ? trace[bucket]
    : (trace[bucket] = [])
  rows.push(entry)
  if (rows.length > SCROLL_TRACE_LIMIT) {
    rows.splice(0, rows.length - SCROLL_TRACE_LIMIT)
  }
  window.__mobiusChatScrollTrace = trace
}

const NEVER_DETACHED = Object.freeze({ current: false })

/** The entry phases whose transcript may be on screen. A safe cached window can
 * prepare while its freshness check runs; history and progressive preparation
 * stay hidden, and `cached` is granted only after its saved coordinate is known
 * to be covered. Such a frame, idle or mid-reply, shows at once at the reader's
 * position, and the activation verdict and stream catch-up reconcile beneath
 * it into the same active assistant row. */
const phaseShows = phase => phase === 'cached' || phase === 'stream-catchup' || phase === 'ready'

/**
 * Hook that owns the chat scroll subsystem.
 *
 * See the module docblock for the `modeRef.current` tagged union.
 *
 * The caller is expected to:
 *   - Treat `modeRef` as read-only snapshot state. Route send, queue,
 *     pagination, and foreground lifecycle events through the semantic
 *     controller methods returned by this hook.
 *   - Read `gestureWindowUntilRef.current` in any custom scroll
 *     handlers (e.g., pagination triggers) to gate on user intent
 *   - Paint the scroll container only while `shown`.
 *
 * @param {object} args
 * @param {string} args.chatId
 * @param {React.RefObject<HTMLElement>} args.scrollRef
 *   The `.chat__scroll` container ref.
 * @param {React.RefObject<HTMLElement>} args.spacerRef
 *   The dynamic spacer at the bottom of `.chat__list`.
 * @param {React.RefObject<HTMLElement>} args.lastUserMsgRef
 *   The most recent visible user message element.
 * @param {React.RefObject<HTMLElement>} args.chatRef
 *   The `.chat` root whose composer-clearance CSS variable is scroll geometry.
 * @param {React.RefObject<HTMLElement>} args.footRef
 *   The overlaid composer element measured by the scroll owner.
 * @param {Array<object>} args.messages
 *   Persisted message list. Row-count changes reinstall the DOM owner; content
 *   growth stays on its ResizeObserver so streaming cannot settle a gesture.
 * @param {React.MutableRefObject<Array<object>>} args.messagesRef
 *   Synchronous mirror for restore-time anchor validation.
 * @param {'history'|'cache-validating'|'cached'|'stream-catchup'|'preparing'|'ready'} args.initialEntryPhase
 *   History blocks reveal, cached is a caller-validated restoration window,
 *   cache-validating mounts a complete cached window behind the gate so its
 *   exact nested coordinate can be checked, stream-catchup is an authoritative
 *   running frame whose transport replay may still reconcile in place,
 *   preparing is a hidden progressive cold render, and ready means settled
 *   authoritative history.
 * @param {() => void} [args.onCachedCoordinateReady]
 *   Promotes a hidden validation cache after its exact saved part resolves.
 * @param {boolean} args.ownsReadingPosition
 *   True only for the physical ChatView participating in the active workspace
 *   handoff. Retained hidden owners may keep DOM geometry, but never consume
 *   or write the logical chat's one durable reading coordinate.
 * @param {React.MutableRefObject<boolean>} [args.tailDetachedRef]
 *   True while the loaded window stops short of the latest message. Its
 *   physical bottom is then not the conversation tail: reaching it holds an
 *   exact ANCHOR_AT instead of entering FOLLOW_BOTTOM (which would glue the
 *   reader to every appended newer page), and no reply-room spacer is
 *   reserved below a user row that is not the latest.
 */
export default function useScrollMode({
  chatId,
  scrollRef,
  spacerRef,
  lastUserMsgRef,
  chatRef,
  footRef,
  messages,
  messagesRef,
  initialEntryPhase,
  onCachedCoordinateReady,
  ownsReadingPosition,
  readingHandoff = null,
  onReadingHandoffDone,
  tailDetachedRef = NEVER_DETACHED,
}) {
  const messageCount = messages.length
  const [revealed, setRevealed] = useState(false)
  // A tiny React mirror reruns the layout effect when a semantic transition
  // enters/leaves PIN_USER_MSG before message props necessarily change.
  // modeRef remains the synchronous source of truth; visibility still owns
  // spacer and this state is not a second mode machine.
  const [pinModeActive, setPinModeActive] = useState(false)
  // Reactive mirror of FOLLOW_BOTTOM, used only to render the jump-to-latest
  // control (contract R5a). modeRef stays the synchronous source of truth; this
  // is deliberately NOT in the main layout effect's deps, so toggling follow
  // never reinstalls the scroll controller mid-stream.
  const [following, setFollowing] = useState(false)
  // Following at all: `following` is false while questions wait below the
  // reply being followed.
  const [followingReply, setFollowingReply] = useState(false)
  // Synchronous mirror of `revealed` for reapplyActiveMode, which is called
  // from a ChatView layout effect (a closure that may pre-date the reveal
  // flip). Set inline at every setRevealed(true) so the read is never stale.
  const revealedRef = useRef(false)
  const modeRef = useRef({ kind: 'INITIAL' })
  const modeChatIdRef = useRef(null)
  // Standard and Builder may retain separate physical ChatViews for one chat.
  // This is the sole durable-position authority: only the active surface may
  // persist, and a hidden surface must re-enter through INITIAL before restore.
  const readingPositionOwnerRef = useRef(ownsReadingPosition)
  // Set as a retained surface becomes the owner, spent by the next layout pass.
  const returnedRef = useRef(false)
  // Read by the scroll effect without reinstalling it. Cleared on use, so a
  // handoff applies at most once even before Shell's release re-renders.
  const readingHandoffRef = useRef(readingHandoff)
  useLayoutEffect(() => {
    readingHandoffRef.current = readingHandoff
  }, [readingHandoff])
  // False only when mount had no deliberate reader location and therefore
  // used the automatic latest-message fallback. Passive lifecycle/viewport
  // changes must not promote that fallback into a saved reading position.
  const readerLocationExplicitRef = useRef(false)
  // A drawer result is navigation, not a new saved reading location. Preserve
  // the owner's prior coordinate until they actively scroll or send from the
  // revealed row.
  const transientSearchRevealRef = useRef(false)
  // A saved location existed but this visit could not resolve it (its row or
  // part was not in the committed window yet). That is a RETRIEVAL failure,
  // not the reader choosing the tail — so the automatic tail fallback must not
  // be written over the stored location. Without this, one unresolvable visit
  // permanently destroyed the reader's position and every later return was
  // "broken" for good rather than for one visit.
  const savedLocationUnresolvedRef = useRef(false)
  // Asks the entry restore to try that unresolved location again once a
  // later committed window may contain it (see reenterSavedLocation).
  const [savedLocationRetry, setSavedLocationRetry] = useState(0)
  const handledSavedLocationRetryRef = useRef(0)
  const gestureWindowUntilRef = useRef(0)
  const pendingGestureTimerRef = useRef(0)
  const pendingGestureReleaseRafRef = useRef(0)
  // Message commits replace listeners, not the reader's quiet deadline.
  const readerSettleTimerRef = useRef(0)
  const readerScrollElRef = useRef(null)
  const gestureSequenceRef = useRef(0)
  const resumeLayoutAfterGestureRef = useRef(null)
  // Transcript-source handoffs share the observer's guarded geometry pass;
  // sizing the reservation and applying its mode must happen before paint.
  const committedLayoutRunRef = useRef(null)
  // Synchronize each transcript-source handoff before
  // paint, including reservation consumption and an armed PIN -> FOLLOW
  // transition. The same effect-owned pass handles reader-gesture deferral
  // and conditional anchor/pin repair; no second scroll authority is created.
  // ResizeObserver owns live reveal and intrinsic media/markdown growth.
  const reapplyActiveMode = useCallback(() => {
    if (!revealedRef.current || !readingPositionOwnerRef.current) return
    committedLayoutRunRef.current?.({
      forceApply: modeRef.current.kind === 'FOLLOW_BOTTOM',
    })
  }, [])
  // Content that would change its own size waits here while the reader scrolls
  // or presses. The change and the hold that keeps the text in place then happen
  // in one task: a frame later the reader's next input could own the scroll.
  const waitingForYieldRef = useRef(new Set())
  const runWaitingForYield = useCallback(() => {
    if (!layoutMayOwnScroll(gestureWindowUntilRef.current, performance.now(), touchContactCountRef.current > 0)) return
    const runs = [...waitingForYieldRef.current]
    if (!runs.length) return
    waitingForYieldRef.current.clear()
    flushSync(() => runs.forEach(run => run()))
    // Repairs a hold only where the change moved it: a hold older than the
    // reader's last scroll must not be written again.
    reapplyActiveMode()
  }, [reapplyActiveMode])
  const frameInputRef = useRef(null)
  // What a frame in a reply needs of the reader (chatReaderContext.js).
  const reader = useMemo(() => ({
    whenYields(run) {
      waitingForYieldRef.current.add(run)
      // Not from here: this may be called while React is committing.
      queueMicrotask(runWaitingForYield)
      return () => waitingForYieldRef.current.delete(run)
    },
    frameInput: input => frameInputRef.current?.(input),
  }), [runWaitingForYield])
  const settlePendingReaderGestureRef = useRef(null)
  // A newer semantic action (Send, attention nudge) supersedes any reader
  // settlement still waiting on the quiet edge. The effect publishes its
  // local cancel closure here so those actions cannot be overwritten later.
  const discardPendingReaderSettleRef = useRef(null)
  // Question Submit must snapshot before it retires a pending gesture, while
  // the gesture's dirty state lives inside the layout effect. This bridge reads
  // the exact hold only on that rare semantic boundary, never in the hot scroll
  // path.
  // Monotonic generation for actual reader scroll intent. Send/steer snapshots
  // and every deferred/automatic geometry commit use this same authority:
  // once a newer gesture lands, older work can never regain ownership merely
  // because the gesture timing window later closes.
  const readerIntentVersionRef = useRef(0)
  // The reader generation at which an owner-requests entry hold replaced
  // following (holdWorkedEntry), for endEntryHoldForSubmit.
  const entryFollowedAtRef = useRef(null)
  // Where the latest answer from the owner-requests block was on screen at its
  // Submit (geometry.answerPlaceFromScroll), or where the conversation was when
  // the open questions stepped aside for a turn (conversationPlaceFromScroll):
  // the reservation keeps it reachable.
  const tailPlaceRef = useRef(null)
  // Where the text on screen was after the last settled position
  // (geometry.readPlaceFromScroll). The reservation keeps it reachable while
  // the view follows or holds, so nothing that leaves below the text lets it
  // slide down; new text fills the room, and the reader's next place ends it.
  const readPlaceRef = useRef(null)
  // Whether the transcript is on screen. Until it is, nobody has read a place in
  // it: a running reply can be laid out alone, before the messages above it.
  const shown = revealed && phaseShows(initialEntryPhase)
  const shownRef = useRef(false)
  // The height of questions about to step aside, reserved on top of the rest
  // until the commit without them (holdPlaceForQuestions, questionsSteppedAside).
  const leavingRoomRef = useRef(0)
  // Every mode identity records the reader generation at which it took
  // authority. This orders semantic actions against later physical movement:
  // mode identity alone can say that Jump happened, but not that the reader
  // then scrolled away before an older page response arrived.
  const modeAdoptedAtReaderIntentVersionRef = useRef(0)
  // A history prepend can make the browser emit scroll events for native
  // anchoring and/or our same-frame compensation. Preserve the transaction
  // through its message-count effect reinstall, and suppress only its exact
  // target coordinate; the page request never owns later touch or momentum.
  const paginationPrependRef = useRef(null)
  // Live touch contact with the transcript (contract R5, v1.23): while any
  // finger is physically on the glass, the gesture cannot settle, the
  // no-scroll dead-man cannot release, and no gated layout commit may run.
  // Tracked through touch events, not pointer events, because the browser
  // fires `pointercancel` and stops pointer delivery the moment native
  // scrolling claims the gesture, while touch events keep firing through the
  // pan and `touchend`/`touchcancel` reliably mark the lift. A ref, not
  // effect-local state: a transcript row committing mid-stream re-runs the
  // main layout effect without ending the reader's physical gesture.
  const touchContactCountRef = useRef(0)
  // Gesture-intent state survives effect re-runs for the same reason: the
  // gesture belongs to the reader, not to one effect instance. Reset only by
  // settlement, supersession, discard, or chat change.
  const readerGestureRef = useRef({
    dirty: false,
    reachedBottom: false,
    escaped: false,
    lastScrollTop: null,
    claimedSequence: null,
    disclosureOwns: false,
    touchStartY: null,
    touchStartTarget: null,
    touchEndChecked: false,
  })
  // A replaced/removed scroll node cannot supply a final reader coordinate.
  // Unlike an ordinary effect reinstall, none of its contact or timers may
  // cross to the new physical surface.
  const retireDetachedReaderGesture = () => {
    touchContactCountRef.current = 0
    _resetReaderGesture(readerGestureRef.current)
    readerLocationExplicitRef.current = false
    gestureWindowUntilRef.current = 0
    clearTimeout(readerSettleTimerRef.current)
    readerSettleTimerRef.current = 0
    clearTimeout(pendingGestureTimerRef.current)
    pendingGestureTimerRef.current = 0
    cancelAnimationFrame(pendingGestureReleaseRafRef.current)
    pendingGestureReleaseRafRef.current = 0
    settlePendingReaderGestureRef.current = null
    discardPendingReaderSettleRef.current = null
    resumeLayoutAfterGestureRef.current = null
    readerScrollElRef.current = null
  }
  // The chat reacts to the size of its actual scroll viewport, after Shell has
  // reconciled any visual-viewport overlay. Keeping the last observed geometry
  // across effect re-runs makes ResizeObserver the one keyboard/layout signal
  // and removes the old race between two direct visualViewport listeners. The
  // pinHeight ceiling pre-reserves a same-width keyboard close so the browser
  // cannot paint its native clamp one frame ahead of that observer.
  const observedScrollViewportRef = useRef({
    element: null,
    height: 0,
    width: 0,
    pinHeight: 0,
  })
  // Lives outside the layout effect so it survives StrictMode's
  // double-invoke in dev (and any future effect re-run). If this were
  // a local `let` inside the effect, the second invoke would reset it
  // to null and `maybeApplyMode()` would re-write scrollTop with the
  // same mode it already applied, visibly snapping the viewport.
  const lastAppliedModeRef = useRef(null)
  // The scrollTop FOLLOW_BOTTOM itself last wrote, cleared by every mode
  // transition. Send pinning reads it as the autoscroll tail while live output
  // has committed but the next layout observation has not followed it yet.
  const followTailTopRef = useRef(null)
  // The open questions end the chat for as long as they are open. While the
  // reader follows a reply above them they wait below it (contract R0): ones
  // that arrive at its end, and ones already there when the reader sends or
  // answers something. `tailQuestionRef` is how many there were at the last
  // layout pass, `questionWaitsBelowRef` that they wait below, and
  // `followEndRoomRef` the room below the reply's end that following keeps.
  const tailQuestionRef = useRef(0)
  const questionWaitsBelowRef = useRef(false)
  const followEndRoomRef = useRef(null)
  // The pinned message's offsetTop at the last PIN_USER_MSG apply. The RO
  // re-pins when this shifts (content ABOVE the message grew — an image
  // finished loading, an error/question card rendered), which the identity
  // gate above otherwise misses. Stays null when no pin is active.
  const lastPinTopRef = useRef(null)
  // The ANCHOR_AT twin of lastPinTopRef — the anchor element's offsetTop at the
  // last apply, so the post-reveal anchor clamp-repair only fires on a real
  // shift/clamp (design §2). Null when no anchor is active.
  const lastAnchorTopRef = useRef(null)
  // Set inside the layout effect to the live pane-resize runner; the returned
  // paneResized() forwards to it (null when no scroll DOM is mounted). Mirrors
  // the forceRevealRef / resumeLayoutAfterGestureRef effect-bridge pattern.
  const paneResizeRunRef = useRef(null)
  // Footer height changes are scroll geometry: the controller observes the
  // footer and publishes its list clearance in the same guarded transaction.
  // Controlled composer edits must publish their draft before a PIN -> FOLLOW
  // transition can render. React's change handler invokes this effect-owned
  // bridge after accepting the new value.
  const composerEditRunRef = useRef(null)
  // Question activation captures before the browser focuses Submit and may
  // close the software keyboard. The effect-owned bridge below commits that
  // prepared semantic mode together with spacer sizing + scrollTop before the
  // submitting render can paint.
  const questionSubmissionRunRef = useRef(null)
  const initialEntryPhaseRef = useRef(initialEntryPhase)
  initialEntryPhaseRef.current = initialEntryPhase
  // A normal reveal ends entry stabilization. A forced safety-cap reveal keeps
  // the saved anchor under layout ownership until authoritative history and
  // transcript layout settle.
  const mountStabilizingRef = useRef(true)
  const forceRevealRef = useRef(null)

  // Absolute reveal deadline for this mounted chat. This deliberately lives
  // outside the messages-dependent layout effect below: tool-rich turns can
  // re-run that effect continuously, and clearing/restarting its local safety
  // timer kept the ENTIRE transcript visibility:hidden indefinitely.
  useLayoutEffect(() => {
    revealedRef.current = false
    mountStabilizingRef.current = true
    setRevealed(false)
    let preparationDeadline = 0
    const deadline = setTimeout(() => {
      if (revealedRef.current) return
      // A pathological transcript can be deliberately preparing in bounded,
      // committed slices. Revealing at the ordinary stalled-request cap would
      // expose that incomplete prefix and let its later growth take over the
      // reader's scroll mode. Give this explicit phase its own absolute escape
      // hatch; a normal ready transition still reveals immediately through the
      // quiet-layout path below.
      if (initialEntryPhaseRef.current === 'preparing') {
        preparationDeadline = setTimeout(() => {
          if (revealedRef.current) return
          if (initialEntryPhaseRef.current !== 'ready') return
          if (forceRevealRef.current) forceRevealRef.current()
          else {
            revealedRef.current = true
            setRevealed(true)
          }
        }, PREPARING_REVEAL_CAP_MS - REVEAL_CAP_MS)
        return
      }
      // A deadline may release slow layout, never unvalidated data. `cached`
      // is assigned only after the caller proves saved-coordinate coverage.
      if (!phaseShows(initialEntryPhaseRef.current)) return
      if (forceRevealRef.current) forceRevealRef.current()
      else {
        // Defensive fallback for a mount whose scroll DOM never materialized.
        revealedRef.current = true
        setRevealed(true)
      }
    }, REVEAL_CAP_MS)
    return () => {
      clearTimeout(deadline)
      clearTimeout(preparationDeadline)
    }
  }, [chatId])

  // Geometry capture reads scrollHeight/offsetHeight, which forces a synchronous
  // reflow of the unvirtualized transcript. That is acceptable for low-frequency
  // transition/write traces (they run right after a layout write anyway), but on
  // the reader-input path it would reflow on every touchstart and first scroll
  // frame — the exact gesture-start window that must stay cheap. Those call sites
  // opt out; geometry stays on by default everywhere else.
  const recordTrace = useCallback((bucket, event, {
    from = null,
    to = null,
    scrollEl = scrollRef.current,
    captureGeometry = true,
  } = {}) => {
    _appendScrollTrace(bucket, {
      at: Math.round(typeof performance !== 'undefined' ? performance.now() : 0),
      chatId: String(chatId),
      event,
      ...(from ? { from: _scrollModeForDiagnostics(from) } : {}),
      ...(to ? { to: _scrollModeForDiagnostics(to) } : {}),
      geometry: captureGeometry ? _scrollGeometryForDiagnostics(scrollEl) : null,
    })
  }, [chatId, scrollRef])

  // The sole mode-mutation funnel. ChatView emits semantic lifecycle events
  // through the methods returned by this hook; layout and reader paths below
  // use the same transition function, so mode ownership cannot drift across
  // a collection of direct `modeRef.current = ...` writes.
  const transitionMode = useCallback((requestedMode, event) => {
    const previousMode = modeRef.current
    const proposedMode = requestedMode?.kind === 'FOLLOW_BOTTOM' && tailDetachedRef.current
      ? anchorModeFromScroll(scrollRef.current)
      : requestedMode
    const nextMode = modeForScrollTransition(previousMode, proposedMode, event)
    if (!nextMode) return previousMode
    if (nextMode === previousMode) return previousMode
    modeRef.current = nextMode
    followTailTopRef.current = null
    modeAdoptedAtReaderIntentVersionRef.current = readerIntentVersionRef.current
    const pinOwnedBefore = previousMode?.kind === 'PIN_USER_MSG'
    const pinOwnedAfter = nextMode?.kind === 'PIN_USER_MSG'
    if (pinOwnedBefore !== pinOwnedAfter) {
      setPinModeActive(pinOwnedAfter)
    }
    const followAfter = nextMode?.kind === 'FOLLOW_BOTTOM'
    const scrollEl = scrollRef.current
    // A place the reader chose, or reaching the end, settles the questions
    // waiting below: from there they are part of the tail again.
    if (nextMode.kind === 'ANCHOR_AT' || nextMode.kind === 'INITIAL'
        || (followAfter && event.startsWith('reader:') && isNearPhysicalBottom(scrollEl))) {
      questionWaitsBelowRef.current = false
    }
    // The reply to a message just sent is followed above the open questions.
    if (pinOwnedAfter && nextMode.followWhenFilled && nextMode.cid !== previousMode?.cid) {
      questionWaitsBelowRef.current = tailQuestionRef.current > 0
    }
    if (!followAfter) followEndRoomRef.current = null
    setFollowing(followAfter && !questionWaitsBelowRef.current)
    setFollowingReply(followAfter)
    if (scrollEl) scrollEl.dataset.scrollMode = nextMode.kind
    recordTrace('transitions', event, {
      from: previousMode,
      to: nextMode,
    })
    return nextMode
  }, [recordTrace, scrollRef, tailDetachedRef])

  // Follow the reply's end from here on, with the open questions below it.
  const waitBelowReply = useCallback(() => {
    questionWaitsBelowRef.current = true
    followEndRoomRef.current = null
    setFollowing(false)
  }, [])

  // The sole automatic scrollTop funnel inside the controller. `applyMode`
  // remains exported as a pure executor for unit tests, but live code routes
  // every mode-owned write through here and records only writes that actually
  // moved the viewport.
  // What the reservation keeps reachable besides the latest sent message.
  const heldPlaces = useCallback(() => (tailDetachedRef.current ? {} : {
    tailPlace: tailPlaceRef.current, readPlace: readPlaceRef.current,
  }), [tailDetachedRef])

  // The view has settled: this is where the text is from now on. A browser
  // rests up to a device pixel past the place it was given; keeping the given
  // place then stops that remainder from adding up.
  const keepReadPlace = useCallback(scrollEl => {
    const { kind } = modeRef.current
    const listEl = scrollEl.querySelector('.chat__list')
    // An answer on its way holds its own place instead of the text above it:
    // the block's heading leaves between the two when its record is drawn.
    if (!shownRef.current || (kind !== 'FOLLOW_BOTTOM' && kind !== 'ANCHOR_AT')
        || answerRecordPending(scrollEl, listEl, tailPlaceRef.current)) {
      readPlaceRef.current = null
      return
    }
    const held = readPlaceTop(scrollEl, readPlaceRef.current)
    const past = held == null ? -1 : scrollEl.scrollTop - held
    readPlaceRef.current = readPlaceFromScroll(
      scrollEl, listEl, past >= 0 && past < 2 ? held : scrollEl.scrollTop, modeRef.current,
    )
  }, [])

  const writeMode = useCallback((
    scrollEl,
    mode,
    event,
    authorityVersion = readerIntentVersionRef.current,
    { preserveReaderViewport = false } = {},
  ) => {
    if (!scrollEl || !mode) return false
    const allowed = preserveReaderViewport
      ? paginationViewportCompensationAllowed({
        capturedVersion: authorityVersion,
        currentVersion: readerIntentVersionRef.current,
      })
      : scrollAuthorityAllowsCommit({
        capturedVersion: authorityVersion,
        currentVersion: readerIntentVersionRef.current,
        gestureWindowUntil: gestureWindowUntilRef.current,
        now: performance.now(),
        touchContactActive: touchContactCountRef.current > 0,
      })
    if (!allowed) return false
    const before = scrollEl.scrollTop
    const listEl = mode.kind === 'FOLLOW_BOTTOM' && mode === modeRef.current
      ? scrollEl.querySelector('.chat__list') : null
    const waitsBelow = listEl && questionWaitsBelowRef.current
    if (waitsBelow) followEndRoomRef.current ??= questionFootHeight(listEl)
    applyMode(scrollEl, mode, waitsBelow ? {
      followTop: followTopAboveQuestion(
        scrollEl, listEl, followEndRoomRef.current, _lastUserRowEl(scrollEl), tailPlaceRef.current, readPlaceRef.current,
      ),
    } : undefined)
    if (listEl) {
      followTailTopRef.current = scrollEl.scrollTop
      if (!waitsBelow) {
        followEndRoomRef.current = conversationEndRoom(scrollEl, listEl) - (spacerRef.current?.offsetHeight || 0)
      }
    }
    if (Math.abs(scrollEl.scrollTop - before) > 0.5) {
      recordTrace('writes', event, {
        from: mode,
        to: mode,
        scrollEl,
      })
    }
    if (mode === modeRef.current) keepReadPlace(scrollEl)
    return true
  }, [keepReadPlace, recordTrace, spacerRef])

  const rememberAppliedMode = useCallback((scrollEl) => {
    const mode = modeRef.current
    lastAppliedModeRef.current = mode
    const pinnedEl = mode.kind === 'PIN_USER_MSG'
      ? _pinnedUserEl(scrollEl, mode.cid)
      : null
    const anchorEl = mode.kind === 'ANCHOR_AT'
      ? _anchorEl(scrollEl, mode)
      : null
    lastPinTopRef.current = pinnedEl?.offsetTop ?? null
    lastAnchorTopRef.current = anchorEl
      ? _scrollTopOf(scrollEl, anchorEl)
      : null
  }, [])

  const persistMode = useCallback(({ freezeToCurrentPosition = false } = {}) => {
    try {
      if (!readingPositionOwnerRef.current) return
      if (freezeToCurrentPosition
          && (!readerScrollElRef.current
            || scrollRef.current !== readerScrollElRef.current)) return
      if (transientSearchRevealRef.current) return
      if (!readerLocationExplicitRef.current) {
        // Keep a stored location this visit merely failed to resolve. Only an
        // absent location — never a retrieval failure — may be cleared here.
        // Activation can fail before the ready-phase restore gets a chance to
        // set the unresolved flag, so the still-present durable entry is also
        // direct evidence that cleanup must leave it alone.
        if (savedLocationUnresolvedRef.current
            || hasReadingPosition(chatId)) return
        forgetReadingPosition(chatId)
        return
      }
      const candidate = freezeToCurrentPosition
        ? (modeForChatExit(scrollRef.current) || modeRef.current)
        : modeRef.current
      // One persistence gate for every lifecycle path. Invalid ANCHOR_AT
      // geometry is normalized before it reaches storage. Live
      // FOLLOW_BOTTOM/PIN_USER_MSG remains observable while mounted; the
      // restore gate settles those modes on the next mount.
      const mode = _modeForPersistence(
        candidate, messagesRef.current, scrollRef.current,
      )
      if (mode && mode.kind !== 'INITIAL') {
        if (freezeToCurrentPosition) {
          transitionMode(mode, 'lifecycle:chat-exit')
        }
        // `defaultTail` marks a manufactured fallback, never a stored
        // location: persisting it makes the next mount misread a good entry
        // as unresolved and freeze that chat's position until the reader
        // scrolls.
        const { defaultTail: _fallback, ...durable } = mode
        writeReadingPosition(chatId, durable)
      } else {
        forgetReadingPosition(chatId)
      }
    } catch {}
  }, [chatId, messagesRef, scrollRef, transitionMode])

  // Transfer the logical chat's one durable coordinate with visibility. The
  // outgoing owner persists before relinquishing authority; the incoming owner
  // restores through INITIAL. A retained surface that begins hidden does neither.
  useLayoutEffect(() => {
    const wasOwner = readingPositionOwnerRef.current
    if (wasOwner === ownsReadingPosition) return

    if (wasOwner) {
      // Leaving this surface ends its gesture before freezing the coordinate.
      // A same-surface controller reinstall, by contrast, must keep the
      // gesture open until its actual scrollend/quiet edge.
      touchContactCountRef.current = 0
      settlePendingReaderGestureRef.current?.({ exiting: true })
      if (modeRef.current.kind !== 'INITIAL'
          && !(savedLocationUnresolvedRef.current
            && !readerLocationExplicitRef.current)) {
        readerLocationExplicitRef.current = true
        // The outgoing controller's settle bridge remains available through
        // React's cleanup-before-setup handoff. Preserve its resulting address:
        // re-measuring after a world reflow can lose its
        // nested part. Live FOLLOW/PIN modes still need one physical freeze,
        // as does an anchor the reader moved off without an owned gesture.
        persistMode({
          freezeToCurrentPosition: handoffNeedsPhysicalFreeze(
            scrollRef.current,
            modeRef.current,
            observedScrollViewportRef.current,
          ),
        })
      }
      readingPositionOwnerRef.current = false
      // This visit ended before the handoff applied; a later one uses the
      // saved position instead.
      const handoff = readingHandoffRef.current
      if (handoff) {
        readingHandoffRef.current = null
        onReadingHandoffDone?.(handoff)
      }
      return
    }

    readingPositionOwnerRef.current = true
    returnedRef.current = true
    readerLocationExplicitRef.current = false
    savedLocationUnresolvedRef.current = false
    transitionMode({ kind: 'INITIAL' }, 'lifecycle:position-owner-enter')
  }, [ownsReadingPosition, persistMode, transitionMode, onReadingHandoffDone])

  const settleNonPin = useCallback(({
    retireFollow = false,
    event = 'send:hold-current',
  } = {}) => {
    readerLocationExplicitRef.current = true
    const kind = modeRef.current?.kind
    if (kind !== 'PIN_USER_MSG'
        && !(retireFollow && kind === 'FOLLOW_BOTTOM')) {
      return modeRef.current
    }
    const anchor = contentHoldModeFromScroll(scrollRef.current)
    return anchor ? transitionMode(anchor, event) : modeRef.current
  }, [scrollRef, transitionMode])

  // A semantic action snapshots the geometry that the reader just chose, then
  // supersedes every unfinished part of the older gesture. Keep that ordering
  // inside the scroll owner: exposing the gesture timer + intent generation to
  // ChatView made each new send entrypoint responsible for reproducing the same
  // easy-to-miss sequence.
  const supersedePendingReaderGesture = useCallback(() => {
    discardPendingReaderSettleRef.current?.()
    gestureSequenceRef.current += 1
    gestureWindowUntilRef.current = 0
    clearTimeout(pendingGestureTimerRef.current)
    pendingGestureTimerRef.current = 0
    cancelAnimationFrame(pendingGestureReleaseRafRef.current)
    pendingGestureReleaseRafRef.current = 0
    resumeLayoutAfterGestureRef.current?.()
  }, [])

  // The decision a send makes, read without settling anything. An action that
  // waits before it sends (Fast-forward waits for the queued row's save) reads
  // it at the press and passes it to captureSendIntent as `previousIntent`: a
  // live reply can grow under a held view during the wait, and the reader
  // chose where they were when they pressed. Real movement after the press
  // starts a newer reader intent, which then decides from current geometry.
  const readSendIntent = useCallback(({
    canPin = true,
    isFirstUserMsg = false,
    previousIntent = null,
  } = {}) => {
    const readerIntentVersion = readerIntentVersionRef.current
    const willPinNow = canPin && shouldPinSend({
      scrollEl: scrollRef.current,
      mode: modeRef.current,
      isFirstUserMsg,
      followTailTop: followTailTopRef.current,
      keyboardPinViewport: pinCidOf(modeRef.current) != null
        && modeAdoptedAtReaderIntentVersionRef.current === readerIntentVersion
        && isTouchPrimary() && softKeyboardShowing()
        ? observedScrollViewportRef.current : null,
    })
    const intent = {
      willPin: delayedSendWillPin({
        previousIntent: canPin ? previousIntent : null,
        readerIntentVersion,
        willPinNow,
      }),
      readerIntentVersion,
    }
    return intent
  }, [scrollRef])

  const captureSendIntent = useCallback((options = {}) => {
    transientSearchRevealRef.current = false
    const intent = readSendIntent(options)
    // A send that does not pin holds the place just scrolled to, not the one
    // held before that scroll.
    if (!intent.willPin) settlePendingReaderGestureRef.current?.()
    supersedePendingReaderGesture()
    return intent
  }, [readSendIntent, supersedePendingReaderGesture])

  const sendIntentIsCurrent = useCallback(intent => (
    !!intent
    && intent.readerIntentVersion === readerIntentVersionRef.current
  ), [])

  const commitSendIntent = useCallback(({
    cid,
    intent,
    fallbackWillPin = false,
  }) => {
    readerLocationExplicitRef.current = true
    if (intent && !sendIntentIsCurrent(intent)) {
      return settleNonPin({
        retireFollow: true,
        event: 'send:reader-overrode-delayed-pin',
      })
    }
    const willPin = intent ? intent.willPin : fallbackWillPin
    if (willPin && cid != null) {
      return transitionMode({
        kind: 'PIN_USER_MSG',
        cid,
        followWhenFilled: true,
      }, 'send:pin-user-message')
    }
    return settleNonPin({
      retireFollow: true,
      event: 'send:hold-current',
    })
  }, [sendIntentIsCurrent, settleNonPin, transitionMode])

  const settleSendIntent = useCallback(({
    intent,
    retireFollow = false,
    event = 'send:hold-current',
  } = {}) => {
    if (intent && !sendIntentIsCurrent(intent)) return modeRef.current
    return settleNonPin({ retireFollow, event })
  }, [sendIntentIsCurrent, settleNonPin])

  const freezeQueuedSubmission = useCallback(() => {
    readerLocationExplicitRef.current = true
    return transitionMode(
      modeForQueuedSubmission(scrollRef.current, modeRef.current),
      'send:queue-freeze',
    )
  }, [scrollRef, transitionMode])

  // Resume replaces its own recovery card with a one-line notice and the
  // resumed reply's first row, which can be shorter. A reader holding a
  // position at the tail (where the paused-turn nudge lands) would see the
  // browser clamp the text down by that difference. Take the queued send's
  // transient submission hold instead: its exact reachability deficit keeps
  // the visible text still until the reply grows into it or the reader moves.
  // Follow and pins keep their own layout ownership.
  const holdForResume = useCallback(() => {
    if (modeRef.current?.kind !== 'ANCHOR_AT') return modeRef.current
    settlePendingReaderGestureRef.current?.()
    supersedePendingReaderGesture()
    readerLocationExplicitRef.current = true
    return transitionMode(
      modeForQueuedSubmission(scrollRef.current, modeRef.current),
      'resume:hold',
    )
  }, [scrollRef, supersedePendingReaderGesture, transitionMode])

  const prepareQuestionSubmission = useCallback((questionCard) => {
    // Preserve a real reader scroll that may have positioned the card just
    // before activation. Pointerdown itself can open the gesture gate, but it
    // has not changed the reader generation unless an actual scroll occurs.
    settlePendingReaderGestureRef.current?.()
    const cancelBaseMode = modeRef.current
    const proposedMode = modeForQuestionSubmission(
      scrollRef.current, modeRef.current, questionCard,
    )
    if (!isQuestionSubmissionMode(proposedMode)) return null
    // The press itself is the activation boundary. Commit the semantic hold
    // and its known full-height reservation now, before native button focus can
    // dismiss a software keyboard or clamp the scroll range for one paint.
    // This also closes the generic pointer gesture gate opened while the event
    // bubbled through the scroll box; a later wheel/drag starts a fresh reader
    // generation and can therefore invalidate this preparation honestly.
    readerLocationExplicitRef.current = true
    supersedePendingReaderGesture()
    const mode = transitionMode({
      ...proposedMode,
      // Cancellation belongs to this one activation, not to a successful
      // response handoff. A retry over a failed submission therefore returns
      // to that failed-card hold rather than flattening all the way to follow.
      questionPrepareCancelMode: cancelBaseMode,
    }, 'send:question-prepare')
    const prepared = {
      mode,
      questionCard,
      readerIntentVersion: readerIntentVersionRef.current,
      preparedAt: Date.now(),
    }
    questionSubmissionRunRef.current?.({
      mode,
      authorityVersion: prepared.readerIntentVersion,
      event: 'send:question-prepare',
      writePosition: false,
      explicitSemantic: true,
    })
    return prepared
  }, [scrollRef, supersedePendingReaderGesture, transitionMode])

  const cancelQuestionSubmission = useCallback((prepared) => {
    if (!prepared?.mode
        || modeRef.current !== prepared.mode
        || prepared.readerIntentVersion !== readerIntentVersionRef.current) return false
    const baseMode = prepared.mode.questionPrepareCancelMode
    if (!baseMode) return false
    const mode = transitionMode(baseMode, 'send:question-prepare-cancel')
    questionSubmissionRunRef.current?.({
      mode,
      authorityVersion: prepared.readerIntentVersion,
      event: 'send:question-prepare-cancel',
    })
    return true
  }, [transitionMode])

  const freezeQuestionSubmission = useCallback((context = null) => {
    // A real wheel/touch scroll can update the viewport and reader generation
    // before its 250ms quiet settlement publishes ANCHOR_AT. Commit that
    // reader-owned location before choosing the pre-submit base; discarding the
    // settlement first would preserve a stale FOLLOW_BOTTOM and yank the reader
    // back to the tail when the answer resumes.
    settlePendingReaderGestureRef.current?.()
    const prepared = context?.preparedSubmission
    const preparedIsCurrent = !!(
      prepared?.mode
      && prepared.mode === modeRef.current
      && prepared.readerIntentVersion === readerIntentVersionRef.current
      && Date.now() - prepared.preparedAt <= QUESTION_PREPARE_MAX_AGE_MS
      && prepared.questionCard?.isConnected !== false
    )
    const nextMode = preparedIsCurrent
      ? prepared.mode
      : modeForQuestionSubmission(
          scrollRef.current,
          modeRef.current,
          context?.questionCard,
        )
    // Submit is a newer semantic reading action. Its current-geometry snapshot
    // must not be replaced a few milliseconds later by the quiet settlement of
    // the scroll that positioned the question card.
    readerLocationExplicitRef.current = true
    supersedePendingReaderGesture()
    const mode = transitionMode(
      nextMode,
      'send:question-freeze',
    )
    // The semantic transition, reservation, and position write are one visible
    // transaction. Leaving spacer sizing to a later ResizeObserver frame lets
    // a keyboard-close clamp or active→durable source commit paint the card at
    // an intermediate position before the anchor repairs it.
    questionSubmissionRunRef.current?.({
      mode,
      authorityVersion: readerIntentVersionRef.current,
    })
    return {
      mode,
      readerIntentVersion: readerIntentVersionRef.current,
    }
  }, [scrollRef, supersedePendingReaderGesture, transitionMode])

  const resumeQuestionSubmissionOnResponse = useCallback((submission) => {
    const nextMode = modeAfterQuestionResponseStart({
      currentMode: modeRef.current,
      submission,
      currentReaderIntentVersion: readerIntentVersionRef.current,
    })
    if (nextMode === modeRef.current) return modeRef.current
    const mode = transitionMode(nextMode, 'stream:question-response-follow')
    // Response release consumes the question reservation before following the
    // real tail. This is the same effect-owned atomic transaction as Submit;
    // if a resting touch owns the viewport, spacer + write are deferred and
    // replayed together when contact ends rather than marking a failed write.
    questionSubmissionRunRef.current?.({
      mode,
      authorityVersion: submission.readerIntentVersion,
      event: 'stream:question-response-follow',
    })
    return mode
  }, [transitionMode])

  /** Remember authority, never geometry, at request start. Mode identity is
   * needed because Send and question submission are newer semantic actions
   * even when no physical scroll advanced the reader generation. */
  const capturePaginationRequest = useCallback(
    () => ({
      readerIntentVersion: readerIntentVersionRef.current,
      mode: modeRef.current,
    }),
    [],
  )

  /** Capture the latest reader coordinate only after an older page arrives.
   * Network time may contain more momentum/touch movement, so a request-start
   * anchor is already stale by the time the prepend commits. A stronger mode
   * chosen after the request began (for example Jump to latest or Send) keeps
   * its semantic ownership while the prepend is compensated. */
  const preparePaginationPrepend = useCallback((request) => {
    const scrollEl = scrollRef.current
    const currentReaderIntentVersion = readerIntentVersionRef.current
    const activeMode = modeRef.current
    // A changed reader generation is physical movement, whose latest anchor
    // must win even if modeRef has not reached the gesture's quiet edge yet.
    // A changed strong mode wins only while it is still the newest authority;
    // identity by itself cannot order Jump followed by a later upward scroll.
    const newerModeOwnsLayout = request?.mode !== activeMode
      && modeAdoptedAtReaderIntentVersionRef.current
        === currentReaderIntentVersion
      && (activeMode?.kind === 'FOLLOW_BOTTOM'
        || activeMode?.kind === 'PIN_USER_MSG'
        || isQuestionSubmissionMode(activeMode))
    const proposedMode = newerModeOwnsLayout
      ? activeMode
      : anchorModeFromScroll(scrollEl)
    if (!scrollEl || !proposedMode) return null
    readerLocationExplicitRef.current = true
    const mode = transitionMode(
      proposedMode,
      newerModeOwnsLayout
        ? 'reader:paginate-preserve-newer-mode'
        : 'reader:paginate-anchor',
    )
    const snapshot = {
      mode,
      readerIntentVersion: currentReaderIntentVersion,
      scrollEl,
      scrollTopBeforeCommit: scrollEl.scrollTop,
      targetScrollTop: null,
      clearRaf: 0,
    }
    const previous = paginationPrependRef.current
    if (previous?.clearRaf) cancelAnimationFrame(previous.clearRaf)
    paginationPrependRef.current = snapshot
    return snapshot
  }, [scrollRef, transitionMode])

  /** Complete the prepend in the same task as its React commit. This is a
   * viewport compensation, not a new location: it is therefore the one
   * scrollTop write allowed under an ongoing gesture/touch, and only while the
   * captured reader generation is still current. */
  const restorePaginationPrepend = useCallback((snapshot) => {
    const scrollEl = scrollRef.current
    if (paginationPrependRef.current !== snapshot
        || !scrollEl
        || snapshot?.scrollEl !== scrollEl
        || !snapshot?.mode
        || modeRef.current !== snapshot.mode
        || !paginationViewportCompensationAllowed({
          capturedVersion: snapshot.readerIntentVersion,
          currentVersion: readerIntentVersionRef.current,
        })) {
      if (paginationPrependRef.current === snapshot) {
        paginationPrependRef.current = null
      }
      return false
    }
    if (!writeMode(
      scrollEl,
      snapshot.mode,
      'pagination:prepend-preserve',
      snapshot.readerIntentVersion,
      { preserveReaderViewport: true },
    )) {
      if (paginationPrependRef.current === snapshot) {
        paginationPrependRef.current = null
      }
      return false
    }
    const compensationDelta = scrollEl.scrollTop - snapshot.scrollTopBeforeCommit
    const gesture = readerGestureRef.current
    if (Number.isFinite(gesture.lastScrollTop)) {
      // Momentum direction is measured in scrollTop coordinates. Prepending
      // rows translates that coordinate space without changing direction, so
      // carry the live gesture's baseline through the same translation.
      gesture.lastScrollTop += compensationDelta
    }
    snapshot.targetScrollTop = scrollEl.scrollTop
    snapshot.clearRaf = requestAnimationFrame(() => {
      if (paginationPrependRef.current === snapshot) {
        paginationPrependRef.current = null
      }
    })
    lastAppliedModeRef.current = snapshot.mode
    const anchorEl = _anchorEl(scrollEl, snapshot.mode)
    lastAnchorTopRef.current = anchorEl
      ? _scrollTopOf(scrollEl, anchorEl)
      : null
    lastPinTopRef.current = null
    persistMode()
    return true
  }, [persistMode, scrollRef, writeMode])

  /** One held search result reveal; unlike a reader gesture it is never
   * persisted over the owner's saved location. */
  const revealAnchor = useCallback((key, offset = 96, exactTarget = null) => {
    const scrollEl = scrollRef.current
    const row = _anchorRow(scrollEl, key)
    if (!scrollEl || !row) return false
    let anchorOffset = offset
    const targetRect = exactTarget?.getBoundingClientRect?.()
    const rowRect = row.getBoundingClientRect?.()
    if (Number.isFinite(targetRect?.top) && Number.isFinite(rowRect?.top)) {
      const targetDelta = clientLengthToLayout(
        targetRect.top - rowRect.top,
        captureLayoutSpace(scrollEl),
      )
      if (Number.isFinite(targetDelta)) anchorOffset -= targetDelta
    }
    supersedePendingReaderGesture()
    transientSearchRevealRef.current = true
    readerLocationExplicitRef.current = false
    const mode = transitionMode(
      { kind: 'ANCHOR_AT', key: row.dataset.key, offset: anchorOffset },
      'search:reveal-anchor',
    )
    const authorityVersion = readerIntentVersionRef.current
    writeMode(scrollEl, mode, 'search:reveal-anchor', authorityVersion)
    lastAppliedModeRef.current = mode
    return true
  }, [scrollRef, supersedePendingReaderGesture, transitionMode, writeMode])

  // The tail was shown only because the saved location could not be read
  // (the server was unreachable). After the next committed window, restore
  // that location as a fresh entry would, unless the reader has moved since.
  const reenterSavedLocation = useCallback(() => {
    setSavedLocationRetry(retry => retry + 1)
  }, [])

  const freezeForegroundReturn = useCallback(() => {
    const nextMode = modeForForegroundReturn(scrollRef.current)
    return nextMode
      ? transitionMode(nextMode, 'lifecycle:foreground-return')
      : modeRef.current
  }, [scrollRef, transitionMode])

  // Every explicit reader request below (an attention nudge, jump-to-latest)
  // is a programmatic scroll the reader asked for. Discard any pending settle
  // and close the open gesture window so the resulting scroll event is not
  // mistaken for a fresh human gesture that enables FOLLOW_BOTTOM, then adopt
  // the mode under a newer reader intent. Closing that window means its own
  // release will not run, so resume what the gesture held back (deferred
  // layout, a hidden entry's reveal) here: whoever closes the window owns it.
  const applyExplicitReaderMode = useCallback((
    scrollEl,
    proposedMode,
    event,
    writeEvent = event,
  ) => {
    discardPendingReaderSettleRef.current?.()
    gestureWindowUntilRef.current = 0
    readerIntentVersionRef.current += 1
    const authorityVersion = readerIntentVersionRef.current
    readerLocationExplicitRef.current = true
    const mode = transitionMode(proposedMode, event)
    writeMode(scrollEl, mode, writeEvent, authorityVersion)
    lastAppliedModeRef.current = mode
    persistMode()
    resumeLayoutAfterGestureRef.current?.()
  }, [persistMode, transitionMode, writeMode])

  // A sticky attention nudge (question or paused turn) is an explicit reader
  // request, but not a scroll gesture inside `.chat__scroll`. Route it through
  // the controller anyway:
  // the old `element.scrollIntoView({block:'nearest'})` stopped as soon as the
  // question/Resume card intersected the scroll viewport, even when the
  // absolutely positioned composer still covered its primary action. It also
  // left modeRef describing the old reading position. Anchor the true physical
  // tail in hold mode instead.
  const revealConversationTail = useCallback(() => {
    const scrollEl = scrollRef.current
    const nextMode = physicalBottomAnchorModeFromScroll(scrollEl)
    if (!scrollEl || !nextMode) return
    applyExplicitReaderMode(scrollEl, nextMode, 'reader:attention-nudge-tail')
  }, [applyExplicitReaderMode, scrollRef])

  // The question nudge is a stronger promise than the resume nudge: the reader
  // wants to READ the question, so land them at the TOP of the card (its
  // prompt), not the physical tail where a tall card shows only its submit
  // action with the prompt scrolled off above. Anchor the card's top a small
  // gap below the usable viewport top; a card that fits stays fully visible,
  // and a taller one leaves its action one scroll down. Falls back to the tail
  // reveal when the card node or its owning row can't be resolved.
  const revealPendingQuestion = useCallback((cardEl) => {
    const scrollEl = scrollRef.current
    if (!scrollEl) return
    const nextMode = topRevealAnchorMode(scrollEl, cardEl, dpx(QUESTION_REVEAL_TOP_GAP))
    if (!nextMode) {
      revealConversationTail()
      return
    }
    applyExplicitReaderMode(scrollEl, nextMode, 'reader:attention-nudge-question-top')
  }, [applyExplicitReaderMode, revealConversationTail, scrollRef])

  // Part of a reply the reader just opened, or that grew under their hands:
  // moved only as far as it takes to clear the composer, from its first line.
  // One already in view leaves the reader's place alone, and so does one that
  // grew (`grown`) after they scrolled its first line away.
  const revealOpenedPart = useCallback((partEl, { grown = false } = {}) => {
    const scrollEl = scrollRef.current
    const scrollRect = scrollEl?.getBoundingClientRect()
    if (!scrollRect || !partEl) return
    const visibleBottom = Math.min(scrollRect.bottom, footRef.current?.getBoundingClientRect().top ?? Infinity)
    const { top } = partEl.getBoundingClientRect()
    if (grown && (top < scrollRect.top || top > visibleBottom)) return
    const nextMode = modeForInlineEditorReveal({
      scrollEl, editor: partEl, visibleTop: scrollRect.top, visibleBottom, fromTop: true,
    })
    if (nextMode) applyExplicitReaderMode(scrollEl, nextMode, 'reader:opened-part')
  }, [applyExplicitReaderMode, footRef, scrollRef])

  // The jump-to-latest control: unlike the question/resume nudges (which only
  // reveal a card as a settled hold), tapping "jump to latest" is an explicit
  // request to RESUME following, matching use-stick-to-bottom's scrollToBottom.
  // It re-enters FOLLOW_BOTTOM so a live stream keeps glued afterward; on an
  // idle chat it simply rests at the tail. 'reader:scroll-bottom' is the
  // transition event that may enter FOLLOW_BOTTOM.
  const followLatest = useCallback(() => {
    const scrollEl = scrollRef.current
    if (!scrollEl) return
    questionWaitsBelowRef.current = false
    applyExplicitReaderMode(
      scrollEl,
      { kind: 'FOLLOW_BOTTOM' },
      'reader:scroll-bottom',
      'reader:jump-to-latest',
    )
  }, [applyExplicitReaderMode, scrollRef])

  useLayoutEffect(() => () => {
    // Chat replacement/unmount is a real ownership boundary. Settle before
    // the persistence cleanup below snapshots the outgoing reading location.
    touchContactCountRef.current = 0
    settlePendingReaderGestureRef.current?.({ exiting: true })
    clearTimeout(pendingGestureTimerRef.current)
    cancelAnimationFrame(pendingGestureReleaseRafRef.current)
    const paginationPrepend = paginationPrependRef.current
    if (paginationPrepend?.clearRaf) {
      cancelAnimationFrame(paginationPrepend.clearRaf)
    }
    paginationPrependRef.current = null
  }, [chatId])

  // Persist mode on every chatId change so the next mount restores.
  // (Layout effect can't easily handle persistence because it runs
  // on every messages change; cleanup is only fired on chatId change.)
  useLayoutEffect(() => {
    return () => persistMode({ freezeToCurrentPosition: true })
  }, [persistMode])

  // A hard shell refresh/page background does not reliably run React's
  // cleanup after the human manually scrolls. Persist the current mode on the
  // browser lifecycle events too, so reload returns to the last reading
  // position rather than an older mode saved during the last message change.
  useLayoutEffect(() => {
    if (!ownsReadingPosition || typeof window === 'undefined') return
    const onPageLeaving = () => persistMode({ freezeToCurrentPosition: true })
    const onVisibilityChange = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        persistMode({ freezeToCurrentPosition: true })
      }
    }
    window.addEventListener('pagehide', onPageLeaving)
    window.addEventListener('beforeunload', onPageLeaving)
    window.addEventListener(BEFORE_SHELL_RELOAD_EVENT, onPageLeaving)
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => {
      window.removeEventListener('pagehide', onPageLeaving)
      window.removeEventListener('beforeunload', onPageLeaving)
      window.removeEventListener(BEFORE_SHELL_RELOAD_EVENT, onPageLeaving)
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }, [ownsReadingPosition, persistMode])

  // Single layout effect: spacer sizing, automatic scroll writes,
  // ResizeObserver layout updates (including the mobile keyboard after Shell
  // has resized), user-gesture detection, and geometry-based transitions.
  // Re-runs when transcript structure, queue presence, or chat identity changes.
  // Content-only streaming is already owned by ResizeObserver; reinstalling
  // here would settle and recreate the active gesture on every streamed chunk.
  useLayoutEffect(() => {
    if (readerScrollElRef.current
        && readerScrollElRef.current !== scrollRef.current) {
      retireDetachedReaderGesture()
    }
    // Empty chats intentionally render no scroll node. Initialize the chat
    // identity before that early return so the first send can arm its pin
    // without the newly mounted transcript being mistaken for a chat change.
    if (modeChatIdRef.current !== chatId) {
      modeChatIdRef.current = chatId
      readerIntentVersionRef.current += 1
      // A chat change replaces the physical transcript: stale contact or
      // gesture intent from the previous surface must not freeze or steer the
      // new one.
      touchContactCountRef.current = 0
      _resetReaderGesture(readerGestureRef.current)
      transitionMode({ kind: 'INITIAL' }, 'lifecycle:chat-change')
    }

    // Retained hidden workspace worlds keep their DOM but own no scroll
    // lifecycle, observers, or durable reading-position writes. Becoming the
    // active owner above re-enters through INITIAL and this effect then installs
    // the one live controller against fresh geometry.
    if (!readingPositionOwnerRef.current) return

    const scrollEl = scrollRef.current
    const spacerEl = spacerRef.current
    if (!scrollEl || !spacerEl) return
    readerScrollElRef.current = scrollEl
    // transitionMode publishes on the scroller that exists at that moment. An
    // empty chat has none when its first send lands the pin, so the scroller
    // this controller installs on must receive the mode the chat already owns.
    if (modeRef.current && scrollEl.dataset.scrollMode !== modeRef.current.kind) {
      scrollEl.dataset.scrollMode = modeRef.current.kind
    }
    const chatEl = chatRef.current
    const isQuestionEditor = target => (
      target?.dataset?.chatInlineEditor === 'question-answer'
    )
    const focusedQuestionEditor = () => {
      if (typeof document === 'undefined') return null
      const target = document.activeElement
      return isQuestionEditor(target) && scrollEl.contains?.(target) === true
        ? target
        : null
    }

    if (observedScrollViewportRef.current.element !== scrollEl) {
      observedScrollViewportRef.current = {
        element: scrollEl,
        height: scrollEl.clientHeight,
        width: scrollEl.clientWidth,
        pinHeight: scrollEl.clientHeight,
      }
    }

    // A mobile focus at the physical tail owns only the keyboard's resize,
    // not future output. Keep the evidence across staged shrinks, unless
    // a newer reading or writing action takes over.
    let questionTailFocus = null
    function captureQuestionTailFocus(editor) {
      return isQuestionEditor(editor) && isTouchPrimary() && isNearPhysicalBottom(scrollEl)
        ? { editor, height: scrollEl.clientHeight, width: scrollEl.clientWidth,
            sequence: gestureSequenceRef.current, authority: readerIntentVersionRef.current }
        : null
    }

    const listEl = scrollEl.querySelector('.chat__list')
    if (!listEl) return

    // Restore mode only after either the cache proves it contains the saved row
    // address or authoritative activation repairs/retires that address. The
    // same gate keeps a progressive cold prefix from rejecting a valid
    // deep-in-row part path.
    // Resolve the entry coordinate from the live transcript. A neutral INITIAL
    // mode means "not yet restored"; this converts it into the saved location
    // (or the validated tail fallback) — but only once at least one content row
    // exists to address. When rows have not painted yet the decision is `wait`,
    // so INITIAL is held rather than committed: committing the no-op would
    // reveal the transcript at the physical top. Progressive hidden-slice fills
    // add rows without changing `messageCount`, so this effect body's single
    // pass is not enough; the ResizeObserver and the reveal commit below call
    // this again so every path that can paint rows also re-resolves.
    const attemptEntryRestore = () => {
      const decision = entryRestoreDecision({
        mode: modeRef.current,
        saved: readingPositionFor(chatId),
        // Only the view that owns the reading position may spend it.
        handoffMode: readingPositionOwnerRef.current ? readingHandoffRef.current?.mode : null,
        messages: messagesRef.current,
        scrollEl,
        phase: initialEntryPhaseRef.current,
      })
      if (decision.action === 'idle') return
      if (decision.action === 'wait') {
        readerLocationExplicitRef.current = false
        savedLocationUnresolvedRef.current = decision.savedPresent
        return
      }
      const handoff = readingPositionOwnerRef.current ? readingHandoffRef.current : null
      if (handoff) {
        readingHandoffRef.current = null
        onReadingHandoffDone?.(handoff)
      }
      readerLocationExplicitRef.current = decision.resolved
      savedLocationUnresolvedRef.current = decision.savedPresent && !decision.resolved
      transitionMode(decision.mode, decision.liveTailHandoff
        ? 'lifecycle:same-chat-tail-handoff' : 'lifecycle:restore')
      if (initialEntryPhaseRef.current === 'cache-validating') {
        onCachedCoordinateReady?.()
      }
    }
    if (handledSavedLocationRetryRef.current !== savedLocationRetry) {
      handledSavedLocationRetryRef.current = savedLocationRetry
      // Only a location this visit failed to resolve, and only while the
      // reader has not chosen another place since, re-enters restore.
      if (savedLocationUnresolvedRef.current && !readerLocationExplicitRef.current) {
        transitionMode({ kind: 'INITIAL' }, 'lifecycle:saved-location-retry')
      }
    }
    attemptEntryRestore()
    // Semantic transitions use a fresh mode object. Identity therefore keeps
    // steady streaming from rewriting scrollTop, while the ref survives effect
    // re-runs and development-time double invocation.

    const currentAuthority = () => readerIntentVersionRef.current
    const touchContactActive = () => touchContactCountRef.current > 0
    const layoutOwnsScroll = (authorityVersion = currentAuthority()) => (
      scrollAuthorityAllowsCommit({
        capturedVersion: authorityVersion,
        currentVersion: readerIntentVersionRef.current,
        gestureWindowUntil: gestureWindowUntilRef.current,
        now: performance.now(),
        touchContactActive: touchContactActive(),
      })
    )
    let deferredGestureLayoutTimer = 0
    let deferredGestureLayoutPending = false
    const deferLayoutUntilReaderYields = (
      authorityVersion = currentAuthority(),
    ) => {
      clearTimeout(deferredGestureLayoutTimer)
      deferredGestureLayoutPending = true
      const ownershipUntil = gestureWindowUntilRef.current
      // Infinity means input has arrived but its first scroll has not. There
      // is deliberately no guessed retry delay in that phase: onScroll, the
      // no-scroll release, or the next effect instance resumes this pass.
      const delay = gestureLayoutRetryDelay(ownershipUntil, performance.now())
      if (delay == null) return
      const scheduledAuthority = authorityVersion
      deferredGestureLayoutTimer = setTimeout(() => {
        deferredGestureLayoutTimer = 0
        if (!layoutOwnsScroll(scheduledAuthority)) return
        deferredGestureLayoutPending = false
        // The observer pass that noticed the geometry change deliberately
        // yielded to reader input. Once ownership returns, replay that missed
        // write even when the semantic mode object itself did not change (the
        // common case for FOLLOW_BOTTOM while new content arrives). Calling
        // the ordinary identity-gated path here would resize the spacer but
        // leave the viewport behind the live tail forever.
        if (scrollRef.current === scrollEl) {
          syncLayout({
            forceApply: true,
            authorityVersion: scheduledAuthority,
          })
        }
      }, delay)
    }
    const replayDeferredLayoutNow = () => {
      const authorityVersion = currentAuthority()
      if (!deferredGestureLayoutPending
          || !layoutOwnsScroll(authorityVersion)) return false
      clearTimeout(deferredGestureLayoutTimer)
      deferredGestureLayoutTimer = 0
      deferredGestureLayoutPending = false
      // The footer CSS variable, compensating spacer, and semantic mode write
      // must commit in ONE task. If CSS padding + spacer land first and the
      // HOLD/ANCHOR write waits for the next timer, browser scroll anchoring
      // can paint one frame 36px away before the controller corrects it.
      syncLayout({ forceApply: true, authorityVersion })
      return true
    }
    // The entry reveal (quiet edge or cap) yields to a reader who owns the
    // viewport. Nothing else is guaranteed to ask again: a settled transcript
    // produces no resize or mutation, and the cap fires once per mount. The
    // reader yielding therefore resumes exactly the reveal it held back.
    let revealAfterReaderYields = null
    const resumeLayoutAfterGesture = () => {
      if (deferredGestureLayoutPending) {
        deferLayoutUntilReaderYields(currentAuthority())
      }
      const resumeReveal = revealAfterReaderYields
      revealAfterReaderYields = null
      resumeReveal?.()
      queueMicrotask(runWaitingForYield)
    }
    resumeLayoutAfterGestureRef.current = resumeLayoutAfterGesture

    // Read before every layout pass: did questions just arrive below a reply
    // the view follows, or below a sent message still held at the top?
    function noteTailQuestion() {
      const questions = openQuestionCount(listEl)
      const mode = modeRef.current
      if (!questions) questionWaitsBelowRef.current = false
      else if (questions > tailQuestionRef.current && revealedRef.current
          && (mode.kind === 'FOLLOW_BOTTOM' || (mode.kind === 'PIN_USER_MSG' && mode.followWhenFilled))) {
        questionWaitsBelowRef.current = true
      }
      tailQuestionRef.current = questions
      setFollowing(mode.kind === 'FOLLOW_BOTTOM' && !questionWaitsBelowRef.current)
    }

    function sizeSpacer(
      authorityVersion = currentAuthority(),
      { explicitSemantic = false } = {},
    ) {
      noteTailQuestion()
      // The list's bottom padding is derived from the absolutely-positioned
      // composer height. React commits the emptied composer / new turn footer
      // in the same render as a sent row, but the foot's ResizeObserver runs
      // after paint. If spacer math reads the OLD padding first, the later
      // --composer-h update transiently shortens the scroll range, the browser
      // clamps the fresh pin, and the next controller pass visibly nudges the
      // row upward a second time. Publish the committed foot height here,
      // before ANY list/spacer reads, so reservation + scrollTop land from one
      // geometry snapshot. Respect reader ownership: the CSS-variable write is
      // scroll geometry too and must wait with the spacer during a gesture.
      if (!explicitSemantic && !layoutOwnsScroll(authorityVersion)) {
        deferLayoutUntilReaderYields(authorityVersion)
        return
      }
      // Transfer before any layout write can measure the emptied slot as
      // the new reading position. Both full sync and resize come through here.
      const hold = replyHoldAfterFold(scrollEl, modeRef.current, readPlaceRef.current)
      if (hold !== modeRef.current) {
        transitionMode(hold, 'layout:reply-fold')
        lastAnchorTopRef.current = null
      }
      const composerHeight = footRef.current ? restingFootHeight(footRef.current) : undefined
      if (chatRef.current && Number.isFinite(composerHeight)) {
        chatRef.current.style.setProperty('--composer-h', `${composerHeight}px`)
      }
      // A sent row remounts when its optimistic identity becomes canonical.
      // Read the mounted last-user row while its React ref reattaches so that
      // brief handoff cannot collapse the reservation to zero.
      const lastUserEl = tailDetachedRef.current
        ? null
        : _lastUserRowEl(scrollEl) || lastUserMsgRef.current
      const h = _computeSpacerH(
        scrollEl, listEl, lastUserEl, modeRef.current,
        { pinViewportHeight: observedScrollViewportRef.current.pinHeight, ...heldPlaces() },
      )
      // The reservation is a pure function of tail geometry (R1). Growth above
      // the latest user row moves that row and the list together, so the
      // formula keeps the same room; an earlier "retire it for one pass" patch
      // made every later layout pass restore that room, which read as blank
      // space appearing below the chat after a disclosure.
      spacerEl.style.height = `${h + leavingRoomRef.current}px`
      // A wheel/touch/key gesture begins before the browser emits its first
      // scroll event. Do not let spacer geometry perform pin→follow in that
      // interval; the gesture-driven onScroll owns the next transition.
      const advanced = modeAfterSpacerResize(modeRef.current, h)
      if (advanced !== modeRef.current) {
        transitionMode(advanced, 'layout:reservation-filled')
        persistMode()
      }
    }

    const commitQuestionSubmission = ({
      mode,
      authorityVersion,
      event = 'send:question-freeze',
      writePosition = true,
      explicitSemantic = false,
    }) => {
      if (scrollRef.current !== scrollEl || modeRef.current !== mode) return false
      // Submit pointerdown is an explicit semantic action, not a layout task.
      // It may safely add room below the current card while the activating
      // finger is still down; ordinary resize/stream work must keep yielding.
      sizeSpacer(authorityVersion, { explicitSemantic })
      if (writePosition && !writeMode(
        scrollEl,
        mode,
        event,
        authorityVersion,
      )) return false
      rememberAppliedMode(scrollEl)
      persistMode()
      return true
    }
    questionSubmissionRunRef.current = commitQuestionSubmission

    /** Keep the focused answer fully visible above the overlaid composer, then
     * record that exact position as the ordinary reading hold. Keyboard resize,
     * native caret movement, and field growth all use this one operation.
     * `editorBottomBefore` is the field's client bottom edge before the edit
     * that resized it: at the bottom of the chat the field grows upward, like
     * the composer. */
    function revealFocusedQuestionEditor(event, {
      editor = focusedQuestionEditor(),
      nativePositionAlreadyApplied = false,
      authorityVersion = currentAuthority(),
      editorBottomBefore = null,
      beforeTypingScrollTop = null,
    } = {}) {
      if (!editor
          || focusedQuestionEditor() !== editor
          || !layoutOwnsScroll(authorityVersion)) return false
      const scrollRect = scrollEl.getBoundingClientRect?.()
      const footRect = footRef.current?.getBoundingClientRect?.()
      const visibleTop = scrollRect?.top
      const visibleBottom = Math.min(
        scrollRect?.bottom ?? Infinity,
        footRect?.top ?? Infinity,
      )
      const growthHold = modeForInlineEditorGrowth({
        scrollEl,
        editor,
        editorBottomBefore,
        visibleTop,
        visibleBottom,
        bottomBand: followStickBand(),
      })
      const revealAnchor = growthHold || modeForInlineEditorReveal({
        scrollEl,
        editor,
        visibleTop,
        visibleBottom,
        beforeTypingScrollTop,
      })
      const nextMode = modeForQuestionEditingViewportChange(
        modeRef.current,
        revealAnchor || anchorModeFromScroll(scrollEl),
      )
      if (nextMode === modeRef.current) {
        // The native scroll may have moved away from an otherwise unchanged
        // hold; that is exactly the position the keystroke is meant to keep.
        if (revealAnchor && beforeTypingScrollTop != null
            && nextMode.kind === 'ANCHOR_AT' && !isQuestionSubmissionMode(nextMode)) {
          applyLayoutMode(event, authorityVersion)
        } else if (nativePositionAlreadyApplied
            && modeRef.current?.kind === 'ANCHOR_AT'
            && !isQuestionSubmissionMode(modeRef.current)) {
          rememberAppliedMode(scrollEl)
        }
        return false
      }
      readerLocationExplicitRef.current = true
      transitionMode(nextMode, event)
      persistMode()
      if (revealAnchor === nextMode) {
        applyLayoutMode(event, authorityVersion)
      } else if (nativePositionAlreadyApplied) {
        rememberAppliedMode(scrollEl)
      }
      return true
    }

    function questionFocusTailMode(authorityVersion) {
      const intent = questionTailFocus
      if (!intent) return null
      const height = scrollEl.clientHeight
      if (focusedQuestionEditor() !== intent.editor
          || intent.sequence !== gestureSequenceRef.current
          || intent.authority !== authorityVersion
          || intent.width !== scrollEl.clientWidth
          || height > intent.height) {
        questionTailFocus = null
        return null
      }
      if (height === intent.height) return null
      intent.height = height
      const mode = modeRef.current
      if (mode?.kind !== 'ANCHOR_AT' || isQuestionSubmissionMode(mode)) return null
      const rect = scrollEl.getBoundingClientRect()
      return modeForInlineEditorTailResize({
        scrollEl,
        editor: intent.editor,
        mode,
        visibleTop: rect.top,
        visibleBottom: Math.min(rect.bottom, footRef.current?.getBoundingClientRect().top ?? Infinity),
      })
    }

    function applyLayoutMode(event, authorityVersion) {
      if (!writeMode(scrollEl, modeRef.current, event, authorityVersion)) {
        return false
      }
      rememberAppliedMode(scrollEl)
      return true
    }

    function maybeApplyMode(authorityVersion) {
      if (modeRef.current !== lastAppliedModeRef.current) {
        applyLayoutMode('layout:mode-transition', authorityVersion)
      }
    }

    function settlePinnedMode(authorityVersion) {
      if (!_pinReapplyNeeded(scrollEl, modeRef.current, lastPinTopRef.current)) {
        return
      }
      applyLayoutMode('layout:repair-pin', authorityVersion)
    }

    // The ANCHOR_AT twin of settlePinnedMode — the post-reveal clamp-repair.
    // Re-applies only when _anchorReapplyNeeded says the anchor shifted or was
    // clamped (never every firing), so it does not fight the reader or jitter.
    function settleAnchoredMode(authorityVersion) {
      // An entry hold whose entry was settled away holds the same place on
      // the nearest entry still shown (geometry.entryHoldAfterRemoval).
      const entryHold = entryHoldAfterRemoval(scrollEl, modeRef.current)
      if (entryHold !== modeRef.current) {
        transitionMode(entryHold, 'layout:entry-hold-moved')
        applyLayoutMode('layout:repair-anchor', authorityVersion)
        return
      }
      if (!_anchorReapplyNeeded(scrollEl, modeRef.current, lastAnchorTopRef.current)) {
        return
      }
      applyLayoutMode('layout:repair-anchor', authorityVersion)
    }

    // Full sync — size spacer and apply-if-changed. Used at mount, RO, reveal,
    // and actual scroll-viewport changes. Each call sizes the spacer (always
    // needed — the spacer math depends on changing content). Most callers only
    // touch scrollTop on a real mode transition; viewport and deferred-replay
    // branches reapply the current mode after geometry changes.
    function syncLayout({
      forceApply = false,
      viewportChange = false,
      authorityVersion = currentAuthority(),
    } = {}) {
      // Responsive geometry never releases a submitted question. The same
      // semantic anchor is resized and reapplied below; only response activity
      // or newer reader intent may replace it.
      if (!layoutOwnsScroll(authorityVersion)) {
        deferLayoutUntilReaderYields(authorityVersion)
        return false
      }
      sizeSpacer(authorityVersion)
      const focusTailMode = questionFocusTailMode(authorityVersion)
      if (focusTailMode) {
        const event = 'layout:question-focus-tail'
        transitionMode(focusTailMode, event)
        applyLayoutMode(event, authorityVersion)
      } else if (viewportChange) {
        if (!isQuestionSubmissionMode(modeRef.current)) {
          revealFocusedQuestionEditor('layout:question-edit-viewport', {
            nativePositionAlreadyApplied: true,
            authorityVersion,
          })
        }
        // A viewport resize is geometry, not reading intent. Reapply the mode
        // that already owns the chat instead of deriving a different mode from
        // the browser's intermediate clamp. The focused Q&A exception above
        // adopts a native caret reveal before this write can undo it.
        applyLayoutMode('layout:viewport-change', authorityVersion)
      } else if (forceApply) {
        writeMode(
          scrollEl,
          modeRef.current,
          'layout:forced-reapply',
          authorityVersion,
        )
      } else {
        maybeApplyMode(authorityVersion)
      }
      // A send can set PIN_USER_MSG while the dynamic spacer is still at its
      // old height. `sizeSpacer()` above makes the target reachable; this
      // immediate settle pass applies the same pin again if the browser had
      // clamped the first write, instead of waiting for a later RO event that
      // may never fire for the spacer-only height change.
      settlePinnedMode(authorityVersion)
      // A retained reading hold can outlive a hidden transcript replacement.
      // Repair its shifted or clamped target in this same pre-paint transaction,
      // not in the next ResizeObserver delivery after readiness reveals it.
      settleAnchoredMode(authorityVersion)
      return true
    }
    committedLayoutRunRef.current = syncLayout
    syncLayout({ authorityVersion: currentAuthority() })

    // Shell supplies committed pane geometry separately from viewport resize.
    // The signal distinguishes a deliberate workspace reflow from a transient
    // visual-viewport change; the committed DOM is the geometry authority.
    function runPaneResize() {
      questionTailFocus = null
      const authorityVersion = currentAuthority()
      // This committed pane change has its own explicit owner. Adopt the DOM's
      // resulting scroll-box height now so the ResizeObserver delivery that
      // follows cannot process the same resize again as a keyboard change.
      observedScrollViewportRef.current = {
        element: scrollEl,
        height: scrollEl.clientHeight,
        width: scrollEl.clientWidth,
        pinHeight: nextPinViewportHeight({
          currentHeight: scrollEl.clientHeight,
          currentWidth: scrollEl.clientWidth,
          committedResize: true,
        }),
      }
      if (!layoutOwnsScroll(authorityVersion)) {
        // Keep spacer and mode in one replayable pass.
        deferLayoutUntilReaderYields(authorityVersion)
        return
      }
      readPlaceRef.current = null
      sizeSpacer(authorityVersion)
      const k = modeRef.current.kind
      if (k === 'FOLLOW_BOTTOM') {
        writeMode(
          scrollEl,
          modeRef.current,
          'pane:resize-follow',
          authorityVersion,
        )
      } else if (k === 'PIN_USER_MSG') {
        settlePinnedMode(authorityVersion)
      } else if (k === 'ANCHOR_AT') {
        settleAnchoredMode(authorityVersion)
      }
    }
    paneResizeRunRef.current = runPaneResize

    // Reveal after authoritative history once transcript layout stays quiet
    // for 50ms. Lazy image previews
    // are not a reveal dependency: their frames already reserve space and the
    // same ResizeObserver keeps ANCHOR_AT stable if a measured ratio differs.
    // REVEAL_CAP_MS is a layout escape hatch only; data readiness remains owned
    // by the caller and cannot be bypassed by a timer.
    let revealTimer = 0
    let mountMutationObserver = null
    const entryReady = () => !readingLayoutPending(scrollEl) && phaseShows(initialEntryPhaseRef.current)
    const requestRevealOnQuiet = () => {
      clearTimeout(revealTimer)
      if (revealedRef.current && !mountStabilizingRef.current) return
      if (!entryReady()) return
      const authorityVersion = currentAuthority()
      revealTimer = setTimeout(() => {
        if (scrollRef.current !== scrollEl || !entryReady()) return
        // Authority-gate before resolving: if a reader gesture somehow owns the
        // scroll, skip both the coordinate resolve and the reveal — a live
        // gesture must never have its mode rewritten underneath it. (syncLayout
        // re-checks the same gate; this only moves the skip ahead of the mode
        // write.) The skipped reveal is still owed: a newer reader intent that
        // has already yielded re-arms it under its own authority now, and an
        // open gesture or touch resumes it when the reader yields.
        if (!layoutOwnsScroll(authorityVersion)) {
          if (layoutOwnsScroll()) requestRevealOnQuiet()
          // A cap already owed keeps precedence over the quiet edge.
          else revealAfterReaderYields ??= requestRevealOnQuiet
          return
        }
        // Rows may have finished painting only now; resolve the entry
        // coordinate from them so reveal never commits at the physical top.
        attemptEntryRestore()
        if (modeRef.current.kind === 'INITIAL') return
        if (!syncLayout({ authorityVersion })) return
        revealedRef.current = true
        mountStabilizingRef.current = initialEntryPhaseRef.current !== 'ready'
        setRevealed(true)
        if (!mountStabilizingRef.current) mountMutationObserver?.disconnect()
      }, 50)
    }
    const forceReveal = () => {
      if (revealedRef.current || scrollRef.current !== scrollEl) return
      if (!entryReady()) return
      // Even the safety-cap reveal resolves the coordinate first, so a forced
      // reveal with rows present still lands on the saved location, not the top.
      attemptEntryRestore()
      if (modeRef.current.kind === 'INITIAL') return
      if (!syncLayout({ authorityVersion: currentAuthority() })) {
        // The cap fires once per mount. A reader who owned the viewport at
        // that moment must not leave the transcript hidden for good.
        revealAfterReaderYields = forceReveal
        return
      }
      mountStabilizingRef.current = false
      revealedRef.current = true
      setRevealed(true)
    }
    forceRevealRef.current = forceReveal

    // Inline Q&A editing joins this same layout transaction only while focused.
    // The observer tells us when the field actually changed size; ordinary
    // characters read only scrollTop and therefore do not force layout.
    // The first edit since the field's last layout pass: its editor, the
    // scrollTop and the field's client bottom edge read before it, and the
    // reader-intent version they were read under. The caret check compares
    // the scrollTop; the growth hold returns the edge to where it was.
    let pendingInlineEditorInput = null
    let inlineEditorRaf = 0
    let observedQuestionEditor = null

    const questionEditorResized = entries => entries.some(
      entry => entry.target === observedQuestionEditor,
    )
    // Consumes the pending edit; an edit read under older reader intent has
    // no pre-edit edge to hold.
    const questionEditorBottomBeforeEdit = (authorityVersion) => {
      const edit = pendingInlineEditorInput
      pendingInlineEditorInput = null
      return edit?.editor === observedQuestionEditor
        && edit.authorityVersion === authorityVersion
        ? edit.editorBottom
        : null
    }

    const observeQuestionEditor = (editor) => {
      if (!isQuestionEditor(editor) || observedQuestionEditor === editor) return
      if (observedQuestionEditor) ro.unobserve?.(observedQuestionEditor)
      observedQuestionEditor = editor
      ro.observe(editor, { box: 'border-box' })
    }

    const stopObservingQuestionEditor = (editor) => {
      if (observedQuestionEditor !== editor) return
      ro.unobserve?.(editor)
      observedQuestionEditor = null
    }

    const captureInlineEditorInput = (event) => {
      if (!isQuestionEditor(event.target)) return
      questionTailFocus = null
      observeQuestionEditor(event.target)
      // Typing supersedes an unfinished gesture settlement, but is not itself
      // reader scroll intent. Several edits can land before one layout pass;
      // only the first reads the pre-edit coordinates, while layout is still
      // clean from the last frame. Newer reader intent starts afresh.
      supersedePendingReaderGesture()
      const authorityVersion = currentAuthority()
      if (pendingInlineEditorInput?.editor === event.target
          && pendingInlineEditorInput.authorityVersion === authorityVersion) return
      pendingInlineEditorInput = {
        editor: event.target,
        scrollTop: scrollEl.scrollTop,
        editorBottom: event.target.getBoundingClientRect?.().bottom,
        viewportHeight: observedScrollViewportRef.current.height,
        viewportWidth: observedScrollViewportRef.current.width,
        authorityVersion,
      }
    }

    const settleInlineEditorInput = (event) => {
      if (!isQuestionEditor(event.target)) return
      const plan = pendingInlineEditorInput
      if (!plan || plan.editor !== event.target) return
      cancelAnimationFrame(inlineEditorRaf)
      inlineEditorRaf = requestAnimationFrame(() => {
        // Let native caret reveal and any ResizeObserver transaction land. A
        // second frame is still layout-free unless scrollTop actually changed.
        inlineEditorRaf = requestAnimationFrame(() => {
          inlineEditorRaf = 0
          // Any layout pass this edit caused has run; an edit that did not
          // resize the field must not lend its position to a later resize.
          const sameEditorSize = pendingInlineEditorInput === plan
          if (sameEditorSize) pendingInlineEditorInput = null
          if (Math.abs(scrollEl.scrollTop - plan.scrollTop) <= 0.5) return
          const viewport = observedScrollViewportRef.current
          const sameViewport = viewport.height === plan.viewportHeight && viewport.width === plan.viewportWidth
          revealFocusedQuestionEditor('reader:inline-editor-caret', {
            editor: plan.editor,
            nativePositionAlreadyApplied: true,
            authorityVersion: plan.authorityVersion,
            beforeTypingScrollTop: sameEditorSize && sameViewport ? plan.scrollTop : null,
          })
        })
      })
    }
    // Working in the owner-requests block (a press or focus on one of its
    // entries) holds the reader's place on that entry, so text streamed above
    // the block and entries added, reworded or settled around it never move
    // it on screen (focusAnchorModeFromScroll). An ordinary hold is rebased in
    // place, and so is following once they work in an entry's text box (a
    // turn writing below the block would scroll it away) or open its details;
    // a press on a choice
    // keeps following, so the reply the answers start is followed. A send pin
    // and a question submission keep theirs.
    const holdWorkedEntry = (event) => {
      const following = modeRef.current?.kind === 'FOLLOW_BOTTOM'
      const hold = entryHoldOnWork(scrollEl, modeRef.current, event.target)
      if (!hold) return
      transitionMode(hold, 'reader:hold-worked-entry')
      rememberAppliedMode(scrollEl)
      // The hold replaced following: an answer sent from here follows again.
      if (following) entryFollowedAtRef.current = readerIntentVersionRef.current
    }
    const onInlineEditorFocus = (event) => {
      const editor = event.target
      observeQuestionEditor(editor)
      holdWorkedEntry(event)
      const intent = questionTailFocus?.editor === editor
        && questionTailFocus.sequence === gestureSequenceRef.current
        && questionTailFocus.authority === currentAuthority()
        ? questionTailFocus : captureQuestionTailFocus(editor)
      if (intent) {
        // Native caret reveal is part of this focus, not a reader scroll.
        // Physical contact still owns the glass until the finger lifts.
        supersedePendingReaderGesture()
        intent.sequence = gestureSequenceRef.current
      }
      questionTailFocus = intent
    }
    const onInlineEditorBlur = (event) => {
      questionTailFocus = null
      stopObservingQuestionEditor(event.target)
    }

    // ResizeObserver — re-runs spacer sizing on content size changes.
    // Re-applies content-tracking modes:
    //   FOLLOW_BOTTOM — every firing, so streaming keeps the user
    //                   glued to the tail; the reader's own answer typing
    //                   therefore grows upward, like the composer.
    //   ANCHOR_AT     — during the reveal window, re-applied every firing
    //                   (lazy renderers — KaTeX, highlight.js, markdown
    //                   re-wrap — settle in the first ~1s and shift the
    //                   anchor's offsetTop; re-anchoring keeps the saved
    //                   position accurate on restore). AFTER reveal it gets the
    //                   same conditional two-case clamp-repair PIN has
    //                   (settleAnchoredMode) — a divider/projection resize can
    //                   clamp a background pane's anchor, so it must be repaired
    //                   — but only on a real shift/clamp, never every firing.
    //   PIN_USER_MSG  — conditional two-case repair only (settlePinnedMode);
    //                   never re-applied unconditionally (jitter risk).
    //
    const ro = new ResizeObserver((entries = []) => {
      const editorResized = questionEditorResized(entries)
      const authorityVersion = currentAuthority()
      // Streaming content can resize on every reveal frame while the reader is
      // actively scrolling. Defer the whole geometry transaction here: even a
      // read of scrollHeight/offsetHeight can synchronously lay out the full
      // transcript and steal a frame from native momentum. The trailing replay
      // performs one authoritative spacer + mode pass after reader ownership
      // ends.
      if (!layoutOwnsScroll(authorityVersion)) {
        // Growth painted under the reader's gesture is not held later.
        if (editorResized) pendingInlineEditorInput = null
        deferLayoutUntilReaderYields(authorityVersion)
        requestRevealOnQuiet()
        return
      }
      const editorBottomBefore = editorResized
        ? questionEditorBottomBeforeEdit(authorityVersion)
        : null
      const previousViewportH = observedScrollViewportRef.current.height
      const previousViewportW = observedScrollViewportRef.current.width
      const currentViewportH = scrollEl.clientHeight
      const currentViewportW = scrollEl.clientWidth
      const viewportChanged = previousViewportH > 0
        && (Math.abs(currentViewportH - previousViewportH) >= 1
          || Math.abs(currentViewportW - previousViewportW) >= 1)
      observedScrollViewportRef.current = {
        element: scrollEl,
        height: currentViewportH,
        width: currentViewportW,
        pinHeight: nextPinViewportHeight({
          previousHeight: observedScrollViewportRef.current.pinHeight,
          previousWidth: previousViewportW,
          currentHeight: currentViewportH,
          currentWidth: currentViewportW,
        }),
      }
      if (viewportChanged) {
        // The tail moves with a view that grows (a keyboard closing) or reflows.
        // One that gets shorter first loses the room left below the text (R1).
        if (currentViewportH > previousViewportH || Math.abs(currentViewportW - previousViewportW) >= 1) {
          readPlaceRef.current = null
        }
        syncLayout({
          viewportChange: true,
          authorityVersion,
        })
        // The viewport itself moved, so pre-edit screen positions no longer
        // compare; the ordinary reveal keeps the field visible instead.
        if (editorResized) revealFocusedQuestionEditor(
          'layout:question-edit-resize',
          { nativePositionAlreadyApplied: true, authorityVersion },
        )
        requestRevealOnQuiet()
        return
      }
      sizeSpacer(authorityVersion)
      // A still-neutral entry coordinate means rows painted after the initial
      // restore pass (progressive hidden slices leave `messageCount` unchanged,
      // so this effect never re-ran). Resolve it now that content exists, then
      // let the branches below apply the resulting anchor while still hidden.
      if (modeRef.current.kind === 'INITIAL') attemptEntryRestore()
      const k = modeRef.current.kind
      if (
        k === 'FOLLOW_BOTTOM'
        // Hidden transcripts may re-anchor freely. Once revealed, only the
        // conditional shift/clamp repair below may move an anchor; otherwise
        // every late renderer or font swap becomes a visible jump.
        || (k === 'ANCHOR_AT' && !revealedRef.current)
      ) {
        // Answer typing is followed too: at the tail the field grows upward
        // like the composer instead of sliding the card under it.
        writeMode(
          scrollEl,
          modeRef.current,
          k === 'FOLLOW_BOTTOM'
            ? 'layout:follow-live-tail'
            : 'layout:restore-anchor',
          authorityVersion,
        )
      } else if (k === 'PIN_USER_MSG') {
        // Repair only a shifted row or a previously clamped target that has
        // become reachable. The predicate deliberately gates on the target,
        // preventing stepwise re-pins while output grows below the message.
        settlePinnedMode(authorityVersion)
      } else if (k === 'ANCHOR_AT') {
        // Post-reveal anchors use the same shift-or-clamp repair as pins;
        // steady output below an unchanged anchor remains a no-op.
        settleAnchoredMode(authorityVersion)
      }
      if (editorResized) revealFocusedQuestionEditor(
        'layout:question-edit-resize',
        { nativePositionAlreadyApplied: true, authorityVersion, editorBottomBefore },
      )
      requestRevealOnQuiet()  // each RO firing pushes the reveal back
    })
    ro.observe(listEl)
    ro.observe(scrollEl)  // catches real scroll-viewport size changes
    // Composer height is list clearance, so it belongs to this same observer
    // transaction. Queue rows, file chips, and other footer content are all
    // descendants, so observing them separately would duplicate this signal.
    if (footRef.current) ro.observe(footRef.current)
    // ResizeObserver alone is not a sufficient reveal gate. It reports that a
    // box ALREADY changed size, so it cannot hold the reveal for asynchronous
    // renderers that have not started yet: KaTeX is loaded on demand and then
    // REPLACES raw TeX, the first syntax-highlight pass replaces code markup,
    // and webfonts swap in and rewrap. Each lands after the 50ms size-quiet
    // window has elapsed, so the chat is revealed and the reader then watches
    // the position being corrected under them — the reported "we land
    // somewhere and then it moves while the chat is open".
    //
    // Mount stabilization therefore also waits for DOM activity to stop, and
    // for in-flight media to settle (a reserved frame gains its image without
    // its own box changing). Both were present before the tech-debt refactor
    // and removing them is what made entry visibly unstable.
    if (mountStabilizingRef.current && typeof MutationObserver !== 'undefined') {
      mountMutationObserver = new MutationObserver(requestRevealOnQuiet)
      mountMutationObserver.observe(listEl, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ['data-reading-layout-pending'],
      })
    }
    scrollEl.addEventListener('load', requestRevealOnQuiet, true)
    scrollEl.addEventListener('error', requestRevealOnQuiet, true)

    // User-gesture detection. The scroll event itself stays intentionally
    // cheap: it records ownership/intent, then one shared settlement pass runs
    // at native scrollend or the guaranteed quiet edge, whichever comes first —
    // and never while a finger is still on the glass (contract v1.23): the
    // touch-lift handler restarts the quiet edge, so one contact episode
    // (drag, pause, drag, lift, momentum) settles exactly once. Anchor
    // discovery, spacer measurement, mode transition, and persistence run
    // once at the trailing edge instead of on every compositor frame. The
    // gesture-intent record lives in readerGestureRef so a mid-stream effect
    // re-run (a transcript row committing) preserves the live gesture instead
    // of resetting its escape/tail latches.
    const gesture = readerGestureRef.current
    const scheduleReaderSettle = () => {
      clearTimeout(readerSettleTimerRef.current)
      readerSettleTimerRef.current = setTimeout(() => {
        settlePendingReaderGestureRef.current?.()
      }, GESTURE_SETTLE_MS)
    }

    const discardPendingReaderSettle = () => {
      clearTimeout(readerSettleTimerRef.current)
      readerSettleTimerRef.current = 0
      gesture.dirty = false
      gesture.reachedBottom = false
      gesture.escaped = false
      gesture.lastScrollTop = null
      gesture.disclosureOwns = false
    }
    discardPendingReaderSettleRef.current = discardPendingReaderSettle
    const settleReaderScroll = ({ exiting = false } = {}) => {
      if (scrollRef.current !== scrollEl) {
        retireDetachedReaderGesture()
        return
      }
      clearTimeout(readerSettleTimerRef.current)
      readerSettleTimerRef.current = 0
      // A finger on the glass holds the gesture open (contract v1.23).
      // Settling here would immediately hand layout the viewport under live
      // touch; the lift handler restarts this quiet edge instead.
      if (touchContactActive()) return
      // Real exit ends even input that never moved. Without this release a
      // missing touchend leaves the infinite gate alive through re-entry.
      if (exiting || gesture.dirty) {
        gestureWindowUntilRef.current = 0
        clearTimeout(pendingGestureTimerRef.current)
        pendingGestureTimerRef.current = 0
        cancelAnimationFrame(pendingGestureReleaseRafRef.current)
        pendingGestureReleaseRafRef.current = 0
      }
      if (!gesture.dirty) {
        if (exiting) _resetReaderGesture(gesture)
        return
      }
      gesture.dirty = false
      const settledReachedNearBottom = gesture.reachedBottom
      const settledEscaped = gesture.escaped
      gesture.reachedBottom = false
      gesture.escaped = false
      gesture.lastScrollTop = null

      // The quiet edge is the gesture/layout ownership handoff. Compute the
      // final semantic location before replaying any deferred layout observer;
      // otherwise a stale FOLLOW_BOTTOM could write once just before the
      // reader's settled ANCHOR_AT lands.
      // Snapshot the exact physical position for an ordinary hold. Reaching
      // the physical tail instead enters FOLLOW_BOTTOM, including while
      // latest-turn reservation remains. A history request does not suppress
      // this handoff: touch and momentum remain reader-owned while it is in
      // flight.
      const holdMode = anchorModeFromScroll(scrollEl)
      const settledMode = modeAfterReaderGesture({
        escaped: settledEscaped,
        reachedNearBottom: settledReachedNearBottom,
        holdMode,
      })
      transitionMode(
        settledMode,
        settledMode.kind === 'FOLLOW_BOTTOM'
          ? 'reader:scroll-bottom'
          : 'reader:hold-exact',
      )
      keepReadPlace(scrollEl)
      persistMode()
      if (exiting) {
        // The outgoing surface has no layout or reveal authority. A reveal
        // queued here would outlive the controller cleanup on retained DOM.
        _resetReaderGesture(gesture)
        recordTrace('events', 'reader:scroll-settled', { scrollEl })
        return
      }
      // Tail geometry, not mode or viewport visibility, owns reservation.
      // Recompute once after momentum, never underneath the gesture itself.
      // When a footer resize was deferred, replay geometry + the newly
      // settled semantic mode atomically; a bare sizeSpacer here would let
      // native scroll anchoring paint an intermediate displaced frame.
      if (!replayDeferredLayoutNow()) {
        sizeSpacer(currentAuthority())
      }

      recordTrace('events', 'reader:scroll-settled', { scrollEl })
      resumeLayoutAfterGestureRef.current?.()
      requestRevealOnQuiet()
    }
    settlePendingReaderGestureRef.current = settleReaderScroll

    const releasePendingGesture = (sequence) => {
      if (gestureSequenceRef.current !== sequence
          || gestureWindowUntilRef.current !== Number.POSITIVE_INFINITY) return
      if (touchContactActive()) {
        // A resting finger is not an interrupted gesture (contract v1.23):
        // the dead-man may not fire through live contact. Re-arm the bounded
        // cap; lift/cancel evidence releases through the ordinary paths, and
        // the contact gate keeps layout blocked regardless.
        clearTimeout(pendingGestureTimerRef.current)
        pendingGestureTimerRef.current = setTimeout(() => {
          releasePendingGesture(sequence)
        }, PENDING_GESTURE_CAP_MS)
        return
      }
      gesture.disclosureOwns = false
      gesture.lastScrollTop = null
      gestureWindowUntilRef.current = 0
      clearTimeout(pendingGestureTimerRef.current)
      pendingGestureTimerRef.current = 0
      recordTrace('events', 'reader:no-scroll-release', { scrollEl })
      resumeLayoutAfterGestureRef.current?.()
    }
    const scheduleNoScrollRelease = () => {
      if (gestureWindowUntilRef.current !== Number.POSITIVE_INFINITY) return
      // Once a real scroll has landed, quiet-settlement (not pointer/touch end)
      // owns the handoff so inertial momentum remains protected.
      if (gesture.dirty) return
      // Geometry has already proved this input is clamped at its matching edge
      // (or it is an unknown focus-navigation key). Yield one frame so any
      // synchronous scroll can still claim the viewport before release.
      const sequence = gestureSequenceRef.current
      cancelAnimationFrame(pendingGestureReleaseRafRef.current)
      pendingGestureReleaseRafRef.current = requestAnimationFrame(() => {
        pendingGestureReleaseRafRef.current = 0
        releasePendingGesture(sequence)
      })
    }
    const claimPhysicalTailFollow = () => {
      if (modeRef.current?.kind === 'FOLLOW_BOTTOM') return
      // This gesture expressed tail intent but produced no scroll. Keep the
      // generation captured by a queued send: only an actual reader scroll may
      // supersede that send-time decision.
      readerLocationExplicitRef.current = true
      transitionMode({ kind: 'FOLLOW_BOTTOM' }, 'reader:scroll-bottom')
      persistMode()
    }
    const onUserInput = (event) => {
      if (readerInputIsLayoutPress(event?.type, event?.target, event)) {
        releaseForLayoutPress()
        return
      }
      const disclosureTarget = readerInputDisclosureTarget(
        event?.type,
        event?.key,
        event?.target,
        event?.button,
      )
      const activatesDisclosure = !!disclosureTarget
      if (!activatesDisclosure
          && !readerInputMayScroll(event?.type, event?.key, event?.ctrlKey)) return
      const inputDirection = readerInputEscapeDirection(event?.type, {
        deltaY: event?.deltaY,
        key: event?.key,
        shiftKey: event?.shiftKey,
      })
      if (!activatesDisclosure && nestedReaderTargetOwnsInput({
        type: event?.type,
        key: event?.key,
        target: event?.target,
        scrollEl,
        direction: inputDirection,
      })) return
      if (activatesDisclosure && gesture.dirty) {
        // A disclosure is a newer semantic reading action. First commit the
        // preceding gesture's actual location; otherwise a stale FOLLOW_BOTTOM
        // can be latched before the disclosure changes layout.
        settleReaderScroll()
      }
      // Wheel and scroll-key paths need the same geometry again for their
      // no-scroll release decision. Memoize it inside this one input so the
      // clamped-tail follow check does not force a second transcript layout.
      let inputGeometry = null
      const readInputGeometry = () => {
        if (inputGeometry) return inputGeometry
        const scrollTop = scrollEl.scrollTop
        const scrollHeight = scrollEl.scrollHeight
        const clientHeight = scrollEl.clientHeight
        inputGeometry = {
          deltaY: event?.deltaY,
          scrollTop,
          scrollHeight,
          clientHeight,
          distanceToBottom: scrollHeight - scrollTop - clientHeight,
        }
        return inputGeometry
      }
      const readerAlreadyOwns = !layoutMayOwnScroll(
        gestureWindowUntilRef.current,
        performance.now(),
        touchContactActive(),
      )
      // A fresh gesture starts un-escaped, then this input's own vertical
      // direction sets it (scroll up) or clears the directional marker (scroll
      // down). Clearing that marker does NOT re-enter follow: the scroll event's
      // physical-tail geometry is the sole follow authority. Disclosure taps
      // carry no scroll direction and must not disturb the marker.
      if (!activatesDisclosure) {
        if (!readerAlreadyOwns) gesture.escaped = false
        // Every input is a fresh pre-scroll sample. This is redundant for
        // wheel/keys (their event carries direction) but load-bearing for a
        // scrollbar pointerdown, whose later scroll event is the first place
        // the browser reveals which way the reader moved.
        gesture.lastScrollTop = scrollEl.scrollTop
        if (inputDirection === 'up') gesture.escaped = true
        else if (inputDirection === 'down') gesture.escaped = false
        // A downward wheel/key press at the physical clamp cannot produce the
        // scroll event that normally commits FOLLOW_BOTTOM. Claim the same
        // semantic tail intent here instead of silently releasing it next frame.
        if (inputDirection === 'down' && readerInputClaimsPhysicalTail(
          inputDirection,
          readInputGeometry().distanceToBottom,
        )) {
          claimPhysicalTailFollow()
        }
      }
      if (!readerAlreadyOwns || activatesDisclosure) {
        recordTrace('events', `reader:input-${event?.type || 'unknown'}`, {
          captureGeometry: false,
        })
      }
      if (activatesDisclosure) {
        // Historical expansion latches the chosen header before React changes
        // its height. Current-response detail at the physical tail retains
        // FOLLOW_BOTTOM. The gesture gate below defers either layout policy
        // until pointerup.
        const nextMode = modeForDisclosureToggle(scrollEl, modeRef.current, {
          target: disclosureTarget,
          nextOpen: !!disclosureTarget
            && disclosureTarget.getAttribute('aria-expanded') !== 'true',
        })
        if (nextMode && nextMode !== modeRef.current) {
          readerLocationExplicitRef.current = true
          transitionMode(nextMode, 'reader:disclosure-toggle')
          persistMode()
        }
      }
      // Input and its first scroll event are ordered, but not guaranteed to be
      // close under a busy renderer. Keep layout ownership suspended until that
      // first event actually lands; real scrolling then owns the viewport until
      // its quiet-settle edge. A bounded fallback releases taps/keys that never
      // produce any scroll at all.
      const sequence = gestureSequenceRef.current + 1
      gestureSequenceRef.current = sequence
      gesture.disclosureOwns = activatesDisclosure
      gestureWindowUntilRef.current = Number.POSITIVE_INFINITY
      clearTimeout(pendingGestureTimerRef.current)
      cancelAnimationFrame(pendingGestureReleaseRafRef.current)
      pendingGestureReleaseRafRef.current = 0
      pendingGestureTimerRef.current = setTimeout(() => {
        releasePendingGesture(sequence)
      }, PENDING_GESTURE_CAP_MS)
      // Thunk, not an object literal: these property reads force a synchronous
      // layout, and only wheel/scroll-key branches consume them. See
      // readerInputNeedsFrameRelease.
      // A disclosure's Space/Enter and any zero-detail assistive click cannot
      // natively scroll; release them next frame rather than waiting for the
      // safety cap.
      const cannotScroll = event?.type === 'click'
        || (activatesDisclosure && event?.type === 'keydown')
      if (cannotScroll || readerInputNeedsFrameRelease(
          event?.type,
          readInputGeometry,
          event?.key,
          event?.shiftKey,
        )) {
        scheduleNoScrollRelease()
      }
    }
    // Browser accessibility activation can dispatch `click` without the
    // pointer/key event that normally reaches onUserInput first. Handle only
    // that zero-detail path here; physical clicks already own the gesture from
    // pointerdown, and keyboard clicks normally own it from keydown.
    // The block's Submit opens no gesture (readerInputIsLayoutPress), and a
    // press still waiting for a first scroll (its own touch, or an earlier
    // tap) is over: it made none.
    const releaseForLayoutPress = () => {
      if (!gesture.dirty) releasePendingGesture(gestureSequenceRef.current)
    }
    const onSyntheticDisclosureClick = (event) => {
      if (readerInputIsLayoutPress(event.type, event.target)) {
        releaseForLayoutPress()
        return
      }
      if (event.detail !== 0 || gesture.disclosureOwns) return
      onUserInput(event)
    }

    const onPointerDownInput = (event) => {
      if (event.pointerType === 'touch') {
        gesture.touchStartY = Number.isFinite(event.clientY) ? event.clientY : null
        gesture.touchStartTarget = event.target
        gesture.touchEndChecked = false
      }
      onUserInput(event)
      questionTailFocus = event.button === 0 ? captureQuestionTailFocus(event.target) : null
      // A press inside the owner-requests block then holds its entry; its
      // Submit ends that hold instead (endEntryHoldForSubmit).
      if (!readerInputIsLayoutPress(event.type, event.target, event)) holdWorkedEntry(event)
    }
    // Pointerdown already owns an ordinary gesture. Client-coordinate math is
    // the only per-move work. Once per touch, a meaningful swipe toward the end
    // may claim FOLLOW_BOTTOM even when the browser is already clamped and can
    // emit no scroll event; this is how a pinned reader explicitly asks to
    // follow before the reserved reply room has been consumed.
    const onPointerMoveInput = (event) => {
      if (event.pointerType !== 'touch') return
      const fingerDelta = gesture.touchStartY == null
        ? 0
        : gesture.touchStartY - event.clientY
      const touchDirection = fingerDelta >= 12
        ? 'down'
        : fingerDelta <= -12 ? 'up' : null
      if (touchDirection && nestedReaderTargetOwnsInput({
        type: 'pointermove',
        target: gesture.touchStartTarget || event.target,
        scrollEl,
        direction: touchDirection,
      })) return
      if (touchDirection) questionTailFocus = null
      if (!gesture.touchEndChecked
          && !gesture.dirty
          && gesture.touchStartY != null
          && touchDirection === 'down') {
        gesture.touchEndChecked = true
        const distanceToBottom = scrollEl.scrollHeight
          - scrollEl.scrollTop
          - scrollEl.clientHeight
        if (readerInputClaimsPhysicalTail('down', distanceToBottom)) {
          claimPhysicalTailFollow()
        }
      }
      // Re-arm the safety gate if the gesture window was superseded by a newer
      // semantic action (send, nudge) while this finger stayed on the glass.
      if (gestureWindowUntilRef.current !== Number.POSITIVE_INFINITY
          && !gesture.dirty) onUserInput(event)
      // A finger moving UP drags content toward the tail; a finger moving down
      // scrolls toward older content and escapes. Direction alone never enters
      // follow — the owned scroll event must still prove physical-tail arrival.
      // Applied last so the stationary-touch re-arm above cannot clobber it.
      if (touchDirection === 'down') gesture.escaped = false
      else if (touchDirection === 'up') gesture.escaped = true
    }
    const onPointerUpInput = () => {
      gesture.touchStartY = null
      gesture.touchStartTarget = null
      gesture.touchEndChecked = false
      scheduleNoScrollRelease()
    }
    const onPointerCancelInput = () => {
      // Native panning cancels a disclosure press before its first scroll.
      // Keep the gesture gate, but let that scroll become reader-owned.
      gesture.disclosureOwns = false
    }
    // Physical-contact ownership (contract v1.23). Touch events — not pointer
    // events — are the contact authority: the browser fires `pointercancel`
    // and stops pointer delivery once native scrolling claims a drag, while
    // touch events keep firing through the pan and `touchend`/`touchcancel`
    // reliably mark the lift. `touches.length` is the browser's own count of
    // fingers still on the surface, so a multi-touch episode ends exactly when
    // the last finger lifts.
    const onTouchContactChange = (event) => {
      const count = event.touches ? event.touches.length : 0
      const wasActive = touchContactCountRef.current > 0
      touchContactCountRef.current = count
      if (count > 0 || !wasActive) return
      // Last finger lifted: the trailing quiet edge begins NOW. A dirty
      // gesture settles GESTURE_SETTLE_MS after this lift; inertial momentum
      // keeps pushing that timer back through its ordinary scroll events.
      if (gesture.dirty) {
        scheduleReaderSettle()
        return
      }
      if (gestureWindowUntilRef.current === Number.POSITIVE_INFINITY) {
        // A no-scroll touch (tap or held finger) releases through the
        // ordinary frame-yield path now that contact has ended.
        scheduleNoScrollRelease()
        return
      }
      // Contact alone was blocking (the window was already superseded by a
      // newer semantic action): replay any layout work deferred under the
      // finger.
      resumeLayoutAfterGestureRef.current?.()
    }
    // Window-level lift/cancel delivery is the wedge guard: if the transcript
    // element is replaced mid-gesture, its own listeners never see the lift.
    const onWindowTouchContactEnd = (event) => {
      if (touchContactCountRef.current === 0) return
      onTouchContactChange(event)
    }
    // Backgrounding mid-touch loses the lift entirely; finger state is
    // unknowable on return. Clear contact and settle so the transcript cannot
    // stay frozen. There is deliberately NO timer-based contact escape: an
    // indefinitely resting finger is a legitimate reading hold, and the
    // browser's own scrollend honors it the same way.
    const onVisibilityHiddenClearContact = () => {
      if (typeof document === 'undefined'
          || document.visibilityState !== 'hidden') return
      if (touchContactCountRef.current === 0) return
      touchContactCountRef.current = 0
      settleReaderScroll()
    }
    // The browser gives a frame in a reply the wheel, keys and touches over it,
    // then scrolls the transcript with them. The frame says so, and they own the
    // scroll like any other input: unheard, a layout pass would put the reader
    // back where the scroll began.
    const onFrameInput = ({ type, touches, ...input }) => {
      if (type !== 'touch') { onUserInput({ ...input, type, target: scrollEl }); return }
      if (touches > touchContactCountRef.current) onUserInput({ type: 'pointerdown', pointerType: 'touch', target: scrollEl })
      onTouchContactChange({ touches: { length: touches } })
    }
    frameInputRef.current = onFrameInput
    const runComposerTailIntent = (event) => {
      if (!composerTailIntentRequestsFollow(event, scrollEl)) return
      // A pinned prompt can be at the physical tail solely because its
      // reply room fills the screen. Typing isn't a request to release it.
      // Keep the pin's full-height reservation across keyboard motion.
      if (modeRef.current?.kind === 'PIN_USER_MSG' && spacerEl.offsetHeight > 1) return
      // Once FOLLOW already owns layout, later characters carry no new scroll
      // intent. Keep this a one-time handoff instead of persisting and tracing
      // the same state on every input event. An unfinished older gesture still
      // comes through so writing can supersede it below.
      if (modeRef.current?.kind === 'FOLLOW_BOTTOM'
          && layoutMayOwnScroll(
            gestureWindowUntilRef.current,
            performance.now(),
          )) return
      // Composer focus is a newer semantic action than any scroll still
      // waiting on momentum/quiet settlement. A direct edit is the same intent
      // when the field was already focused and no new press occurred. Retire
      // that gesture before the keyboard/composer resize arrives so the
      // viewport observer can apply FOLLOW in its first committed layout pass
      // instead of waiting behind the old gate.
      supersedePendingReaderGesture()
      readerLocationExplicitRef.current = true
      transitionMode({ kind: 'FOLLOW_BOTTOM' }, 'reader:composer-bottom')
      persistMode()
      recordTrace('events', 'reader:composer-bottom', { scrollEl })
    }
    const onComposerPointerDown = (event) => runComposerTailIntent(event)
    composerEditRunRef.current = runComposerTailIntent

    scrollEl.addEventListener('pointerdown', onPointerDownInput, { passive: true })
    scrollEl.addEventListener('pointermove', onPointerMoveInput, { passive: true })
    // Observe intent without cancelling or moving either scroll surface.
    // The browser owns nested edge handoff and wheel/touch momentum.
    scrollEl.addEventListener('wheel', onUserInput, { passive: true })
    scrollEl.addEventListener('keydown', onUserInput, { passive: true })
    scrollEl.addEventListener(
      'click', onSyntheticDisclosureClick, { passive: true },
    )
    scrollEl.addEventListener('focusin', onInlineEditorFocus, { passive: true })
    scrollEl.addEventListener('focusout', onInlineEditorBlur, { passive: true })
    scrollEl.addEventListener('beforeinput', captureInlineEditorInput, { passive: true })
    scrollEl.addEventListener('input', settleInlineEditorInput, { passive: true })
    scrollEl.addEventListener('pointerup', onPointerUpInput, { passive: true })
    scrollEl.addEventListener('pointercancel', onPointerCancelInput, { passive: true })
    scrollEl.addEventListener('touchstart', onTouchContactChange, { passive: true })
    scrollEl.addEventListener('touchend', onTouchContactChange, { passive: true })
    scrollEl.addEventListener('touchcancel', onTouchContactChange, { passive: true })
    window.addEventListener('touchend', onWindowTouchContactEnd, { passive: true })
    window.addEventListener('touchcancel', onWindowTouchContactEnd, { passive: true })
    document.addEventListener('visibilitychange', onVisibilityHiddenClearContact)
    chatEl?.addEventListener('pointerdown', onComposerPointerDown, { passive: true })

    // Scroll handler — user-driven scrolls only mark intent here. The expensive
    // semantic location/mode work runs once in settleReaderScroll.
    const onScroll = () => {
      let paginationScroll = paginationPrependRef.current
      if (paginationScroll && paginationScroll.scrollEl !== scrollEl) {
        if (paginationScroll.clearRaf) {
          cancelAnimationFrame(paginationScroll.clearRaf)
        }
        paginationPrependRef.current = null
        paginationScroll = null
      }
      if (paginationScroll?.targetScrollTop != null) {
        const preservesPaginationTarget = Math.abs(
          scrollEl.scrollTop - paginationScroll.targetScrollTop,
        ) <= 0.5
        if (preservesPaginationTarget) return
        if (paginationScroll.clearRaf) {
          cancelAnimationFrame(paginationScroll.clearRaf)
        }
        paginationPrependRef.current = null
      }
      const userDriven = performance.now() < gestureWindowUntilRef.current
      if (!userDriven) {
        return
      }
      transientSearchRevealRef.current = false
      const distanceToBottom = scrollEl.scrollHeight
        - scrollEl.scrollTop
        - scrollEl.clientHeight
      // Disclosure expansion/collapse can produce a browser scroll while its
      // DOM changes. Its pre-toggle mode snapshot owns that movement; it is not
      // a fresh reader gesture and must not start a 250ms settlement that later
      // overrides FOLLOW_BOTTOM or the latched reading anchor.
      if (gesture.disclosureOwns) return
      const firstOwnedScroll = !gesture.dirty
      if (firstOwnedScroll) {
        recordTrace('events', 'reader:scroll-start', { captureGeometry: false })
        clearTimeout(pendingGestureTimerRef.current)
        pendingGestureTimerRef.current = 0
        cancelAnimationFrame(pendingGestureReleaseRafRef.current)
        pendingGestureReleaseRafRef.current = 0
      }
      gesture.dirty = true
      const scrollEscapeDir = readerScrollEscapeDirection(
        gesture.lastScrollTop,
        scrollEl.scrollTop,
      )
      gesture.lastScrollTop = scrollEl.scrollTop
      if (scrollEscapeDir === 'up') gesture.escaped = true
      else if (scrollEscapeDir === 'down') gesture.escaped = false
      const intent = readerIntentAfterScroll({
        gestureSequence: gestureSequenceRef.current,
        claimedSequence: gesture.claimedSequence,
        version: readerIntentVersionRef.current,
        reachedBottom: gesture.reachedBottom,
        movementDirection: scrollEscapeDir,
        // Follow-stick band, not the pixel-exact clamp: reaching within 70px of
        // the tail during the gesture counts as "reached the bottom" so a fast
        // stream can't shake the reader out of engaging follow.
        atBottom: distanceToBottom <= followStickBand(),
      })
      gesture.claimedSequence = intent.claimedSequence
      gesture.reachedBottom = intent.reachedBottom
      readerIntentVersionRef.current = intent.version
      readerLocationExplicitRef.current = true
      // Exposing `onscrollend` does not guarantee a terminal event for every
      // interrupted or disclosure-adjacent scroll. Keep one idempotent owner
      // and let the quiet edge guarantee its call; a native event merely
      // completes the same path sooner.
      scheduleReaderSettle()
    }
    scrollEl.addEventListener('scroll', onScroll, { passive: true })
    scrollEl.addEventListener('scrollend', settleReaderScroll, { passive: true })

    // A reinstall inherits the previous instance's live gesture record. When
    // its quiet edge was pending without touch contact, keep the same timer.
    // Only the first installation after a touch hold needs to arm one here.
    if (gesture.dirty && !touchContactActive() && !readerSettleTimerRef.current) {
      scheduleReaderSettle()
    }

    // Hide-then-reveal: kick off the quiet-debounce path immediately
    // (reveals ~50ms after the last RO firing, smoothing out
    // late-settling renderers like markdown/KaTeX/question cards).
    // The absolute reveal deadline is owned by the chatId-only effect above,
    // so message and tool churn cannot reset it.
    if (!revealedRef.current || mountStabilizingRef.current) {
      // A surface that waited hidden has its rows laid out already, so its
      // first showing owes no quiet wait: that would paint one blank first.
      if (returnedRef.current && entryReady() && !revealedRef.current) {
        forceReveal()
        if (revealedRef.current) mountStabilizingRef.current = initialEntryPhaseRef.current !== 'ready'
      }
      requestRevealOnQuiet()
    }
    if (entryReady()) returnedRef.current = false

    return () => {
      // A transcript/phase dependency change is not the end of a reader
      // gesture. Preserve its ref-owned intent across this controller reinstall;
      // the next instance keeps the quiet edge. Settling here while wheel
      // momentum is still in flight lets the new layout pass restore an older
      // anchor and visibly send the reader upward. Actual chat/surface exit
      // settles through the lifecycle owners above.
      if (discardPendingReaderSettleRef.current === discardPendingReaderSettle) {
        discardPendingReaderSettleRef.current = null
      }
      // Do not clear the settle bridge here. React runs every changed layout
      // effect's cleanup before any new setup, so the position-owner handoff
      // must still be able to settle the outgoing gesture before it freezes
      // the coordinate. The next controller setup replaces this bridge.
      if (scrollRef.current !== scrollEl) retireDetachedReaderGesture()
      clearTimeout(revealTimer)
      clearTimeout(deferredGestureLayoutTimer)
      if (resumeLayoutAfterGestureRef.current === resumeLayoutAfterGesture) {
        resumeLayoutAfterGestureRef.current = null
      }
      mountMutationObserver?.disconnect()
      scrollEl.removeEventListener('load', requestRevealOnQuiet, true)
      scrollEl.removeEventListener('error', requestRevealOnQuiet, true)
      ro.disconnect()
      if (paneResizeRunRef.current === runPaneResize) paneResizeRunRef.current = null
      if (committedLayoutRunRef.current === syncLayout) committedLayoutRunRef.current = null
      scrollEl.removeEventListener('scroll', onScroll)
      scrollEl.removeEventListener('scrollend', settleReaderScroll)
      scrollEl.removeEventListener('pointerdown', onPointerDownInput)
      scrollEl.removeEventListener('pointermove', onPointerMoveInput)
      scrollEl.removeEventListener('wheel', onUserInput)
      scrollEl.removeEventListener('keydown', onUserInput)
      scrollEl.removeEventListener('click', onSyntheticDisclosureClick)
      scrollEl.removeEventListener('focusin', onInlineEditorFocus)
      scrollEl.removeEventListener('focusout', onInlineEditorBlur)
      scrollEl.removeEventListener('beforeinput', captureInlineEditorInput)
      scrollEl.removeEventListener('input', settleInlineEditorInput)
      scrollEl.removeEventListener('pointerup', onPointerUpInput)
      scrollEl.removeEventListener('pointercancel', onPointerCancelInput)
      scrollEl.removeEventListener('touchstart', onTouchContactChange)
      scrollEl.removeEventListener('touchend', onTouchContactChange)
      scrollEl.removeEventListener('touchcancel', onTouchContactChange)
      window.removeEventListener('touchend', onWindowTouchContactEnd)
      window.removeEventListener('touchcancel', onWindowTouchContactEnd)
      document.removeEventListener('visibilitychange', onVisibilityHiddenClearContact)
      chatEl?.removeEventListener('pointerdown', onComposerPointerDown)
      if (frameInputRef.current === onFrameInput) frameInputRef.current = null
      if (composerEditRunRef.current === runComposerTailIntent) {
        composerEditRunRef.current = null
      }
      if (questionSubmissionRunRef.current === commitQuestionSubmission) {
        questionSubmissionRunRef.current = null
      }
      cancelAnimationFrame(inlineEditorRaf)
      if (forceRevealRef.current === forceReveal) forceRevealRef.current = null
    }
  }, [
    messageCount,
    chatId,
    initialEntryPhase,
    savedLocationRetry,
    onCachedCoordinateReady,
    rememberAppliedMode,
    ownsReadingPosition,
    onReadingHandoffDone,
    pinModeActive,
    chatRef,
    footRef,
  ])

  // After the layout above has placed the commit that shows the transcript.
  useLayoutEffect(() => {
    shownRef.current = shown
    if (shown && scrollRef.current) keepReadPlace(scrollRef.current)
  }, [shown, keepReadPlace, scrollRef])

  // Terminal stream promotion and final buffered text can land in separate
  // React/browser phases. Observe committed geometry until two consecutive
  // animation frames agree; then either honor a filled reservation or disarm
  // a genuinely short reply. This is a layout-stability handshake, not a
  // guessed timeout. It replaces the one-rAF check that could retire
  // `followWhenFilled` just before the final text commit shrank the spacer to
  // zero, leaving a long completed reply stranded below a still-pinned prompt.
  const settleStreamingPin = useCallback(() => {
    const scrollEl = scrollRef.current
    const terminalMode = modeRef.current
    if (!scrollEl
        || terminalMode?.kind !== 'PIN_USER_MSG'
        || !terminalMode.followWhenFilled) {
      return
    }
    const terminalCid = terminalMode.cid
    const terminalAuthorityVersion = readerIntentVersionRef.current
    let previousSignature = null
    let stableFrames = 0

    const inspectCommittedLayout = () => {
      if (scrollRef.current !== scrollEl) return
      const mode = modeRef.current
      // A newer send has its own pin lifecycle. A reader gesture may also have
      // retired this terminal pin; neither may be settled by the old turn.
      if (mode?.kind !== 'PIN_USER_MSG'
          || !mode.followWhenFilled
          || mode.cid !== terminalCid) {
        return
      }
      const authority = terminalLayoutAuthority({
        capturedVersion: terminalAuthorityVersion,
        currentVersion: readerIntentVersionRef.current,
        gestureWindowUntil: gestureWindowUntilRef.current,
        now: performance.now(),
        touchContactActive: touchContactCountRef.current > 0,
      })
      if (authority === 'stale') return
      if (authority === 'wait') {
        // Input alone is not reader movement. Keep the pin armed while a tap
        // or the input-to-first-scroll handoff owns the viewport. A real scroll
        // advances the generation and makes this plan stale; a no-scroll input
        // releases the gate and lets the ordinary committed-layout decision run.
        requestAnimationFrame(inspectCommittedLayout)
        return
      }

      const listEl = scrollEl.querySelector('.chat__list')
      const spacerEl = spacerRef.current
      const lastUserEl = _lastUserRowEl(scrollEl) || lastUserMsgRef.current
      if (!listEl || !spacerEl || !lastUserEl) {
        transitionMode(settledPinMode(mode), 'terminal:missing-layout-settle')
        persistMode()
        return
      }

      const spacerH = _computeSpacerH(
        scrollEl, listEl, lastUserEl, mode,
        { pinViewportHeight: observedScrollViewportRef.current.pinHeight, ...heldPlaces() },
      )
      const signature = [
        Math.round(listEl.offsetHeight),
        Math.round(lastUserEl.offsetTop),
        Math.round(scrollEl.clientHeight),
        Math.round(spacerH),
      ].join(':')
      stableFrames = signature === previousSignature ? stableFrames + 1 : 0
      previousSignature = signature

      const nextMode = modeAfterTerminalLayout(
        mode,
        spacerH,
        stableFrames >= 1,
      )
      if (nextMode === mode) {
        requestAnimationFrame(inspectCommittedLayout)
        return
      }

      // Keep styled geometry and the decision in the same frame. The main RO
      // normally wrote this value already; assigning the same value is a no-op.
      if (!scrollAuthorityAllowsCommit({
        capturedVersion: terminalAuthorityVersion,
        currentVersion: readerIntentVersionRef.current,
        gestureWindowUntil: gestureWindowUntilRef.current,
        now: performance.now(),
        touchContactActive: touchContactCountRef.current > 0,
      })) return
      spacerEl.style.height = `${spacerH}px`
      transitionMode(nextMode, spacerH <= 1
        ? 'terminal:reservation-filled'
        : 'terminal:short-reply-settle')
      writeMode(
        scrollEl,
        modeRef.current,
        'terminal:settle-layout',
        terminalAuthorityVersion,
      )
      persistMode()
    }

    requestAnimationFrame(inspectCommittedLayout)
  }, [
    chatId,
    lastUserMsgRef,
    persistMode,
    scrollRef,
    spacerRef,
    transitionMode,
    writeMode,
  ])

  // Shell calls this on committed pane-geometry changes for a mounted chat
  // (design §2). A stable identity is required — ChatView wires it to a
  // prop-change effect. Forwards to the live in-effect runner; no-op before the
  // scroll DOM mounts (single-pane chats never call it).
  const paneResized = useCallback(() => {
    const run = paneResizeRunRef.current
    if (run) run()
  }, [])

  // The owner submits the block: a hold on the entry worked in ends here
  // (entrySubmitFollow). A held tail keeps its hold through acceptance and
  // returns the submission that followEntryAnswerResponse releases once the
  // reply renders; null otherwise. Answers on screen keep their place there
  // (tailPlaceRef), and the reply they start is followed above the questions
  // still open. With every one of them scrolled out of view above questions
  // left open, the owner is at those: nothing moves.
  const endEntryHoldForSubmit = useCallback(({ inUnanswered = false, answered = [] } = {}) => {
    const scrollEl = scrollRef.current
    const leavesQuestions = openQuestionCount(scrollEl?.querySelector('.chat__list')) > answered.length
    const staysBelow = leavesQuestions && (inUnanswered || !requestInView(scrollEl, answered))
    tailPlaceRef.current = staysBelow ? null : answerPlaceFromScroll(scrollEl, answered)
    if (tailPlaceRef.current) readPlaceRef.current = null
    const follow = entrySubmitFollow({
      mode: modeRef.current,
      followedAt: entryFollowedAtRef.current,
      intentVersion: readerIntentVersionRef.current,
      atBottom: isNearPhysicalBottom(scrollEl),
      atTail: !inUnanswered && entrySubmitAtTail(scrollEl, footRef.current),
      inUnanswered,
    })
    entryFollowedAtRef.current = null
    if (follow === 'now') transitionMode({ kind: 'FOLLOW_BOTTOM' }, 'reader:answer-follows-reply')
    const followsReply = leavesQuestions && !staysBelow
    if (followsReply && modeRef.current?.kind === 'FOLLOW_BOTTOM') waitBelowReply()
    return follow === 'on-response' ? { readerIntentVersion: readerIntentVersionRef.current, followsReply } : null
  }, [scrollRef, footRef, transitionMode, waitBelowReply])

  // The open questions are about to step aside for a turn (before the commit
  // that takes them out). The conversation keeps its place: the room they leave
  // is reserved at once and by every layout pass until then, so that commit
  // cannot shorten the transcript under the reader. A Submit
  // has just taken its answer's place, which stands. A hold on one of the
  // questions moves to the conversation, so it never follows them back.
  const holdPlaceForQuestions = useCallback(({ bySubmit = false } = {}) => {
    const scrollEl = scrollRef.current
    // An opening that shows the chat mid-turn never drew them: no room is owed.
    if (!scrollEl || !readingPositionOwnerRef.current || !revealedRef.current) return
    const questions = questionAtTail(scrollEl.querySelector('.chat__list'))
    if (!questions) return
    const place = conversationPlaceFromScroll(scrollEl)
    if (!(bySubmit && tailPlaceRef.current)) tailPlaceRef.current = place
    if (place && modeRef.current?.kind === 'ANCHOR_AT' && modeRef.current.key === questions.dataset.key) {
      transitionMode({ kind: 'ANCHOR_AT', ...place }, 'layout:questions-step-aside')
    }
    const spacerEl = spacerRef.current
    leavingRoomRef.current = questions.offsetHeight + questionFootHeight(questions.parentElement)
    if (spacerEl) spacerEl.style.height = `${spacerEl.offsetHeight + leavingRoomRef.current}px`
  }, [scrollRef, spacerRef, transitionMode])

  // They are out: from the next layout pass the place alone sizes the room.
  const questionsSteppedAside = useCallback(() => { leavingRoomRef.current = 0 }, [])

  // The answers were refused: the block is whole again and keeps no room.
  const forgetAnswerPlace = useCallback(() => {
    tailPlaceRef.current = null
    questionWaitsBelowRef.current = false
  }, [])

  // The first content of the reply that answer started has committed (the
  // ChatView layout effect, before it paints): the held tail follows it.
  const followEntryAnswerResponse = useCallback((submission) => {
    const next = modeAfterEntryAnswerResponse({
      currentMode: modeRef.current,
      submission,
      currentReaderIntentVersion: readerIntentVersionRef.current,
    })
    // The reader's Submit asked for this follow; the reply only times it.
    if (!next) return
    transitionMode(next, 'reader:answer-follows-reply')
    if (submission.followsReply) waitBelowReply()
  }, [transitionMode, waitBelowReply])

  const composerEdited = useCallback((event) => {
    composerEditRunRef.current?.(event)
  }, [])

  return {
    gestureWindowUntilRef,
    revealed,
    shown,
    pinning: pinModeActive,
    following,
    followingReply,
    followLatest,
    capturePaginationRequest,
    preparePaginationPrepend,
    restorePaginationPrepend,
    readSendIntent,
    captureSendIntent,
    commitSendIntent,
    cancelQuestionSubmission,
    prepareQuestionSubmission,
    freezeForegroundReturn,
    freezeQuestionSubmission,
    freezeQueuedSubmission,
    holdForResume,
    resumeQuestionSubmissionOnResponse,
    endEntryHoldForSubmit,
    holdPlaceForQuestions,
    questionsSteppedAside,
    forgetAnswerPlace,
    followEntryAnswerResponse,
    revealConversationTail,
    revealPendingQuestion,
    revealOpenedPart,
    revealAnchor,
    reenterSavedLocation,
    reapplyActiveMode,
    settleSendIntent,
    settleStreamingPin,
    composerEdited,
    paneResized,
    reader,
  }
}
