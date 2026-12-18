/* Möbius's own confirmation: a small card over the page that asks one question
   and answers it with Cancel or the action, optionally showing what the action
   would do (`details`). It replaces the browser's confirm box, so a
   confirmation looks like the rest of Möbius. Call it through `confirmDialog`
   (lib/confirmDialog.js); this file only draws it. */
import { useId, useRef } from 'react'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import Button from './Button.jsx'
import './ConfirmDialog.css'

export default function ConfirmDialog({ title, message, details, confirmLabel = 'Confirm', cancelLabel = 'Cancel', tone, onAnswer }) {
  const cardRef = useRef(null)
  const cancelRef = useRef(null)
  const titleId = useId()
  const messageId = useId()
  useDialogFocus({ containerRef: cardRef, initialFocusRef: cancelRef, onClose: () => onAnswer(false) })
  return (
    <div className="confirm-dialog__overlay" onPointerDown={event => { if (event.target === event.currentTarget) onAnswer(false) }}>
      <div ref={cardRef} className={`confirm-dialog${details ? ' confirm-dialog--details' : ''}`} role="alertdialog" aria-modal="true"
        aria-labelledby={titleId} aria-describedby={message ? messageId : undefined} tabIndex={-1}>
        {/* The question scrolls inside a card no taller than the screen, so a
            long one (a deep folder path) is read from its start while the
            answers stay in view. */}
        <div className="confirm-dialog__body">
          <h2 id={titleId} className="confirm-dialog__title">{title}</h2>
          {message && <p id={messageId} className="confirm-dialog__message">{message}</p>}
        </div>
        {details && <div className="confirm-dialog__details">{details}</div>}
        <div className="confirm-dialog__actions">
          <Button ref={cancelRef} variant="outline" className="confirm-dialog__button" onClick={() => onAnswer(false)}>{cancelLabel}</Button>
          <Button color={tone === 'danger' ? 'danger' : undefined} className="confirm-dialog__button"
            onClick={() => onAnswer(true)}>{confirmLabel}</Button>
        </div>
      </div>
    </div>
  )
}
