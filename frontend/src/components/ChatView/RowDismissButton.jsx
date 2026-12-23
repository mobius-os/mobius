/* The compact × that ends a foot row (the Goal, a wait, a queued message). It
   rests as a small glyph in a 32px hit area; `className` and `iconSize` match
   it to other buttons beside it, whose styles then own `[data-armed]`. The first tap arms it: the same footprint shows ✓
   (Confirm), a second tap within TWO_TAP_WINDOW_MS acts, and otherwise it goes
   back to × by itself. While the action runs it says so ("Stopping…"). A
   screen reader hears the arming through a polite status beside the button,
   since a focused button's changed label is often not re-read. */
import { Check, X } from '@openai/apps-sdk-ui/components/Icon'
import useTwoTapConfirm from './hooks/useTwoTapConfirm.js'

// Keep composer focus (and the soft keyboard) put when tapping a foot row.
const keepComposerFocus = event => event.preventDefault()

export function RowDismissButton({
  label, confirmLabel, pendingText, onConfirm, resetKey, disabled = false, busy = false,
  className, iconSize = 12,
}) {
  const { armed, tap, onFocus, onBlur } = useTwoTapConfirm(onConfirm, { resetKey, disabled: disabled || busy })
  const pending = busy && pendingText
  const accessibleLabel = armed ? confirmLabel : pending ? pendingText : label
  return (
    <>
      <button
        type="button"
        className={className || `chat__row-dismiss${armed ? ' chat__row-dismiss--armed' : ''}`}
        data-armed={armed || undefined}
        disabled={disabled || busy}
        aria-busy={busy || undefined}
        aria-label={accessibleLabel}
        title={accessibleLabel}
        onPointerDown={keepComposerFocus}
        // Each repeat of a held Enter would click again, arming and then
        // confirming; cancelling a repeat's default cancels its click.
        onKeyDown={e => { if (e.repeat && e.key === 'Enter') e.preventDefault() }}
        onClick={tap}
        onFocus={onFocus}
        onBlur={onBlur}
      >
        {armed
          ? <Check width={iconSize} height={iconSize} aria-hidden="true" />
          : pending
            ? <span className="chat__row-dismiss-text">{pendingText}</span>
            : <X width={iconSize} height={iconSize} aria-hidden="true" />}
      </button>
      <span className="chat__sr-only" role="status" aria-live="polite">
        {armed ? 'Press again to confirm.' : ''}
      </span>
    </>
  )
}
