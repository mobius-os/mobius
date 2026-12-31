/* The Goal rail and the helpers/waits stack stay pinned above the composer
   and step aside like a mobile browser's toolbar: as the reader scrolls up
   (away from the bottom) they sink behind the composer to the view bottom
   by as many pixels as the reader moved, and as the reader scrolls back down they rise again by
   the same amount, wherever the reader is in the history.

   One number drives it: the hide offset, clamped to [0, H], where H is the
   distance from the rows' resting top to the view bottom. It is published on
   the foot as `--foot-hide` (px) and `--foot-hide-fraction` (0 shown, 1
   gone); the rows and the floating stack above them (jump to latest, the
   question and resume nudges) share that offset, but the floating actions
   stop above the composer.

   A visual layer only. It reads scroll position and the controller's
   `data-scroll-mode`, and never writes scroll position, so scroll policy
   (useScrollMode, scroll/*) is untouched. The foot keeps its measured height,
   so the transcript's bottom clearance is the same hidden or shown.

   - At the physical bottom the rows are always fully shown.
   - Entering a live-end mode (FOLLOW_BOTTOM, PIN_USER_MSG: a send, the jump
     to latest, a follow that re-engaged) shows them: the reader is back at
     the conversation's end. While following they stay as they are, so a
     streamed reply running a frame ahead of the follow never moves them.
   - Only the reader's own scrolling moves them. A scroll counts as the
     reader's while a wheel, a scroll key the browser spends on the
     transcript, touch or scrollbar drag is in
     progress or happened within READER_SCROLL_WINDOW_MS, and each such
     scroll extends the window so momentum after a lift still counts. Space
     or Shift+Space that the browser spends scrolling the reader (focus on a
     link, the scroller, or other content that does not consume it) counts
     too. A tap, click, Enter or Space that activates a control in the
     transcript (opening a command group) is not scrolling: it opens no
     window, so the position repair that keeps the tapped header still never
     moves the rows. Assistive technology activates such a control by
     dispatching a click with no preceding pointerdown or keydown (a
     synthetic click, detail 0); that click closes the window too, so the
     repair is not read as the reader's motion. Activating a control closes
     any prior gesture window, even if a wheel or drag happened just before
     the tap. A key that edits text (a focused field or contenteditable) is
     neither scrolling nor activation: it leaves any gesture window as it is.
     Anything else (scroll to bottom,
     anchor repairs, restores, the controller's follow writes) is programmatic
     and ignored. The controller
     does not expose its own gesture window, so this keeps its own read-only,
     with the same 250ms quiet edge (GESTURE_SETTLE_MS) rather than sharing
     state.
   - A layout change in the same frame can only shrink the counted motion
     (readerScrollMotion), so an older page prepended above a scrolling
     reader, which the controller compensates in scrollTop, is not counted as
     a jump back down.
   - A size change (a composer line, a helper row) is applied in the same
     pre-paint pass that reports it, so hidden rows never peek for a frame.
   - What a row or a queued message opens (FootRise) makes the travel longer
     too, but the reader tapped with the rows where they stand: partly sunk
     rows keep their offset in pixels as it opens and closes. Keeping the
     share instead sank them, and what a row had just opened, out of sight.
   - Once only a sliver of the top row still shows they are inert: no taps,
     no focus. That is counted in pixels of their own height: a share of a
     tall stack is more than a row, and the travel grows with what opens
     below them.
   - With reduced motion they snap fully hidden or shown by direction. */
import { useLayoutEffect } from 'react'
import { FOOT_OPENED } from '../footHeight.js'

// Within this of the end counts as the physical bottom (sub-pixel scrollTop).
export const FOOT_REVEAL_BOTTOM_PX = 2
// Less than half a row left above the composer or the queue: too little to press.
export const FOOT_COVERED_PX = 12
export const READER_SCROLL_WINDOW_MS = 250
const REDUCED_MOTION_QUERY = '(prefers-reduced-motion: reduce)'
// Scroll-controller modes that hold the view at the conversation's live end.
const LIVE_END_MODES = new Set(['FOLLOW_BOTTOM', 'PIN_USER_MSG'])
const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End'])
// Roles whose elements fire a click on Space (and Enter), like a native button.
const SPACE_ACTIVATED_ROLES = new Set([
  'button', 'checkbox', 'radio', 'switch', 'tab',
  'menuitem', 'menuitemcheckbox', 'menuitemradio', 'option',
])
// <input> types that Space activates rather than typing into.
const SPACE_ACTIVATED_INPUTS = new Set(['checkbox', 'radio', 'button', 'submit', 'reset', 'image'])
const tagOf = el => (el && typeof el.tagName === 'string' ? el.tagName.toUpperCase() : '')

/** Space on this element fires a click (a button, summary, toggle input or
 *  element with an activating role), so the browser does not scroll. A link
 *  is deliberately excluded: Space (and Shift+Space) scrolls past it. */
export function activatesOnSpace(el) {
  const tag = tagOf(el)
  if (tag === 'BUTTON' || tag === 'SUMMARY') return true
  if (tag === 'INPUT') return SPACE_ACTIVATED_INPUTS.has((el.type || '').toLowerCase())
  const role = (el && (el.getAttribute?.('role') ?? el.role)) || ''
  return typeof role === 'string' && SPACE_ACTIVATED_ROLES.has(role.toLowerCase())
}

/** A key on this element edits text (a text field or contenteditable), so it
 *  neither scrolls the reader nor activates a control. */
export function editsText(el) {
  const tag = tagOf(el)
  if (tag === 'TEXTAREA') return true
  if (tag === 'INPUT') return !SPACE_ACTIVATED_INPUTS.has((el.type || '').toLowerCase())
    && !['range', 'color', 'file', 'hidden'].includes((el.type || '').toLowerCase())
  return !!(el && el.isContentEditable)
}

// Shown, with no previous frame to measure motion from.
export const FOOT_REVEAL_SHOWN = Object.freeze({
  offset: 0, height: 0, opened: false, scrollTop: null, scrollHeight: null, mode: undefined,
})

/** The reader's own motion between two frames, positive toward the bottom.
 *  When the content height also changed, the controller may have compensated
 *  scrollTop for rows added or removed above; take whichever reading moves
 *  less, so layout never inflates the motion. */
export function readerScrollMotion(prev, next) {
  if (prev.scrollTop == null) return 0
  const moved = next.scrollTop - prev.scrollTop
  const grown = next.scrollHeight - prev.scrollHeight
  if (!grown) return moved
  const compensated = moved - grown
  return Math.abs(compensated) < Math.abs(moved) ? compensated : moved
}

/** One frame of the hide offset.
 *  `frame`: { scrollTop, scrollHeight, clientHeight, height, opened, mode,
 *  readerScrolled, reducedMotion }; `opened` says that `height` includes
 *  something the reader opened. Returns the next state; its `offset` is
 *  in [0, frame.height]. */
export function footRevealStep(state, frame) {
  const height = Math.max(0, Number(frame.height) || 0)
  const opened = !!frame.opened
  // The rows changed height (a helper came or left): keep how hidden they are.
  // Something the reader opened came or went: keep the rows where they were.
  // Rows out of sight take the new height itself: a share could round to just short of it, which reads as partly sunk.
  const gone = state.height > 0 && state.offset >= state.height
  const keepsPlace = opened || state.opened || !state.height
  let offset = gone ? height : keepsPlace ? state.offset : state.offset * (height / state.height)
  const distance = frame.scrollHeight - frame.clientHeight - frame.scrollTop
  const enteredLiveEnd = frame.mode !== state.mode && LIVE_END_MODES.has(frame.mode)
  if (!height || distance <= FOOT_REVEAL_BOTTOM_PX || enteredLiveEnd) {
    offset = 0
  } else if (frame.readerScrolled) {
    const motion = readerScrollMotion(state, frame)
    if (frame.reducedMotion) {
      if (motion < 0) offset = height
      else if (motion > 0) offset = 0
    } else {
      offset -= motion
    }
  }
  return {
    offset: Math.min(height, Math.max(0, offset)),
    height,
    opened,
    scrollTop: frame.scrollTop,
    scrollHeight: frame.scrollHeight,
    mode: frame.mode,
  }
}

export function footRevealFraction({ offset, height }) {
  return height > 0 ? offset / height : 0
}

const round = value => Math.round(value * 1000) / 1000

function applyReveal(foot, layer, state, rowsTravel = 0) {
  const fraction = footRevealFraction(state)
  foot.style.setProperty('--foot-hide', `${round(state.offset)}px`)
  foot.style.setProperty('--foot-hide-fraction', String(round(fraction)))
  const hidden = state.offset > 0 && rowsTravel - state.offset <= FOOT_COVERED_PX
  if (layer.inert !== hidden) layer.inert = hidden
  if (hidden) layer.setAttribute('data-hidden', '')
  else layer.removeAttribute('data-hidden')
}

// The rows' own height and the gap below them: sunk by this much, they are behind what is below.
function rowsTravelOf(layer) {
  return layer.offsetHeight + (Number.parseFloat(window.getComputedStyle?.(layer)?.marginBottom) || 0)
}

// Travel reaches the view bottom, including the composer and safe-area gap.
// Floating navigation retains its shorter path above the composer.
export function layerTravel(layer, foot) {
  if (!layer.offsetHeight) return 0
  const rowsTravel = rowsTravelOf(layer)
  foot.style.setProperty('--foot-rows-travel', `${rowsTravel}px`)
  // offsetTop is layout-only: unlike a bounding rect it excludes our transform.
  const safeBottom = Number.parseFloat(window.getComputedStyle?.(foot)?.bottom) || 0
  return Math.max(rowsTravel, foot.offsetHeight - layer.offsetTop + safeBottom)
}

/** Drive the foot's hide offset from the reader's scrolling of `scrollRef`
 *  while `active`. Writes the variables on `footRef`, inert on `layerRef`. */
export default function useFootReveal(scrollRef, footRef, layerRef, active) {
  useLayoutEffect(() => {
    const foot = footRef.current
    const layer = layerRef.current
    if (!foot || !layer) return undefined
    const scroller = active ? scrollRef.current : null
    if (!scroller) {
      applyReveal(foot, layer, FOOT_REVEAL_SHOWN)
      return undefined
    }
    const motion = typeof window.matchMedia === 'function' ? window.matchMedia(REDUCED_MOTION_QUERY) : null
    const now = () => (typeof performance !== 'undefined' ? performance.now() : Date.now())
    let readerUntil = 0
    let touches = 0
    let dragged = false
    let pressing = false
    let readerScrolled = false
    // Read together, so no frame pairs one with the other's older value.
    const measure = () => ({ height: layerTravel(layer, foot), rowsTravel: rowsTravelOf(layer), opened: !!foot.querySelector?.(FOOT_OPENED) })
    let size = measure()
    let state = FOOT_REVEAL_SHOWN
    let frame = 0
    const update = () => {
      frame = 0
      state = footRevealStep(state, {
        scrollTop: scroller.scrollTop,
        scrollHeight: scroller.scrollHeight,
        clientHeight: scroller.clientHeight,
        ...size,
        mode: scroller.dataset?.scrollMode,
        readerScrolled,
        reducedMotion: !!motion?.matches,
      })
      readerScrolled = false
      applyReveal(foot, layer, state, size.rowsTravel)
    }
    const schedule = () => {
      if (!frame) frame = window.requestAnimationFrame(update)
    }
    const noteInput = () => { readerUntil = now() + READER_SCROLL_WINDOW_MS }
    const cancelInput = () => { readerUntil = 0; readerScrolled = false }
    // Contact counts only after the finger moves; after the lift, its
    // momentum keeps counting. A tap closes even an earlier scroll window:
    // what it activates may repair the scroll position next.
    const noteTouch = (event) => {
      touches = event.touches ? event.touches.length : 0
      if (event.type === 'touchstart') {
        dragged = false
        cancelInput()
      }
      else if (event.type === 'touchmove') dragged = true
      if (dragged) noteInput()
    }
    // A field or contenteditable owns its keys first: a navigation key (an
    // arrow, Home/End, Page) moves the caret and Space/Enter types, so none
    // scroll the transcript or activate a control — leave any gesture window
    // as it is. Outside an editor the scroll keys scroll the transcript. For
    // Space and Enter it then depends on focus: a control fires a click and
    // the browser does not scroll (cancel the window, as a position repair
    // may follow); otherwise Space (and Shift+Space) scrolls the reader, e.g.
    // on a focused link or the scroller itself. Enter never scrolls.
    const noteKey = (event) => {
      if (editsText(event.target)) return
      if (SCROLL_KEYS.has(event.key)) { noteInput(); return }
      if (event.key !== ' ' && event.key !== 'Enter') return
      if (event.key === 'Enter' || activatesOnSpace(event.target)) cancelInput()
      else noteInput()
    }
    // A mouse drag on the scrollbar, which targets the scroller itself; a
    // click on content inside it is not scrolling. Touch contact is tracked
    // by touch events.
    const notePress = (event) => {
      if (event.target !== scroller) {
        cancelInput()
        return
      }
      if (event.pointerType !== 'mouse') return
      pressing = true
      noteInput()
    }
    const noteRelease = () => {
      if (!pressing) return
      pressing = false
      noteInput()
    }
    // Assistive technology activates a transcript control (a command-group
    // disclosure) by dispatching a click with no preceding pointerdown or
    // keydown; such a synthetic click carries detail 0. A real click already
    // closed the window on pointerdown and keyboard activation on keydown, so
    // only this path is left: close the recent gesture window so the position
    // repair that keeps the activated header still is not read as the reader
    // scrolling. A click on the scroller itself is not a control activation.
    const noteClick = (event) => {
      if (event.detail !== 0 || event.target === scroller) return
      cancelInput()
    }
    const onScroll = () => {
      const t = now()
      if ((touches > 0 && dragged) || pressing || t < readerUntil) {
        readerScrolled = true
        readerUntil = t + READER_SCROLL_WINDOW_MS
      }
      schedule()
    }
    update()
    const passive = { passive: true }
    scroller.addEventListener('scroll', onScroll, passive)
    scroller.addEventListener('wheel', noteInput, passive)
    scroller.addEventListener('keydown', noteKey, passive)
    for (const type of ['touchstart', 'touchmove', 'touchend', 'touchcancel']) scroller.addEventListener(type, noteTouch, passive)
    scroller.addEventListener('pointerdown', notePress, passive)
    scroller.addEventListener('click', noteClick, passive)
    window.addEventListener('pointerup', noteRelease, passive)
    window.addEventListener('pointercancel', noteRelease, passive)
    motion?.addEventListener?.('change', schedule)
    // Content growth or a resized foot changes the distance without a scroll
    // event; composer growth also changes how far the rows travel. The
    // observer runs after layout and before paint, so the offset is applied
    // here rather than next frame, which painted a new composer line's worth
    // of hidden rows above the view bottom first. The offset is a transform:
    // it resizes nothing, so it cannot re-trigger the observer.
    const resize = typeof ResizeObserver === 'function'
      ? new ResizeObserver(() => {
        size = measure()
        if (frame) window.cancelAnimationFrame(frame)
        update()
      })
      : null
    if (resize) {
      resize.observe(scroller)
      resize.observe(foot, { box: 'border-box' })
      resize.observe(layer, { box: 'border-box' })
      for (const child of scroller.children) resize.observe(child, { box: 'border-box' })
    }
    const modes = typeof MutationObserver === 'function' ? new MutationObserver(schedule) : null
    modes?.observe(scroller, { attributes: true, attributeFilter: ['data-scroll-mode'] })
    return () => {
      scroller.removeEventListener('scroll', onScroll)
      scroller.removeEventListener('wheel', noteInput)
      scroller.removeEventListener('keydown', noteKey)
      for (const type of ['touchstart', 'touchmove', 'touchend', 'touchcancel']) scroller.removeEventListener(type, noteTouch)
      scroller.removeEventListener('pointerdown', notePress)
      scroller.removeEventListener('click', noteClick)
      window.removeEventListener('pointerup', noteRelease)
      window.removeEventListener('pointercancel', noteRelease)
      motion?.removeEventListener?.('change', schedule)
      resize?.disconnect()
      modes?.disconnect()
      if (frame) window.cancelAnimationFrame(frame)
      applyReveal(foot, layer, FOOT_REVEAL_SHOWN)
    }
  }, [scrollRef, footRef, layerRef, active])
}
