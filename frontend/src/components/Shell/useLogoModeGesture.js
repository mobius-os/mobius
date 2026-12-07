import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  HOLD_MS, chargeAfterFrame, decidePointerMove, isSwipeRight, swipeAllowed, movedBeyondSlop,
  holdComplete, runHoldCompletion,
} from './logoHoldMachine.js'

// How long a touch/pen pointerdown's provenance justifies suppressing a native
// contextmenu on the brand. The browser's long-press contextmenu fires at its own
// ~500ms threshold — comfortably inside this — so a genuine long-press is still
// suppressed; a keyboard contextmenu arriving later inherits no stale pointer type.
const POINTER_PROVENANCE_MS = 1500
// A touch/pen release within this distance of its press is a tap (a thumb tap
// routinely drifts past the 10px hold slop), and only if shorter than a
// deliberate hold would take to settle.
const TAP_SLOP_PX = 24
const TAP_MAX_MS = 700

// Builder-mode shortcuts hosted on the top-left logo cluster. The explicit header
// button is the discoverable one-tap path; the mark remains a mode indicator (180deg
// twist + wordmark tint), and its single-tap drawer job is unchanged. Power users can
// also enter/exit builder mode with a deliberate second gesture on the mark:
//
//   - HOLD ~450ms (touch OR mouse press-and-hold): the CHARGE model — the logo
//     itself COMPRESSES (scale driven by the --hold-progress rAF var), and on
//     completion the mode flips with a SINGLE haptic pulse + the logo springs
//     (enter) or snaps (exit) back. There are no mid-hold ramp ticks: one clean
//     vibration at completion, never a buzzy series (owner call 2026-07-19). An
//     early release is just a tap → drawer; movement beyond a small slop cancels
//     cleanly.
//   - a touch SWIPE-RIGHT flips the mode too; its slop suppresses the trailing
//     click so a swipe never also toggles the drawer.
//
// There are NO double-tap semantics — two taps are just two taps.
//
// The pure thresholds/predicates and the completion feedback live in
// logoHoldMachine.js so the contract is unit-testable without React/DOM.
//
// The press is POINTER-CAPTURED and keyed by pointerId (adversarial review §5/§6):
// events for a press that leaves the brand, or a second finger, cannot mis-drive
// the state machine, and any drawer-open from another path cancels a live hold.

export function prefersReducedMotion() {
  try {
    return typeof window !== 'undefined' && !!window.matchMedia
      && window.matchMedia('(prefers-reduced-motion: reduce)').matches
  } catch { return false }
}

export function useLogoModeGesture({
  onToggleMode, brandRef, enabled = true, drawerOpen = false, builderModeActive = false,
  // Touch/pen taps are activated HERE, not by the browser's click: the brand
  // cancels its touchstart so Chrome never runs its own long-press gesture on
  // it. That gesture buzzes at ~500ms even with contextmenu prevented, which
  // stacked a second haptic on the hold's single completion pulse whenever the
  // finger stayed down. With no browser click, a touch tap calls onTap.
  onTap,
  // The live captured-scene descriptor or null. The hold hands its compression off
  // to this descriptor: while an animated mode change owns the logo, the mark holds
  // .84 and springs back at the scene's completion instead of
  // flashing its own ignite/snap (round 4 item 1). The gesture only READS it — to
  // know when the animated beat has settled so the hold's ownership latch can clear.
  transition = null,
}) {
  const [holding, setHolding] = useState(false)
  // '' | 'igniting' (spring into builder) | 'snapping' (snap back to single) — the
  // one-shot completion animation class for an INSTANT flip (reduced motion, an empty
  // tree). An ANIMATED beat suppresses it: the descriptor owns the spring instead.
  const [flourish, setFlourish] = useState('')
  // True once a completed HOLD started an animated scene, so the logo's compression
  // is handed to the descriptor's release rather than an immediate ignite/snap. It
  // persists across epoch SUPERSESSION (a keyboard/swipe retoggle during a hold-owned
  // beat inherits the compression against the newest epoch) and is cleared only when
  // no animated enter/exit descriptor remains — never merely because the epoch
  // changed. ShellBrand reads it to emit the is-beat-held classes.
  const [holdOwnsBeat, setHoldOwnsBeat] = useState(false)
  // { pressStamp, frameAt, charged, x, y, pointerId, pointerType } while a press is active; null between
  // presses. pointerType is retained so onContextMenu can suppress the native
  // long-press menu for touch/pen even after the press ended (see below).
  const pressRef = useRef(null)
  const rafRef = useRef(0)
  // The pointerType of the most recent pointerdown on the brand ('touch' | 'pen' |
  // 'mouse' | ''). onContextMenu reads it to decide whether a contextmenu is a
  // touch/pen long-press (always suppress on this control) or a desktop mouse
  // right-click (keep its native menu). Persists past press-end so a late-firing
  // long-press contextmenu is still recognized as touch. See onContextMenu.
  const lastPointerTypeRef = useRef('')
  // When that provenance was stamped. It EXPIRES (finding 5): a touch/pen menu is
  // suppressed only within a short window of the pointer that set it — otherwise a
  // KEYBOARD context menu (Menu key / Shift+F10) on the focused brand, which has no
  // pointer event, would inherit a stale 'touch'/'pen' and be wrongly suppressed,
  // regressing keyboard/AT access to the native menu. A keydown on the brand also
  // clears it (onKeyDown below) so the keyboard path never inherits pointer state.
  const lastPointerTypeAtRef = useRef(0)
  // Set when a POINTER gesture (completed hold, swipe, or drag) consumed the
  // activation, so the trailing compatibility click does NOT also toggle the
  // drawer. Only ever read for a pointer click (detail >= 1) — a keyboard click
  // (detail 0) is never the compat click, so a stale flag can't eat the next Enter
  // (review §13).
  //
  // Its lifetime is the OWNING GESTURE, not a frame or a timeout. The flag can be
  // armed while the pointer is still DOWN (a rejected multi-frame drag, or a
  // hold/swipe that completes mid-gesture), so it stays live until that pointer is
  // actually RELEASED — a real pointerup or pointercancel, NOT a lostpointercapture
  // (Chromium revokes capture mid-gesture while buttons=1, frames before release).
  // A document observer catches that terminal even when a lost capture sends it
  // off-brand. The browser emits the guarded compat click in the SAME turn as the
  // release, so only THEN do we start a single-frame expiry (suppressClearRef): the
  // release-turn compat click is consumed, and a click in any later turn — e.g. an
  // unrelated WebKit post-swipe "click without pointerdown" after a touch-open →
  // swipe-close — arrives after the flag has cleared and still activates navigation.
  const suppressClickRef = useRef(false)
  // The pointerId whose gesture armed the live suppression, or null. Expiry is only
  // started by THAT pointer's release, so a second finger lifting can't retire the
  // primary's guard, and a release recorded before pressRef was nulled (a drag the
  // move handler already ended) is still matched at pointerup.
  const suppressPointerRef = useRef(null)
  // The rAF handle for the one-frame expiry that runs AFTER the owning pointer's
  // release turn, or 0. Touch's cancelled touchstart (and a WebKit long-press) mean
  // the guarded compat click is frequently never delivered, so without this bound
  // the flag would linger and swallow a later unrelated click. Scheduled only at the
  // real release — never as a proxy for gesture completion while the pointer is down.
  const suppressClearRef = useRef(0)
  // The touch/pen press that may still resolve as a tap on release, kept apart
  // from pressRef so a thumb that drifts past the hold slop (abandoning the
  // HOLD) can still open the drawer, as the browser's own tap slop used to allow.
  const tapCandidateRef = useRef(null)
  // The pointerId we currently hold capture for, or null. Capture outlives the
  // HOLD: a drift can abandon the hold while a tap is still eligible, and real
  // Chromium stops routing off-brand pointermoves the instant capture is dropped
  // (finding: a 14px drift dropped capture yet kept the tap candidate, so a later
  // out-and-back excursion was never observed and still resolved as a tap). The
  // capture is therefore released only once the pointer is fully done — no live
  // press AND no tap pending — so the whole excursion is still delivered here.
  const capturedPointerRef = useRef(null)
  // Click ownership is retired by the owning pointer's ACTUAL up/cancel, which —
  // after a lost capture (Chromium revokes it mid-gesture while buttons=1, many
  // frames before release) — can land OUTSIDE the brand and never reach the button
  // handler. A document-level observer keyed to the pressed pointerId catches that
  // terminal wherever it is delivered. ownerReleaseCleanupRef removes it.
  const observedPointerRef = useRef(null)
  const ownerReleaseCleanupRef = useRef(null)

  const writeProgress = useCallback((p) => {
    const el = brandRef?.current
    if (el) el.style.setProperty('--hold-progress', String(p))
  }, [brandRef])

  const stopRaf = useCallback(() => {
    if (rafRef.current) { cancelAnimationFrame(rafRef.current); rafRef.current = 0 }
  }, [])

  // Cancel a pending suppression-expiry frame. Called when the flag is re-armed by
  // a fresh press, consumed by its click, or cleared, so at most one expiry is ever
  // pending.
  const cancelSuppressClear = useCallback(() => {
    if (suppressClearRef.current) { cancelAnimationFrame(suppressClearRef.current); suppressClearRef.current = 0 }
  }, [])

  // Drop the suppression entirely: no flag, no owner, no pending expiry.
  const clearClickSuppression = useCallback(() => {
    cancelSuppressClear()
    suppressClickRef.current = false
    suppressPointerRef.current = null
  }, [cancelSuppressClear])

  // Arm the trailing-click suppression for the gesture on `pointerId`. Does NOT
  // schedule expiry: the pointer may still be down (a rejected drag, or a hold/swipe
  // that completed mid-gesture), and its compat click only arrives at the eventual
  // release. endClickOwnership starts the expiry then.
  const armClickSuppression = useCallback((pointerId) => {
    suppressClickRef.current = true
    if (pointerId != null) suppressPointerRef.current = pointerId
  }, [])

  // Remove the document-level owner-release observer, if any.
  const stopOwnerReleaseObserver = useCallback(() => {
    observedPointerRef.current = null
    if (ownerReleaseCleanupRef.current) { ownerReleaseCleanupRef.current(); ownerReleaseCleanupRef.current = null }
  }, [])

  // The owning pointer has ACTUALLY released (a real pointerup / pointercancel —
  // NOT a lostpointercapture, which fires while the finger is still down). If it
  // armed the suppression, keep the flag through THIS release turn so the browser's
  // trailing compat click is still swallowed, then expire it on the next frame so no
  // later, unrelated click inherits it. A different pointer's release is ignored, and
  // an expiry already in flight is left alone so repeat terminals don't reschedule.
  const endClickOwnership = useCallback((pointerId) => {
    if (!suppressClickRef.current || suppressClearRef.current) return
    if (suppressPointerRef.current != null && suppressPointerRef.current !== pointerId) return
    suppressPointerRef.current = null
    suppressClearRef.current = requestAnimationFrame(() => {
      suppressClearRef.current = 0
      suppressClickRef.current = false
    })
  }, [])

  // Observe the owning pointer's real terminal at the document, so a release that
  // lands outside the brand after a lost capture still retires click ownership. The
  // handler runs AFTER the brand's own pointerup (React roots its listeners below
  // document), so by then a release-path gesture has already armed; a gesture that
  // armed earlier (a rejected drag, a hold ended by lost capture) is armed already.
  const observeOwnerRelease = useCallback((pointerId) => {
    stopOwnerReleaseObserver()
    if (typeof document === 'undefined') return
    observedPointerRef.current = pointerId
    const onDocRelease = (e) => {
      if (e && e.pointerId !== observedPointerRef.current) return
      endClickOwnership(e ? e.pointerId : observedPointerRef.current)
      stopOwnerReleaseObserver()
    }
    document.addEventListener('pointerup', onDocRelease)
    document.addEventListener('pointercancel', onDocRelease)
    ownerReleaseCleanupRef.current = () => {
      document.removeEventListener('pointerup', onDocRelease)
      document.removeEventListener('pointercancel', onDocRelease)
    }
  }, [stopOwnerReleaseObserver, endClickOwnership])

  // Release the pointer capture taken at press start, keyed by the id we actually
  // captured (the press may already be cleared when a kept-alive tap finally
  // resolves). Idempotent — safe to call on every terminal path.
  const releaseCapture = useCallback(() => {
    const id = capturedPointerRef.current
    if (id == null) return
    capturedPointerRef.current = null
    if (brandRef?.current) {
      try { brandRef.current.releasePointerCapture?.(id) } catch { /* already released */ }
    }
  }, [brandRef])

  // Release capture only once the pointer is truly done: no live press AND no tap
  // still eligible. Keeping it through an abandoned hold is what lets a drift's
  // out-and-back excursion keep arriving here so the finger that leaves the tap
  // slop and returns is correctly disqualified instead of resolving as a tap.
  const maybeReleaseCapture = useCallback(() => {
    if (!pressRef.current && !tapCandidateRef.current) releaseCapture()
  }, [releaseCapture])

  // End the active press. suppressClick=true means the gesture ACTED — it flipped
  // the mode (a completed hold or a swipe) or the drawer opened underneath it — so
  // the trailing pointer click must NOT also toggle the drawer. false leaves the
  // native click alone.
  //
  // An ABANDONED MOUSE press passes false: whether a drag was still a tap is the
  // BROWSER's call, and it simply does not synthesize a click for a real mouse
  // drag or scroll, so a genuine mouse tap still toggles via its native click.
  //
  // Touch and pen activation, by contrast, is OWNED by this hook: their taps fire
  // via onTap and their trailing native click must never ALSO toggle the drawer.
  // Touch has no native click (its touchstart is cancelled), but PEN still emits a
  // compat click — so a pen drag the hook rejected would otherwise activate the
  // drawer through that click (finding: a 34px pen drag, cancelled by the hook,
  // still opened the drawer via the trailing native click). Every touch/pen press
  // therefore suppresses its trailing click here, whatever the pointer flag says,
  // keeping pen ownership consistent with touch; a MOUSE keeps its native click.
  //
  // Capture is NOT released here when a tap may still resolve (maybeReleaseCapture
  // keeps it until the pointer is fully done); see capturedPointerRef.
  const endPress = useCallback(({ suppressClick }) => {
    stopRaf()
    writeProgress(0)
    const press = pressRef.current
    pressRef.current = null
    setHolding(false)
    const ownsClick = !!press && (press.pointerType === 'touch' || press.pointerType === 'pen')
    maybeReleaseCapture()
    // Arm for THIS press's pointer. If it ended during a move (pointer still down)
    // the expiry waits for its real release; endPress from a release path arms it
    // and the terminating handler starts the expiry right after.
    if (suppressClick || ownsClick) armClickSuppression(press?.pointerId)
  }, [stopRaf, writeProgress, maybeReleaseCapture, armClickSuppression])

  // Stable feature-detected haptic — a graceful no-op where the Vibration API is
  // absent (iOS Safari). Stable identity so it doesn't churn the rAF callbacks.
  const vibrateFn = useCallback((ms) => {
    if (typeof navigator !== 'undefined' && typeof navigator.vibrate === 'function') {
      try { navigator.vibrate(ms) } catch { /* unsupported */ }
    }
  }, [])

  const completeHold = useCallback(() => {
    if (!pressRef.current) return
    writeProgress(1)
    // Direction is decided by the CURRENT mode: entering builder springs + buzzes
    // 12; snapping back to single snaps + buzzes 8. The card-deal / pane-out are
    // CSS driven by the mode class change, not here.
    const entering = !builderModeActive
    // Thread the HONEST cause (finding F13): a completed hold is 'hold'. Toggle FIRST
    // and inspect the receipt so the flourish decision knows whether an animated beat
    // armed. The mode flip is synchronous, so the descriptor class takes over the
    // logo's scale in the SAME batched paint (endPress resets --hold-progress to 0,
    // but the is-beat-held animation's backwards fill holds .84 through the delay).
    tapCandidateRef.current = null
    const receipt = onToggleMode?.('hold')
    // A completed hold can be a deliberate no-op when Standard is the empty New
    // Chat landing, with no concrete screen to seed into Builder. Release the
    // gesture without playing feedback for a mode change that did not happen.
    if (receipt?.changed === false) {
      endPress({ suppressClick: true })
      return
    }
    const animated = !!(receipt && receipt.animated)
    if (animated) setHoldOwnsBeat(true)
    runHoldCompletion({
      vibrate: vibrateFn,
      reducedMotion: prefersReducedMotion(),
      entering,
      // An INSTANT flip (empty tree / reduced motion) keeps the immediate ignite/snap;
      // an ANIMATED beat hands the spring to the descriptor, so no flourish here (the
      // haptic always fires — motion is what the beat owns, feedback is not).
      startFlourish: animated ? undefined : (isEntering) => {
        setFlourish('')
        requestAnimationFrame(() => setFlourish(isEntering ? 'igniting' : 'snapping'))
      },
    })
    endPress({ suppressClick: true })
  }, [writeProgress, onToggleMode, endPress, builderModeActive, vibrateFn])

  // The rAF loop drives the compress + completion — no setTimeout anywhere, so the
  // tap path carries zero latency and the hold cannot leak a timer. It fires NO
  // haptic itself: the ONLY vibration is the single completion pulse in
  // completeHold, so a hold buzzes exactly once (owner call 2026-07-19 — the old
  // mid-hold ramp ticks read as a double/triple buzz within the ~450ms window).
  const tick = useCallback(() => {
    const press = pressRef.current
    if (!press) return
    const now = performance.now()
    press.charged = chargeAfterFrame(press.charged, now - press.frameAt)
    press.frameAt = now
    const p = press.charged / HOLD_MS
    if (p >= 1) { completeHold(); return }
    writeProgress(p)
    rafRef.current = requestAnimationFrame(tick)
  }, [completeHold, writeProgress])

  const onPointerDown = useCallback((e) => {
    if (!enabled) return
    // Record the pointer type + when, before the mouse-button guard below can bail
    // — onContextMenu reads it to suppress the touch/pen long-press menu even for a
    // right-click-style contextmenu (review: item C), but only while FRESH (finding 5).
    lastPointerTypeRef.current = e.pointerType
    lastPointerTypeAtRef.current = performance.now()
    // Primary pointer and button only: a mouse right-click, a pen barrel button,
    // or a second finger landing while another touches the screen is never a
    // tap or hold (touch always reports button 0).
    if (e.button !== 0 || e.isPrimary === false) return
    if (pressRef.current) return // a press is already live — ignore a second pointer
    // A fresh press owns the next click; drop any suppression (flag, owner and
    // pending expiry) left by the previous gesture.
    clearClickSuppression()
    const pressedAt = performance.now()
    pressRef.current = { pressStamp: e.timeStamp, frameAt: pressedAt, charged: 0, x: e.clientX, y: e.clientY, pointerId: e.pointerId, pointerType: e.pointerType }
    tapCandidateRef.current = e.pointerType === 'mouse'
      ? null
      : { pointerId: e.pointerId, x: e.clientX, y: e.clientY, stamp: e.timeStamp }
    setHolding(true)
    writeProgress(0)
    stopRaf()
    // Capture so a press that leaves the brand still delivers move/up here and the
    // machine ends deterministically (review §5).
    try { brandRef?.current?.setPointerCapture?.(e.pointerId); capturedPointerRef.current = e.pointerId } catch { /* capture optional */ }
    // Watch this pointer's real terminal at the document too: if the browser revokes
    // capture mid-gesture, the actual up/cancel can arrive off-brand, and that — not
    // the lost capture — is when click ownership ends.
    observeOwnerRelease(e.pointerId)
    rafRef.current = requestAnimationFrame(tick)
  }, [enabled, tick, stopRaf, writeProgress, brandRef, clearClickSuppression, observeOwnerRelease])

  const onPointerMove = useCallback((e) => {
    // Keep tracking the touch tap even after the narrower hold slop ended the
    // press. Returning to the origin must not revive a real drag as a tap.
    const candidate = tapCandidateRef.current
    if (candidate?.pointerId === e.pointerId
      && Math.hypot(e.clientX - candidate.x, e.clientY - candidate.y) > TAP_SLOP_PX) {
      // The excursion the kept-alive capture let us observe: the tap is gone, so
      // nothing is pending and the capture can finally be released.
      tapCandidateRef.current = null
      maybeReleaseCapture()
    }
    const press = pressRef.current
    if (!press || e.pointerId !== press.pointerId) return
    const dx = e.clientX - press.x
    const dy = e.clientY - press.y
    // pointerType gates the swipe (finding F12): a mouse drag classifies as 'cancel'.
    const decision = decidePointerMove(dx, dy, press.pointerType)
    if (decision === 'swipe') {
      // Swipe-right flips the mode; slop suppresses the trailing tap. Honest cause.
      tapCandidateRef.current = null
      onToggleMode?.('swipe')
      endPress({ suppressClick: true })
    } else if (decision === 'cancel') {
      // Movement beyond the hold slop — abandon the HOLD (no mode flip). Whether
      // it was still a tap is decided on release: a mouse by its native click, a
      // drifting thumb by the wider touch tap slop (releaseAsTap).
      endPress({ suppressClick: false })
    }
    // 'continue' → keep holding; the rAF loop keeps filling the ring.
  }, [onToggleMode, endPress, maybeReleaseCapture])

  // Resolve a touch/pen release as a tap: within a thumb-sized slop and short of
  // a deliberate hold. Arms the click guard so a browser that still synthesizes a
  // click for a cancelled touchstart can never toggle the drawer twice.
  const releaseAsTap = useCallback((e, candidate) => {
    if (!candidate || candidate.pointerId !== e.pointerId) return
    const dx = e.clientX - candidate.x
    const dy = e.clientY - candidate.y
    if (Math.hypot(dx, dy) > TAP_SLOP_PX) return
    if (e.timeStamp - candidate.stamp >= TAP_MAX_MS) return
    armClickSuppression(candidate.pointerId)
    onTap?.()
  }, [onTap, armClickSuppression])

  const onPointerUp = useCallback((e) => {
    // Only this pointer's own release may consume its tap candidate; a second
    // finger lifting must not steal or clear the first finger's tap.
    const candidate = tapCandidateRef.current?.pointerId === e.pointerId
      ? tapCandidateRef.current
      : null
    if (candidate) tapCandidateRef.current = null
    const press = pressRef.current
    if (!press || e.pointerId !== press.pointerId) {
      // No live press (a drift already abandoned the hold — or a move-handler
      // reject already ended it — with capture kept) or a different pointer's
      // release: resolve this pointer's tap, then let go of the capture once
      // nothing is pending.
      releaseAsTap(e, candidate); maybeReleaseCapture()
    } else {
      // Classify the release by ELAPSED TIME + DISPLACEMENT, never by liveness
      // (review §4): a delayed final rAF must not let a ≥450ms release fall through
      // as a tap, and a fast flick whose only movement lands on this event is still
      // a swipe. Elapsed comes from the input timestamps, which record when the
      // finger really pressed and lifted: a busy device can deliver a quick tap's
      // release most of a second late, and that delay is not a hold.
      const dx = e.clientX - press.x
      const dy = e.clientY - press.y
      const elapsed = e.timeStamp - press.pressStamp
      // Swipe-right flips ONLY for touch/pen (finding F12); a mouse drag past the slop
      // hits the movedBeyondSlop cancel just below, so a mouse never toggles the mode.
      if (swipeAllowed(press.pointerType) && isSwipeRight(dx, dy)) { onToggleMode?.('swipe'); endPress({ suppressClick: true }) }
      // Displacement past the hold slop only rules out the mode FLIP; a mouse's
      // native click and a touch tap's wider slop (releaseAsTap) still decide
      // tap-vs-drag.
      else if (movedBeyondSlop(dx, dy)) { endPress({ suppressClick: false }); releaseAsTap(e, candidate) }
      else if (holdComplete(elapsed)) { completeHold() } // held long enough → flip
      // A genuine short tap: a mouse keeps its native click; touch/pen taps are
      // activated here because their touchstart was cancelled (see onTap).
      else { endPress({ suppressClick: false }); releaseAsTap(e, candidate) }
    }
    // The owning pointer has now ACTUALLY released. If this gesture armed click
    // suppression — even a reject the move handler ended several frames ago — hold
    // it through this release turn (its compat click) and expire it next frame.
    endClickOwnership(e.pointerId)
    // Tear the observer down ONLY for its own pointer: an UNRELATED pointer lifting
    // on the brand while the owner is still off-brand (capture lost) must not remove
    // the owner's observer, or the owner's real off-brand release is never seen and
    // the guard never expires — a later click-only navigation would stay swallowed.
    if (e.pointerId === observedPointerRef.current) stopOwnerReleaseObserver()
  }, [onToggleMode, endPress, completeHold, releaseAsTap, maybeReleaseCapture, endClickOwnership, stopOwnerReleaseObserver])

  // The browser took the gesture (rare once touchstart is cancelled; a mouse or
  // pen can still be taken). A pointercancel IS terminal. Abandon the hold and any
  // pending touch tap, then close out click ownership.
  const onPointerCancel = useCallback((e) => {
    const press = pressRef.current
    if (e && tapCandidateRef.current?.pointerId === e.pointerId) tapCandidateRef.current = null
    if (!press || (e && e.pointerId !== press.pointerId)) { maybeReleaseCapture() }
    else endPress({ suppressClick: false })
    endClickOwnership(e?.pointerId)
    // Only the observed owner's own cancel retires its observer (see onPointerUp).
    if (e && e.pointerId === observedPointerRef.current) stopOwnerReleaseObserver()
  }, [endPress, maybeReleaseCapture, endClickOwnership, stopOwnerReleaseObserver])

  // A LOST pointer capture cancels the live HOLD so a dangling rAF can't complete a
  // press the browser already took away (finding 11) — but it is NOT terminal for
  // click ownership. Chromium revokes capture mid-gesture with buttons=1, many
  // frames before the real up; retiring the suppression here expires it early and
  // the eventual native click navigates. So end the press (stopping the rAF) WITHOUT
  // scheduling the expiry, and leave the document observer in place: this pointer's
  // actual up/cancel — even off-brand, since capture is gone — retires ownership.
  const onLostPointerCapture = useCallback((e) => {
    // Only the capture we actually hold being lost matters.
    if (e && capturedPointerRef.current != null && e.pointerId !== capturedPointerRef.current) return
    const press = pressRef.current
    tapCandidateRef.current = null
    capturedPointerRef.current = null
    if (!press || (e && e.pointerId !== press.pointerId)) return
    endPress({ suppressClick: false })
  }, [endPress])

  const onContextMenu = useCallback((e) => {
    // Suppress the native long-press context menu / image-callout ON THE BRAND for
    // touch and pen. The brand is a control, never a menu target, so a touch/pen
    // long-press must ALWAYS activate builder mode instead of raising a menu.
    //
    // Gating on a LIVE press alone (pressRef.current) LEAKS the menu: the browser's
    // long-press `contextmenu` fires at its OWN threshold (~500ms), which can land
    // AFTER the ~450ms hold completes — completeHold has already run endPress and
    // nulled pressRef — or after a slop-cancel nulled it, so the guard sees no press
    // and lets the native menu through. That timing race is the owner's "sometimes
    // holding the logo opens the image [with a download option]" report. Keying off
    // the LAST pointer type (set on every pointerdown, right-click included)
    // suppresses touch/pen while leaving a desktop MOUSE right-click its native
    // menu. The touch/pen provenance EXPIRES (finding 5): it justifies suppression
    // only within POINTER_PROVENANCE_MS of the pointerdown that set it, so a later
    // KEYBOARD contextmenu (Menu key / Shift+F10, no pointer event) on the focused
    // brand is NOT suppressed and keyboard/AT users still reach the native menu. A
    // still-live press is always suppressed (its long-press menu is definitionally
    // fresh). INVARIANT: contextmenu on the brand is prevented for every FRESH
    // touch/pen interaction, whether or not a press is still live.
    const pt = lastPointerTypeRef.current
    const fresh = (performance.now() - lastPointerTypeAtRef.current) < POINTER_PROVENANCE_MS
    if (((pt === 'touch' || pt === 'pen') && fresh) || pressRef.current) e.preventDefault()
  }, [])

  // A keyboard interaction on the brand clears pointer provenance (finding 5): the
  // very next contextmenu is then keyboard-invoked and must reach the native menu.
  // Wired into the brand's onKeyDown alongside the mode-toggle key handling.
  const onKeyDown = useCallback(() => {
    lastPointerTypeRef.current = ''
    lastPointerTypeAtRef.current = 0
  }, [])

  // Read + reset the pointer-click suppression. `detail` is the click event's
  // detail: 0 means a keyboard-generated click, which is NEVER the compat click a
  // pointer gesture leaves behind, so it is never suppressed (review §13). The
  // caller opens the drawer only when this returns false.
  const consumeSuppressedClick = useCallback((detail) => {
    if (detail === 0) return false
    if (!suppressClickRef.current) return false
    clearClickSuppression()
    return true
  }, [clearClickSuppression])

  // Clears the one-shot spring/snap class when its animation ends.
  const onAnimationEnd = useCallback(() => { setFlourish('') }, [])

  // A drawer-open from ANY path (plain Enter, a queued open, a sibling) while a
  // hold is live cancels it — otherwise the rAF keeps ticking and later flips the
  // mode behind the open drawer (review §6). suppressClick so the eventual pointer
  // release can't close the drawer the user just opened.
  useEffect(() => {
    if (!drawerOpen) return
    // A pending tap must not undo an open that came from elsewhere.
    tapCandidateRef.current = null
    if (pressRef.current) endPress({ suppressClick: true })
  }, [drawerOpen, endPress])

  // Cancel a live hold on any interruption that ends the gesture's validity: the
  // tab HIDING, the window BLURRING, or a bfcache PAGEHIDE (finding 11). The rAF
  // measures elapsed WALL time (performance.now), so a hide after pointerdown and a
  // return >450ms later would otherwise complete a hold the user never finished and
  // toggle the mode with no current gesture. lostpointercapture is handled by
  // onLostPointerCapture (wired on the brand button).
  useEffect(() => {
    const cancel = () => {
      tapCandidateRef.current = null
      if (pressRef.current) endPress({ suppressClick: true })
    }
    const onHidden = () => { if (typeof document !== 'undefined' && document.visibilityState === 'hidden') cancel() }
    window.addEventListener('blur', cancel)
    window.addEventListener('pagehide', cancel)
    document.addEventListener('visibilitychange', onHidden)
    return () => {
      window.removeEventListener('blur', cancel)
      window.removeEventListener('pagehide', cancel)
      document.removeEventListener('visibilitychange', onHidden)
    }
  }, [endPress])

  // Cancel the brand's touchstart (non-passive; React's touch listeners are
  // passive) so the browser runs no tap or long-press gesture on it: no
  // long-press haptic, menu or text selection. Pointer events still arrive, and
  // onPointerUp activates taps itself (see onTap). Single-finger only.
  useEffect(() => {
    const el = brandRef?.current
    if (!el || !enabled) return undefined
    const onTouchStart = (e) => { if (e.touches.length === 1 && e.cancelable) e.preventDefault() }
    el.addEventListener('touchstart', onTouchStart, { passive: false })
    return () => el.removeEventListener('touchstart', onTouchStart, { passive: false })
  }, [brandRef, enabled])

  // Cancel any live rAF on unmount — the hold tick AND a pending suppression
  // expiry — and remove the document observer, so nothing runs against a dead
  // component.
  useEffect(() => () => {
    stopRaf(); clearClickSuppression(); stopOwnerReleaseObserver()
  }, [stopRaf, clearClickSuppression, stopOwnerReleaseObserver])

  // Clear the hold-owns-beat latch the moment no animated enter/exit descriptor
  // remains — the beat completed, was cancelled, or degraded to a drag preview. Keyed
  // on the descriptor's PHASE, never its epoch: a keyboard/swipe supersession keeps an
  // animated beat live under a new id, so the compression rides through to the newest
  // beat rather than clearing on the id change (round 4 item 1 interaction decisions).
  useLayoutEffect(() => {
    const animatedBeat = !!transition
      && (transition.phase === 'entering' || transition.phase === 'exiting')
    if (!animatedBeat && holdOwnsBeat) setHoldOwnsBeat(false)
  }, [transition, holdOwnsBeat])

  return {
    holding, flourish, holdOwnsBeat,
    onPointerDown, onPointerMove, onPointerUp, onPointerCancel, onContextMenu,
    onKeyDown, onLostPointerCapture,
    consumeSuppressedClick, onAnimationEnd,
  }
}
