/* The shell's sheet over an app for one open request of another chat
   (`chat.owner-requests.answer`, lib/ownerRequestAnswer.js): that chat's own
   card (OwnerRequestsPanel) for that one request, submitted through the
   chat's answer route with the owner's own session, exactly as in the chat.
   The app supplied only ids and an option label; every word here is the
   chat's or the shell's. The sheet ends once, through `onFinish(outcome)`. */
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { api, jsonOrThrow } from '../../api/client.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { fileExportInk } from '../../lib/appFileExport.js'
import { ANSWERED, DISMISSED, REFUSED, STALE, ownerRequestOffer } from '../../lib/ownerRequestAnswer.js'
import OwnerRequestsPanel from '../ChatView/OwnerRequestsPanel.jsx'
import useKeyAnswerGuard, { earlyAnswerHint } from '../SettingsView/useKeyAnswerGuard.js'

export default function OwnerRequestAnswerSheet({ appName, themeColor, offer, onFinish }) {
  const { chatId, chatTitle, stale, suggested } = offer
  // The request as the chat shows it now: re-read when the server refuses an
  // answer because it changed.
  const [request, setRequest] = useState(offer.request)
  const [answered, setAnswered] = useState(false)
  const refusedRef = useRef(false)
  const closeRef = useRef(null)
  const titleId = useId()
  const finishRef = useRef(onFinish)
  finishRef.current = onFinish
  // Submit wakes only once the card has been seen still for a moment, as on
  // the shell's other sheets over an app, so a sheet raised under a finger
  // cannot take that finger's next tap as an answer.
  const guard = useKeyAnswerGuard({ enabled: true })
  const dismiss = useCallback(() => finishRef.current(refusedRef.current ? REFUSED : DISMISSED), [])
  useDialogFocus({ containerRef: guard.cardProps.ref, initialFocusRef: closeRef, onClose: dismiss })

  // After the panel has stored that this answer was sent (its drafts effect
  // runs before this parent's), so the chat never offers the sent text again.
  useEffect(() => { if (answered) finishRef.current(ANSWERED) }, [answered])

  const reread = useCallback(async () => {
    try {
      const chat = await jsonOrThrow(await api.chats.detail(chatId, { limit: 1, compact: true }), 'Chat read failed')
      const now = ownerRequestOffer(chat, { requestId: offer.request.id })
      if (now.request) setRequest(now.request)
      else finishRef.current(STALE)
    } catch (error) {
      // Gone, or no longer the owner's to read: nothing left to answer here.
      if ([403, 404].includes(Number(error?.status))) finishRef.current(STALE)
    }
  }, [chatId, offer.request.id])

  const submitAnswers = useCallback(async body => {
    try {
      return await jsonOrThrow(await api.chats.ownerAnswers(chatId, body), 'Answers failed')
    } catch (error) {
      if (Number(error?.status) === 403) refusedRef.current = true
      if (error?.code === 'request_changed') void reread()
      throw error
    }
  }, [chatId, reread])

  const holdEarlySubmit = event => {
    if (!event.target?.closest?.('.qcard__submit') || guard.counts(event)) return
    event.preventDefault()
    event.stopPropagation()
  }

  return (
    <div className="canvas-confirm canvas-owner-answer" role="dialog" aria-modal="true"
      aria-labelledby={titleId} tabIndex={-1} {...guard.cardProps} onClickCapture={holdEarlySubmit}>
      <div className="canvas-owner-answer__card" style={themeColor ? {
        '--confirm-accent': themeColor,
        '--confirm-ink': fileExportInk(themeColor),
      } : undefined}>
        <div className="canvas-confirm__eyebrow">Waiting in a chat</div>
        <h2 id={titleId}>{chatTitle || 'Untitled chat'}</h2>
        <p className="canvas-owner-answer__source">
          Opened from {appName || 'an app'}. Your answer goes to this chat’s agent.
        </p>
        {stale && (
          <p className="canvas-owner-confirm__notice" role="status">
            This changed since {appName || 'the app'} showed it. Read it again before you answer.
          </p>
        )}
        <ul className="canvas-owner-answer__list">
          <OwnerRequestsPanel chatId={chatId} requests={[request]}
            onSubmitAnswers={submitAnswers} onSubmitAccepted={() => setAnswered(true)}
            suggestion={suggested && request.revision === offer.request.revision
              ? { requestId: request.id, label: suggested, by: appName } : null} />
        </ul>
        {guard.early !== null && <p className="canvas-owner-confirm__notice" role="status">{earlyAnswerHint()}</p>}
        <div className="canvas-confirm__actions">
          <button type="button" ref={closeRef} onClick={dismiss}>Close</button>
        </div>
      </div>
    </div>
  )
}
