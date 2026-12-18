/** Space the on-screen keyboard takes from a bottom sheet, or 0 when none is up.
 * innerHeight and visualViewport disagree on iOS while the toolbar or home
 * indicator area animates; that gap is not a keyboard and must not lift the sheet. */
export function sheetKeyboardInset({ layoutHeight, viewportHeight, viewportTop = 0, editing }) {
  if (!editing) return 0
  return Math.max(0, layoutHeight - viewportHeight - viewportTop)
}

/** True when focus is in a field that raises a keyboard or picker. */
export function isEditingField(element) {
  return Boolean(element?.matches?.('input:not([type="checkbox"],[type="radio"],[type="button"],[type="submit"]),textarea,select,[contenteditable]'))
}
