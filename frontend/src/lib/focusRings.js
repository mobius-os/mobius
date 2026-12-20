/* Keep a silent focus landing silent until the user operates that control. */
export function installFocusRings() {
  // Chromium can start matching :focus-visible on the last clicked button
  // just because Shift or Escape was pressed. Remember the browser's verdict
  // at focus time instead. A new keyboard or assistive focus gets its own
  // verdict, regardless of how the previous control was reached.
  const fields = 'textarea, select, input:not([type=checkbox], [type=radio]), [role=textbox]'
  document.addEventListener('focusin', ({ target }) => {
    if (target.isContentEditable || target.matches(fields)) return
    target.toggleAttribute('data-quiet-focus', !target.matches(':focus-visible'))
  }, true)
  document.addEventListener('focusout', ({ target }) => {
    target.removeAttribute('data-quiet-focus')
  }, true)

  // Activation and navigation can operate in place (e.g. a roving tab at
  // the end of its strip). Never blur, cancel an event or change tab order.
  document.addEventListener('keydown', event => {
    if (!event.target.hasAttribute?.('data-quiet-focus')) return
    if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return
    if (['Tab', 'Enter', ' ', 'Home', 'End'].includes(event.key) || event.key.startsWith('Arrow')) {
      event.target.removeAttribute('data-quiet-focus')
    }
  }, true)
}
