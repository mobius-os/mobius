/* Möbius's own confirmation: a small card over the page that asks one question
   and answers it with Cancel or the action, optionally showing what the action
   would do (`details`). It replaces the browser's confirm box, so a
   confirmation looks like the rest of Möbius. Call it through `confirmDialog`
   (lib/confirmDialog.js); this file only draws it. */
import { useId, useRef } from 'react'
import useDialogFocus from '../../hooks/useDialogFocus.js'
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
        <h2 id={titleId} className="confirm-dialog__title">{title}</h2>
        {message && <p id={messageId} className="confirm-dialog__message">{message}</p>}
        {details && <div className="confirm-dialog__details">{details}</div>}
        <div className="confirm-dialog__actions">
          <button type="button" ref={cancelRef} className="confirm-dialog__button" onClick={() => onAnswer(false)}>{cancelLabel}</button>
          <button type="button" className={`confirm-dialog__button confirm-dialog__button--primary${tone === 'danger' ? ' is-danger' : ''}`}
            onClick={() => onAnswer(true)}>{confirmLabel}</button>
        </div>
      </div>
    </div>
  )
}
