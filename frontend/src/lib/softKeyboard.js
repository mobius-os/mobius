/* Whether a phone's on-screen keyboard is up, read from the viewport.
 *
 * Focus alone does not say so. Android keeps a text field focused after the
 * keyboard is put away (Back, or the keyboard's hide key), and Möbius focuses
 * the chat box itself in some navigations without raising it. The keyboard
 * takes height instead: on iOS from the visual viewport, and on Android (whose
 * viewport meta asks for `interactive-widget=resizes-content`) from the window.
 * Each width's tallest visible height is its keyboard-free height, so the
 * keyboard is up when the view is now much shorter than that. A browser bar
 * appearing or hiding moves far less. */

// Phone keyboards take well over this; browser bars stay well under it. Larger
// than the shell's 80 px inset threshold because the tallest height seen also
// absorbs a collapsing browser bar, not only the visual-viewport inset.
export const SOFT_KEYBOARD_MIN_HEIGHT = 120

// Tallest visible height seen at each viewport width (each orientation).
const keyboardFree = new Map()

function visibleHeight(win) {
  const layout = Number(win.innerHeight) || 0
  const visual = Number(win.visualViewport?.height) || layout
  return Math.min(layout, visual)
}

function measure(win) {
  const width = Math.round(Number(win.innerWidth) || 0)
  const height = visibleHeight(win)
  if (height > (keyboardFree.get(width) || 0)) keyboardFree.set(width, height)
  return { width, height }
}

/** Whether the on-screen keyboard covers part of the view right now. */
export function softKeyboardShowing(win = globalThis.window) {
  if (!win) return false
  const { width, height } = measure(win)
  return height > 0 && (keyboardFree.get(width) || 0) - height >= SOFT_KEYBOARD_MIN_HEIGHT
}

/** A touch press on a control can act without dismissing a visible IME.
 * Callers decide whose focus to keep; this only checks that the keyboard is
 * actually up, since Android keeps a field focused after Back and holding that
 * focus would make the press reopen the keyboard. */
export function keepTypingFocus(event, win = globalThis.window) {
  if (event.pointerType !== 'mouse' && softKeyboardShowing(win)) event.preventDefault()
}

/** Let go of a field that kept focus after its keyboard was put away. A touch
 * handler that cancels the browser's own tap also cancels the focus move that
 * would do this, and Android can then reopen the keyboard for that field. */
export function releaseHiddenTypingFocus(win = globalThis.window, doc = win?.document ?? globalThis.document) {
  const active = doc?.activeElement
  const editing = active?.isContentEditable || /^(input|textarea)$/i.test(active?.tagName || '')
  if (editing && !softKeyboardShowing(win)) active.blur()
}

/** Note every height the view takes, so a keyboard-free height is known
 * before the first question is asked. Returns the unsubscribe. */
export function watchSoftKeyboard(win = globalThis.window) {
  if (typeof win?.addEventListener !== 'function') return () => {}
  // Android resizes even dvh while the keyboard animates. Publish the same
  // per-width baseline for content that must not reflow during that resize.
  // Non-touch windows should still respond normally to desktop resizing.
  const style = win.navigator?.maxTouchPoints > 0 && win.document?.documentElement?.style
  const note = () => {
    const { width } = measure(win)
    const baseline = keyboardFree.get(width)
    if (style && baseline) style.setProperty('--keyboard-free-height', `${baseline}px`)
  }
  note()
  win.addEventListener('resize', note, { passive: true })
  win.visualViewport?.addEventListener?.('resize', note, { passive: true })
  return () => {
    win.removeEventListener('resize', note)
    win.visualViewport?.removeEventListener?.('resize', note)
  }
}

watchSoftKeyboard()
