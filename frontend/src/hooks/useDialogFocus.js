import { useEffect, useRef } from 'react'

const FOCUSABLE = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  'summary',
  'iframe:not([tabindex="-1"])',
  '[tabindex]:not([tabindex="-1"])',
].join(',')

let bodyScrollLockCount = 0
let bodyOverflowBeforeLock = ''
const dialogStack = []

export function dialogFocusableElements(container) {
  return [...container.querySelectorAll(FOCUSABLE)]
    .filter(element => !element.hidden && element.getClientRects().length > 0)
}

/**
 * Find the branches that must be out of reach for a dialog with a local modality
 * boundary. The boundary itself stays live so sibling panes outside it are
 * never reached by the global modal contract.
 */
export function dialogSiblingElements(container, boundary = null) {
  const siblings = []
  const seen = new Set()
  const body = typeof document !== 'undefined' ? document.body : null
  let branch = container
  while (branch?.parentElement) {
    const parent = branch.parentElement
    for (const element of parent.children) {
      // Where a confirmation will be drawn over this dialog (lib/confirmDialog
      // keeps its host between questions). Empty, it has nothing to block;
      // blocked, the next question asked from here could not be answered.
      if (element.matches?.('.confirm-dialog__host:empty')) continue
      if (element !== branch && !seen.has(element)) {
        seen.add(element)
        siblings.push(element)
      }
    }
    if (parent === boundary || (body && parent === body)) break
    branch = parent
  }
  return siblings
}

// Nested dialogs can both make the same element inert. Each element is counted and gets its original
// state back only when the last dialog holding it lets go, whichever closes first.
//
// A held element keeps its own owner: a shell view's `inert` prop still follows whether that view is
// shown. If the element is no longer inert when a hold is taken or released, the owner rewrote it
// while it was held, and that newer value is what it returns to. Restoring the value seen when the
// first hold began would re-lock a view that became visible meanwhile, leaving it painted but deaf
// to every click.
const inertHolds = new WeakMap()

function adoptOwnerWrite(element, hold) {
  if (element.inert !== true) hold.original = element.inert
}

export function holdInert(element) {
  const hold = inertHolds.get(element)
  if (hold) {
    adoptOwnerWrite(element, hold)
    hold.count += 1
  } else {
    inertHolds.set(element, { count: 1, original: element.inert })
  }
  element.inert = true
}

export function releaseInert(element) {
  const hold = inertHolds.get(element)
  if (!hold) return
  adoptOwnerWrite(element, hold)
  hold.count -= 1
  if (hold.count > 0) {
    element.inert = true
    return
  }
  inertHolds.delete(element)
  element.inert = hold.original
}

// `aria-hidden` while a dialog covers the element. React sets it on some of the same elements and may
// rewrite it meanwhile (Back closes the drawer under a sheet), even to the value it already has. The
// dialog's stays until the last one lets go; the element then returns to what its owner wrote last.
const hiddenHolds = new WeakMap()

function hideFromScreenReaders(element) {
  const held = hiddenHolds.get(element)
  if (held) {
    held.count += 1
    return
  }
  const hold = { count: 1 }
  const cover = () => {
    hold.original = element.getAttribute('aria-hidden')
    element.setAttribute('aria-hidden', 'true')
    hold.ownerWrites.takeRecords()
  }
  hold.ownerWrites = new MutationObserver(cover)
  cover()
  hold.ownerWrites.observe(element, { attributeFilter: ['aria-hidden'] })
  hiddenHolds.set(element, hold)
}

function showToScreenReaders(element) {
  const hold = hiddenHolds.get(element)
  hold.count -= 1
  if (hold.count > 0) return
  hiddenHolds.delete(element)
  const rewritten = hold.ownerWrites.takeRecords().length > 0
  hold.ownerWrites.disconnect()
  if (rewritten) return
  if (hold.original === null) element.removeAttribute('aria-hidden')
  else element.setAttribute('aria-hidden', hold.original)
}

const returnFocus = ({ target, relatedTarget }) => {
  if (relatedTarget?.isConnected) relatedTarget.focus({ preventScroll: true })
  else target.blur()
}

// Keys that leave the dialog without a focus event: Tab, Select all, and the
// browser's find, which looks through everything not inert.
const reachesBehind = ({ key, ctrlKey, metaKey }) => (
  key === 'Tab' || key === 'F3' || ((ctrlKey || metaKey) && /^[afg]$/i.test(key)))

/** The keyboard half of `inert`, paid for only by someone who uses it: see useKeyboardBarrier. */
export function raiseKeyboardBarrier(blockedElements, takeFocusBack = returnFocus) {
  let held = null
  const hold = () => {
    if (held) return
    held = blockedElements().filter(Boolean)
    held.forEach(holdInert)
  }
  const onKeyDown = event => { if (reachesBehind(event)) hold() }
  // A selection could otherwise be extended, or "Select all" run, into what is behind.
  const onSelection = () => { if (window.getSelection()?.isCollapsed === false) hold() }
  const onFocusIn = event => {
    if (blockedElements().some(element => element?.contains(event.target))) takeFocusBack(event)
  }
  window.addEventListener('keydown', onKeyDown, true)
  document.addEventListener('selectionchange', onSelection)
  window.addEventListener('focusin', onFocusIn)
  return () => {
    window.removeEventListener('keydown', onKeyDown, true)
    document.removeEventListener('selectionchange', onSelection)
    window.removeEventListener('focusin', onFocusIn)
    held?.forEach(releaseInert)
  }
}

/* Whether something drawn over this element takes every touch meant for it, by
   asking the browser at nine points of its visible area. When in doubt (nothing
   of it is visible, or another dialog already holds it inert, which hides it from
   this question), it counts as in reach. So does a layer that lets touches through,
   which the browser never reports although its controls may lie over the dialog. */
function isCovered(element) {
  if (inertHolds.has(element) || !document.elementFromPoint) return false
  if (window.getComputedStyle(element).pointerEvents === 'none') return false
  const { left, top, right, bottom } = element.getBoundingClientRect()
  const x = [Math.max(left, 0) + 1, Math.min(right, window.innerWidth) - 1]
  const y = [Math.max(top, 0) + 1, Math.min(bottom, window.innerHeight) - 1]
  if (!(x[0] <= x[1] && y[0] <= y[1])) return false
  return [x[0], (x[0] + x[1]) / 2, x[1]].every(px => (
    [y[0], (y[0] + y[1]) / 2, y[1]].every(py => !element.contains(document.elementFromPoint(px, py)))
  ))
}

/* Take everything behind a dialog out of reach; returns how to give it back.

   `inert` does that in one step, but every element below inherits it, so on a
   chat it restyles every message as the dialog opens and again as it closes. A
   part the dialog covers cannot be touched anyway: take the focus out of it, hide
   it from screen readers, keep its app frames still, and leave the keyboard to the
   barrier. That costs the same however long the chat is. A part still in reach
   (the header above a dialog in one pane, the pane beside it, a control drawn
   over every dialog) becomes inert. This is settled once, as the dialog opens, so
   a dialog that covers a surface keeps covering it with its own backdrop. */
function blockBehind(elements) {
  const covered = elements.filter(isCovered)
  // A frame's own wrapper, so a frame the app swaps in meanwhile is still too.
  const frames = covered.flatMap(element => (element.tagName === 'IFRAME'
    ? element : [...element.querySelectorAll('iframe')].map(frame => frame.parentElement)))
  const inert = new Set([...elements.filter(element => !covered.includes(element)), ...frames])
  // A dialog with nothing to focus leaves the focus where it was.
  if (covered.some(element => element.contains(document.activeElement))) document.activeElement.blur()
  inert.forEach(holdInert)
  covered.forEach(hideFromScreenReaders)
  const lowerBarrier = covered.length ? raiseKeyboardBarrier(() => covered) : null
  return () => {
    lowerBarrier?.()
    covered.forEach(showToScreenReaders)
    inert.forEach(releaseInert)
  }
}

function lockBodyScroll() {
  if (bodyScrollLockCount === 0) {
    bodyOverflowBeforeLock = document.body.style.overflow
    document.body.style.overflow = 'hidden'
  }
  bodyScrollLockCount += 1
}

function unlockBodyScroll() {
  bodyScrollLockCount = Math.max(0, bodyScrollLockCount - 1)
  if (bodyScrollLockCount === 0) {
    document.body.style.overflow = bodyOverflowBeforeLock
  }
}

// A dialog nested inside the one holding the target still comes first.
function keyOwner(target) {
  const top = dialogStack.at(-1)
  const holder = target && dialogStack.findLast(entry => entry.container.contains(target))
  return holder && !holder.container.contains(top.container) ? holder : top
}

/**
 * Whether opening a dialog may move the keyboard focus into it. A modal always
 * does. A local modal blocks only its own surface while the panes beside it
 * stay usable, so it may appear while the owner is typing in one of them: it
 * takes focus only when focus is inside its surface or nowhere in particular.
 */
export function dialogTakesFocus({ modal, boundary, active, body }) {
  if (modal || !boundary || !active || active === body) return true
  return boundary.contains(active)
}

/**
 * Whether closing a dialog may move the keyboard focus back to where it was
 * before. A modal always does. A local modal leaves the panes beside it usable,
 * so the owner may have moved into one while it was open, whether or not it
 * took focus when it opened: it gives focus back only when focus is still
 * inside it or was lost with it, never pulling the owner out of another pane.
 */
export function dialogGivesFocusBack({ modal, boundary, container, active, body }) {
  if (modal || !boundary) return true
  return !active || active === body || container.contains(active)
}

// A normal modal blocks every branch up to body; a local one only the branches
// inside its boundary; a non-modal dialog without a boundary blocks nothing.
function blockedElements(container, modal, boundaryRef) {
  if (modal) return dialogSiblingElements(container)
  const boundary = boundaryRef?.current
  return boundary ? dialogSiblingElements(container, boundary) : []
}

/** Focus trap, Escape handling, restoration, and sibling inerting for dialogs. */
export default function useDialogFocus({
  open = true,
  containerRef,
  initialFocusRef,
  restoreFocusRef,
  shouldRestoreFocus,
  onClose,
  closeOnEscape = true,
  // Optional: return false to let an Escape press through without closing (for example while typing).
  shouldCloseOnEscape,
  modal = true,
  lockScroll = modal,
  // A local modal can block only its owning surface while leaving sibling
  // panes interactive. It deliberately does not trap focus or claim a
  // document-wide aria-modal barrier.
  inertBoundaryRef,
}) {
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose
  const closeOnEscapeRef = useRef(closeOnEscape)
  closeOnEscapeRef.current = closeOnEscape
  const shouldCloseOnEscapeRef = useRef(shouldCloseOnEscape)
  shouldCloseOnEscapeRef.current = shouldCloseOnEscape
  const inertBoundaryRefRef = useRef(inertBoundaryRef)
  inertBoundaryRefRef.current = inertBoundaryRef
  // What the open dialog currently blocks: { container, boundaryRef, release }.
  const blockedRef = useRef(null)

  useEffect(() => {
    if (!open) return undefined
    const container = containerRef.current
    if (!container) return undefined
    let active = true
    const stackEntry = { container }
    dialogStack.push(stackEntry)
    const previouslyFocused = document.activeElement
    const focusBoundary = inertBoundaryRefRef.current?.current
    const takesFocus = dialogTakesFocus({
      modal, boundary: focusBoundary, active: previouslyFocused, body: document.body,
    })
    const explicitRestoreTarget = restoreFocusRef?.current
    if (lockScroll) lockBodyScroll()

    // Modal dialogs are rendered in place rather than through a body portal.
    // A normal modal inerts sibling branches all the way to body. A local
    // modal stops at its explicit boundary, so only the owning surface is
    // blocked and sibling workspace panes remain interactive.
    const boundaryRef = inertBoundaryRefRef.current
    const blocked = { container, boundaryRef, release: null }
    blockedRef.current = blocked

    const focusInitial = () => {
      if (
        !active
        || !takesFocus
        || !container.isConnected
        || dialogStack.at(-1) !== stackEntry
      ) return
      const target = initialFocusRef?.current
        || dialogFocusableElements(container)[0]
        || container
      target?.focus?.({ preventScroll: true })
    }
    queueMicrotask(() => {
      // Focus first: a browser refuses to hide the part that holds focus.
      focusInitial()
      if (active) blocked.release ??= blockBehind(blockedElements(container, modal, boundaryRef))
    })

    function onKeyDown(event) {
      // One dialog owns each Escape and Tab: the newest one holding the key's
      // target, else the newest open one. Without this gate, nested/sibling
      // dialogs can both close or both redirect focus from one keypress. Going
      // by the target lets a dialog in one workspace pane keep its keys while
      // a newer, non-blocking dialog (a docked helper preview) is open in
      // another.
      if (keyOwner(event.target) !== stackEntry) return
      const eventIsInsideDialog = container.contains(event.target)
      if (
        event.key === 'Escape'
        && closeOnEscapeRef.current
        && (modal || eventIsInsideDialog)
        && shouldCloseOnEscapeRef.current?.(event) !== false
      ) {
        event.preventDefault()
        onCloseRef.current?.()
        return
      }
      if (event.key !== 'Tab' || !modal) return
      const focusable = dialogFocusableElements(container)
      if (focusable.length === 0) {
        event.preventDefault()
        container.focus?.()
        return
      }
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault()
        first.focus()
      }
    }

    document.addEventListener('keydown', onKeyDown, true)
    return () => {
      active = false
      document.removeEventListener('keydown', onKeyDown, true)
      const stackIndex = dialogStack.lastIndexOf(stackEntry)
      if (stackIndex !== -1) dialogStack.splice(stackIndex, 1)
      blocked.release?.()
      if (blockedRef.current === blocked) blockedRef.current = null
      if (lockScroll) unlockBodyScroll()
      if (shouldRestoreFocus?.() === false) return
      if (!dialogGivesFocusBack({
        modal, boundary: focusBoundary, container, active: document.activeElement, body: document.body,
      })) return
      if (explicitRestoreTarget) {
        explicitRestoreTarget.focus?.({ preventScroll: true })
      } else {
        previouslyFocused?.focus?.({ preventScroll: true })
      }
    }
  }, [open, containerRef, initialFocusRef, restoreFocusRef, shouldRestoreFocus, lockScroll, modal])

  // A local dialog's blocked area may change while it stays open: a helper
  // preview docks beside a wide chat and covers a narrow one. Swapping the
  // boundary only re-inerts; it never redoes focus capture and restore. A
  // branch holding a dialog opened since (a chat summary over the docked
  // preview) stays live: blocking it would freeze that dialog under this one.
  // Focus that the new block would strand moves into the dialog.
  useEffect(() => {
    const blocked = blockedRef.current
    if (!blocked || blocked.boundaryRef === inertBoundaryRef) return
    const { container } = blocked
    const newer = dialogStack.slice(dialogStack.findIndex(entry => entry.container === container) + 1)
    const next = blockedElements(container, modal, inertBoundaryRef)
      .filter(element => !newer.some(entry => element.contains(entry.container)))
    const active = document.activeElement
    const stranded = !!active && !container.contains(active) && next.some(element => element.contains(active))
    if (stranded && dialogStack.at(-1)?.container === container) {
      const target = initialFocusRef?.current || dialogFocusableElements(container)[0] || container
      target?.focus?.({ preventScroll: true })
    }
    const releasePrevious = blocked.release
    Object.assign(blocked, { boundaryRef: inertBoundaryRef, release: blockBehind(next) })
    releasePrevious?.()
  }, [modal, inertBoundaryRef, initialFocusRef])
}
