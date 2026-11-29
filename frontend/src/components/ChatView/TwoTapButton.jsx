/* The one button for actions that end something (clear a Goal, stop a wait):
   the first tap arms it and shows its `armed` face; a second tap within
   TWO_TAP_WINDOW_MS acts; otherwise it returns to its resting face. A screen
   reader hears the arming through a polite status beside the button, since a
   focused button's changed label is often not re-read. */
import { Check, X } from '@openai/apps-sdk-ui/components/Icon'
import useTwoTapConfirm from './hooks/useTwoTapConfirm.js'

export default function TwoTapButton({
  onConfirm, resetKey, label, confirmLabel, armed: armedFace, children,
  className, armedClassName, disabled = false, busy = false, onPointerDown,
}) {
  const { armed: showArmed, tap, onFocus, onBlur } = useTwoTapConfirm(onConfirm, { resetKey, disabled })
  const accessibleLabel = showArmed ? confirmLabel : label
  return (
    <>
      <button
        type="button"
        className={`${className}${showArmed && armedClassName ? ` ${armedClassName}` : ''}`}
        data-armed={showArmed || undefined}
        disabled={disabled}
        aria-busy={busy || undefined}
        aria-label={accessibleLabel}
        title={accessibleLabel}
        onPointerDown={onPointerDown}
        onClick={tap}
        onFocus={onFocus}
        onBlur={onBlur}
      >
        {showArmed ? armedFace : children}
      </button>
      <span className="chat__sr-only" role="status" aria-live="polite">
        {showArmed ? 'Press again to confirm.' : ''}
      </span>
    </>
  )
}

// Keep composer focus (and the soft keyboard) put when tapping a foot row.
const keepComposerFocus = event => event.preventDefault()

/* The compact × that ends a foot row (the Goal, a wait). It rests as a small
   glyph in a 32px hit area; armed, the same footprint shows ✓ (Confirm) and
   goes back to × by itself if the second tap does not come. While the action
   runs it says so ("Stopping…"). */
export function RowDismissButton({
  label, confirmLabel, pendingText, onConfirm, resetKey, disabled = false, busy = false,
}) {
  return (
    <TwoTapButton
      className="chat__row-dismiss"
      armedClassName="chat__row-dismiss--armed"
      label={busy && pendingText ? pendingText : label}
      confirmLabel={confirmLabel}
      armed={<Check width={12} height={12} aria-hidden="true" />}
      onConfirm={onConfirm}
      resetKey={resetKey}
      disabled={disabled || busy}
      busy={busy}
      onPointerDown={keepComposerFocus}
    >
      {busy && pendingText
        ? <span className="chat__row-dismiss-text">{pendingText}</span>
        : <X width={12} height={12} aria-hidden="true" />}
    </TwoTapButton>
  )
}
