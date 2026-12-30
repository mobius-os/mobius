/* Möbius's own confirmation: a small card over the page that asks one question
   and answers it with Cancel or the action (or one of several, `choices`),
   optionally listing in plain words what the action allows (`points`) or
   showing what it would do (`details`). It replaces the browser's confirm box,
   so a confirmation looks like the rest of Möbius. Call it through
   `confirmDialog` or `chooseDialog` (lib/confirmDialog.js), or, for a question
   that belongs to one pane, through `usePaneConfirm` (SettingsView), which
   passes the pane's `layer` from useOverlayHost; this file only draws it.
   Cancel answers undefined. */
import { useId, useLayoutEffect, useRef, useState } from 'react'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import Button from './Button.jsx'
import './ConfirmDialog.css'

/* A part of the card that overflows (a long question, long details) becomes a
   tab stop, so a keyboard can reach it inside the dialog's focus trap and
   scroll it with the arrow keys, Page Down or End. One that fits stays out of
   the tab order, so a short question still tabs between its two answers.
   It measures after every render and whenever the area or its content
   resizes (a rotated phone, a late font). */
function useKeyboardScrollStop() {
  const ref = useRef(null)
  const [overflows, setOverflows] = useState(false)
  useLayoutEffect(() => {
    const area = ref.current
    if (!area) return undefined
    const measure = () => setOverflows(area.scrollHeight > area.clientHeight + 1)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(area)
    for (const child of area.children) observer.observe(child)
    return () => observer.disconnect()
  })
  return { ref, tabIndex: overflows ? 0 : undefined }
}

export default function ConfirmDialog({ title, message, points, details, confirmLabel = 'Confirm', cancelLabel = 'Cancel', tone, choices, layer = null, onAnswer }) {
  const actions = choices || [{ value: true, label: confirmLabel, tone }]
  const cardRef = useRef(null)
  const cancelRef = useRef(null)
  const titleId = useId()
  const messageId = useId()
  const bodyScroll = useKeyboardScrollStop()
  const detailsScroll = useKeyboardScrollStop()
  useDialogFocus({ containerRef: cardRef, initialFocusRef: cancelRef, onClose: () => onAnswer(undefined), ...layer?.focus })
  return (
    // A press here is the question's alone: what opened it (the notification
    // tray, say) must not take it as a press outside itself and close.
    <div className={`confirm-dialog__overlay${layer ? ` ${layer.layerClass}` : ''}`} onPointerDown={event => {
      event.stopPropagation()
      if (event.target === event.currentTarget) onAnswer(undefined)
    }}>
      <div ref={cardRef} className={`confirm-dialog${details ? ' confirm-dialog--details' : ''}`} role="alertdialog" aria-modal="true"
        aria-labelledby={titleId} aria-describedby={message || points?.length ? messageId : undefined} tabIndex={-1}>
        {/* The question scrolls inside a card no taller than the screen, so a
            long one (a deep folder path) is read from its start while the
            answers stay in view. */}
        <div {...bodyScroll} className="confirm-dialog__body">
          <h2 id={titleId} className="confirm-dialog__title">{title}</h2>
          {message && <p id={messageId} className="confirm-dialog__message">{message}</p>}
          {points?.length > 0 && <ul id={message ? undefined : messageId} className="confirm-dialog__points">{points.map(point => <li key={point}>{point}</li>)}</ul>}
        </div>
        {details && <div {...detailsScroll} className="confirm-dialog__details">{details}</div>}
        <div className="confirm-dialog__actions">
          <Button ref={cancelRef} variant="outline" className="confirm-dialog__button" onClick={() => onAnswer(undefined)}>{cancelLabel}</Button>
          {actions.map((action, index) => (
            <Button key={index} variant={index < actions.length - 1 ? 'outline' : undefined}
              color={action.tone === 'danger' ? 'danger' : undefined} className="confirm-dialog__button"
              onClick={() => onAnswer(action.value)}>{action.label}</Button>
          ))}
        </div>
      </div>
    </div>
  )
}
