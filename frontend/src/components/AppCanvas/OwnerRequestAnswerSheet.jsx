/* The shell's sheet over an app for one open request of another chat
   (`chat.owner-requests.answer`, lib/ownerRequestAnswer.js): that chat's own
   card (OwnerRequestsPanel) for that one request, submitted through the
   chat's answer route with the owner's own session, exactly as in the chat.
   The app supplied only ids and an option label; every word here is the
   chat's or the shell's. The sheet ends once, through `onFinish(outcome)`.
   It is drawn on the file-export dialog's positioned overlay, over the app
   frame its focus trap makes inert. */
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { api, jsonOrThrow } from '../../api/client.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { fileExportInk } from '../../lib/appFileExport.js'
import { ANSWERED, DISMISSED, REFUSED, STALE, ownerRequestOffer } from '../../lib/ownerRequestAnswer.js'
import { appendComposerDraft } from '../ChatView/composerDraft.js'
import { answersSavedAs, noteLostAnswers } from '../ChatView/ownerRequests.js'
import OwnerRequestsPanel from '../ChatView/OwnerRequestsPanel.jsx'
import useOwnerAnswerFiles from '../ChatView/ownerAnswerFiles.jsx'
import useKeyAnswerGuard, { earlyAnswerHint } from '../SettingsView/useKeyAnswerGuard.js'

// Where the owner's answer is: still theirs to give or withhold (OPEN), on
// its way from the moment Submit sends it until the card settles it
// (SENDING), or taken by the server (TAKEN). Only an open sheet can be
// closed: once an answer is sent, it is the owner's answer whatever they
// press while it travels, and the app hears how it ended.
const OPEN = 'open'
const SENDING = 'sending'
const TAKEN = 'taken'
// How long the read after a lost response may keep the sheet from closing.
const LOST_ANSWER_READ_MS = 15000

/**
 * `onChatDraftSaved(chatId)` tells the shell the chat's saved composer draft
 * changed, after a reply the card could not send (an option was sent
 * instead) joined it, so a copy of that chat the shell keeps open takes it.
 */
export default function OwnerRequestAnswerSheet({ appName, themeColor, offer, onFinish, onChatDraftSaved }) {
  const { chatId, chatTitle, stale, suggested } = offer
  // The request as the chat shows it now: re-read when the server refuses an
  // answer because it changed.
  const [request, setRequest] = useState(offer.request)
  const [phase, setPhaseState] = useState(OPEN)
  const phaseRef = useRef(OPEN)
  const setPhase = useCallback(next => {
    phaseRef.current = next
    setPhaseState(next)
  }, [])
  const refusedRef = useRef(false)
  const closeRef = useRef(null)
  const titleId = useId()
  const finishRef = useRef(onFinish)
  finishRef.current = onFinish
  const onChatDraftSavedRef = useRef(onChatDraftSaved)
  onChatDraftSavedRef.current = onChatDraftSaved
  // The card's paperclip opens this sheet's own chooser, as the chat's does
  // (ownerAnswerFiles.jsx). A file its entry could not take (being sent, or
  // reworded since the chooser opened) is not attached, and the sheet says so.
  const [fileRefused, setFileRefused] = useState(false)
  const chooser = useOwnerAnswerFiles({ onUnplaced: () => setFileRefused(true) })
  // Submit (its button and a reply box's Enter alike) counts only once the
  // card has been seen still for a moment, as on the shell's other sheets
  // over an app, so a sheet raised under a finger or a key cannot take that
  // finger's next tap, or a key already on its way, as an answer.
  const guard = useKeyAnswerGuard({ enabled: true })
  const dismiss = useCallback(() => {
    if (phaseRef.current !== OPEN) return
    finishRef.current(refusedRef.current ? REFUSED : DISMISSED)
  }, [])
  useDialogFocus({ containerRef: guard.cardProps.ref, initialFocusRef: closeRef, onClose: dismiss })

  // Once the card has settled the accepted answer in the chat's shared record,
  // so the chat never offers the sent text again.
  useEffect(() => { if (phase === TAKEN) finishRef.current(ANSWERED) }, [phase])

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
    setPhase(SENDING)
    try {
      // Stays SENDING until the card reports it accepted (onSubmitAccepted).
      return await jsonOrThrow(await api.chats.ownerAnswers(chatId, body), 'Answers failed')
    } catch (error) {
      const status = Number(error?.status)
      // No verdict came back, so the chat is read once, as its own block does.
      // Found saved, the answer is still the owner's to have given: the card
      // reports it accepted.
      await noteLostAnswers(error, async () => {
        const chat = await jsonOrThrow(
          await api.chats.detail(chatId, { limit: 20, compact: true, timeoutMs: LOST_ANSWER_READ_MS }), 'Chat read failed')
        return answersSavedAs(chat, body.cid).saved
      })
      if (error.answersRecorded) throw error
      setPhase(OPEN)
      // The chat itself is gone (deleted after the sheet opened): its route
      // says so before it looks at the request. Nothing is left to answer;
      // what the owner typed stays in the chat's saved answer drafts, which
      // the card keeps on a refused Submit.
      if (status === 404) finishRef.current(STALE)
      else if (status === 403) refusedRef.current = true
      else if (error?.code === 'request_changed') void reread()
      throw error
    }
  }, [chatId, reread, setPhase])

  // A reply the card could not send because an option was sent instead goes
  // where the chat's own block sends it, the chat's message box: saved as its
  // draft, and handed to a copy of the chat the shell keeps open.
  const rescueReply = useCallback(({ text, files }) => {
    void appendComposerDraft(chatId, { text, files })
      .then(() => onChatDraftSavedRef.current?.(chatId))
  }, [chatId])

  return (
    <div className="canvas-file-export canvas-owner-answer" role="dialog" aria-modal="true"
      aria-labelledby={titleId} tabIndex={-1} {...guard.cardProps}>
      {chooser.input}
      <div className="canvas-owner-answer__card" style={themeColor ? {
        '--file-export-accent': themeColor,
        '--file-export-ink': fileExportInk(themeColor),
      } : undefined}>
        <div className="canvas-file-export__eyebrow">Waiting in a chat</div>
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
          <OwnerRequestsPanel chatId={chatId} requests={[request]} onlyListed
            onSubmitAnswers={submitAnswers} onSubmitAccepted={() => setPhase(TAKEN)}
            onRescue={rescueReply} submitGate={guard.counts}
            attachControl={chooser.attachControl} attachRef={chooser.attachRef}
            attachClosedAtOnce={chooser.closedAtOnce}
            suggestion={suggested && request.revision === offer.request.revision
              ? { requestId: request.id, label: suggested, by: appName } : null} />
        </ul>
        {fileRefused && (
          <p className="canvas-owner-confirm__notice" role="status">
            The file you chose was not attached: this answer was being sent or had changed.
          </p>
        )}
        {guard.early !== null && <p className="canvas-owner-confirm__notice" role="status">{earlyAnswerHint()}</p>}
        <div className="canvas-file-export__actions">
          <button type="button" ref={closeRef} disabled={phase !== OPEN} onClick={dismiss}>Close</button>
        </div>
      </div>
    </div>
  )
}
