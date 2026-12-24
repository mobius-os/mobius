/* Draw a focus ring only where keyboard navigation put the focus.
 *
 * The browser's own :focus-visible also matches when code moves focus (a menu
 * closing, a view returning), when the window is left and re-entered, and when
 * any key is pressed after a click. Those rings look random, so every focus
 * that navigation did not cause is marked `data-quiet-focus`, and CSS draws no
 * ring on it. Focus itself and tab order never change.
 *
 * Self-contained: app-frame.html embeds this function's exact source for the
 * document each mini-app runs in (focusRings.test.js keeps the copies equal). */
export function installFocusRings() {
  const QUIET = 'data-quiet-focus'
  // Typing surfaces always show where the text goes.
  const fields = 'textarea, [role=textbox], input:not([type=checkbox], [type=radio], [type=file], [type=range], [type=button], [type=submit])'
  // Arrow keys belong to these widgets. On a plain button they only scroll.
  const widgets = '[role=tablist], [role=menu], [role=menubar], [role=listbox], [role=radiogroup], [role=toolbar], [role=tree], [role=grid], [role=separator], [role=slider]'
  const steps = ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Home', 'End']
  let navigating = false // Tab (or operating a control by key) since the last pointer press
  let stepping = false // an arrow, Home or End is down: focus it moves is navigation
  let kept = null // focused when the window was left, and still focused on return

  const reveal = target => {
    navigating = true
    target.removeAttribute?.(QUIET)
  }

  document.addEventListener('focusin', ({ target }) => {
    if (target === kept) return
    kept = null
    if (stepping) navigating = true
    if (target.isContentEditable || target.matches(fields)) return
    target.toggleAttribute(QUIET, !navigating)
  }, true)
  document.addEventListener('focusout', ({ target }) => {
    // Leaving the window blurs the control but leaves it the active element.
    kept = document.activeElement === target ? target : null
    if (!kept) target.removeAttribute(QUIET)
  }, true)
  document.addEventListener('pointerdown', () => { navigating = stepping = false }, true)

  document.addEventListener('keydown', event => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return
    const { key, target } = event
    if (steps.includes(key)) {
      stepping = true
      if (target.closest?.(widgets)) reveal(target)
    } else if (key === 'Tab') reveal(target)
    else if ((key === 'Enter' || key === ' ') && target.hasAttribute?.(QUIET)) reveal(target)
  }, true)
  document.addEventListener('keyup', ({ key, target }) => {
    if (steps.includes(key)) stepping = false
    // Tab from another document (an app frame, the address bar) is pressed
    // there and released here. Alt+Tab returns to the kept control instead.
    if (key === 'Tab' && target !== kept && target.hasAttribute?.(QUIET)) reveal(target)
  }, true)
  window.addEventListener('blur', () => { stepping = false })
}
