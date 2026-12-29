/* Every chat's open approvals in one list: the line in Notifications that
   says some are waiting, and the screen that approves them together. Rows,
   ticks and answers are the chat's own (OwnerRequestsPanel, ownerRequests);
   each chat's answers go to that chat in one request of their own. A press
   that sends everything ticked closes the screen, and the line says what was
   sent, beside how many still wait; it takes the focus, so that is heard,
   unless a tap left the focus in a chat's draft. While it sends, and after a
   chat refused, what was sent stays in its place, greyed. */

import { useQueryClient } from '@tanstack/react-query'
import { useCallback, useId, useReducer, useRef, useState } from 'react'
import { ArrowLeft, ArrowUpRight, CheckCircle, ChevronRight, ShieldCheck } from '@openai/apps-sdk-ui/components/Icon'
import { api, jsonOrThrow } from '../../api/client.js'
import { notificationQueries } from '../../hooks/queries.js'
import { parseNotificationTarget } from '../../lib/notificationTarget.js'
import {
  SUBMIT_ERRORS, answerEntry, checklistEntry, checklistHead, entryClass, newCid, refusalCode, useChecklistDetails,
} from '../ChatView/OwnerRequestsPanel.jsx'
import {
  DRAFTED, SENDING, answerItems, approvingOption, initialOwnerRequestsLocal, isApproved, isEditable, ownerRequestsReducer, ownerRequestsView,
} from '../ChatView/ownerRequests.js'
import './ApprovalsScreen.css'

const NONE = []
const UNTOUCHED = initialOwnerRequestsLocal()

const countApprovals = chats => chats.reduce((sum, chat) => sum + chat.requests.length, 0)
const plural = (count, one, many = `${one}s`) => `${count} ${count === 1 ? one : many}`
const sentAs = (count, approvals) => (approvals ? `Approved ${count}` : `Sent ${plural(count, 'answer')}`)
const chatTitle = chat => chat.title || 'Untitled chat'

/** What was just sent, where the waiting line was; from one chat, it opens that chat. */
function SentLine({ sent: { note, chats }, onOpenTarget, focusRef }) {
  const only = chats.length === 1 ? chats[0] : null
  const Row = only ? 'button' : 'div'
  return (
    <Row className={`notifications__row approvals-line${only ? ' notifications__row--link' : ''}`}
      ref={focusRef}
      {...(only ? { type: 'button', onClick: () => onOpenTarget?.({ view: 'chat', chatId: only.chat_id }) } : { role: 'status', tabIndex: -1 })}>
      <span className="notifications__row-icon" aria-hidden="true"><CheckCircle width={17} height={17} /></span>
      <span className="notifications__row-main">
        <span className="notifications__row-title">{note}</span>
        <span className="notifications__row-body">{only ? chatTitle(only) : `In ${chats.length} chats`}</span>
      </span>
      {only && <ArrowUpRight className="approvals-line__chevron" width={16} height={16} aria-hidden="true" />}
    </Row>
  )
}

/** The line at the top of Notifications: how many are waiting (with what was
 * just sent, `sent`, under it), else what was just sent, else nothing. */
export function ApprovalsLine({ onOpen, onOpenTarget, sent = null, focusLine = false }) {
  const { data: chats = NONE } = notificationQueries.approvals.useQuery()
  const focused = useRef(false)
  // Focus comes to the line once, as it appears; not again when the line
  // turns into the other kind, by when the owner may have put it elsewhere.
  const takeFocus = useCallback(node => {
    if (!node || focused.current) return
    focused.current = true
    node.focus()
  }, [])
  const focusRef = focusLine ? takeFocus : undefined
  const count = countApprovals(chats)
  if (!count) return sent && <SentLine sent={sent} onOpenTarget={onOpenTarget} focusRef={focusRef} />
  return (
    <button type="button" className="notifications__row notifications__row--link approvals-line" ref={focusRef} onClick={onOpen}>
      <span className="notifications__row-icon" aria-hidden="true"><ShieldCheck width={17} height={17} /></span>
      <span className="notifications__row-main">
        <span className="notifications__row-title">{plural(count, 'approval')} waiting</span>
        <span className="notifications__row-body">{sent ? sent.note : chats.length === 1 ? chatTitle(chats[0]) : `In ${chats.length} chats`}</span>
      </span>
      <ChevronRight className="approvals-line__chevron" width={18} height={18} aria-hidden="true" />
    </button>
  )
}

/** One chat's part of the screen: its name, which opens it, and its approvals. */
function ChatApprovals({ chat, view, local, dispatch, onSend, canSend, onOpenTarget, locked }) {
  const details = useChecklistDetails(chat.chat_id)
  const selectionRef = useRef(null)
  const baseId = useId()
  const tickable = view.entries.filter(entry => approvingOption(entry.request))
  return (
    <section className="approvals__chat" aria-labelledby={`${baseId}-chat`}>
      <h3 id={`${baseId}-chat`} className="approvals__chat-name">
        <button type="button" onClick={() => onOpenTarget?.({ view: 'chat', chatId: chat.chat_id })}>
          <span>{chatTitle(chat)}</span>
          <ArrowUpRight width={14} height={14} aria-hidden="true" />
        </button>
      </h3>
      {view.entries.map(entry => (
        <div key={entry.id} className={entryClass(entry, tickable)} data-request-id={entry.id} data-state={entry.state}>
          {(tickable.includes(entry) ? checklistEntry : answerEntry)({
            entry,
            details,
            textId: `${baseId}-${entry.index}`,
            selectionRef,
            dispatch,
            onSubmitShortcut: onSend,
            canSubmit: canSend,
            onInternalNav: url => {
              const target = parseNotificationTarget(url.href)
              if (target) onOpenTarget?.(target)
            },
            chatId: chat.chat_id,
            locked,
            withFiles: false,
          })}
        </div>
      ))}
      {local.error && <div className="qcard__submit-error owner-requests__error" role="alert">{SUBMIT_ERRORS[local.error]}</div>}
    </section>
  )
}

/** What the one button says it does, over every chat's drafted answers. */
function sendLabel({ drafted, total, sending }) {
  if (sending) return 'Sending…'
  if (!total) return 'Sent'
  if (!drafted.length) return 'Approve'
  if (!drafted.every(isApproved)) return `Send ${drafted.length} of ${plural(total, 'answer')}`
  if (total === 1) return 'Approve'
  return drafted.length === total ? `Approve all ${total}` : `Approve ${drafted.length} of ${total}`
}

/** `chats` in the order this screen first showed them (`seen`, by chat id),
 * those answered whole still among them: the list's own order follows what is
 * open, so sending would move the rows. */
function inSeenOrder(chats, seen) {
  for (const chat of seen.values()) seen.set(chat.chat_id, { ...chat, requests: NONE })
  for (const chat of chats) seen.set(chat.chat_id, chat)
  return [...seen.values()]
}

const heldAs = (local, status) => new Set(Object.values(local.held).filter(held => held.status === status).map(held => held.request.id))

/** `onSent({ note, chats })` closes the screen once a press sent everything ticked. */
export default function ApprovalsScreen({ onBack, onSent, onOpenTarget, focusBack = false }) {
  const queryClient = useQueryClient()
  const { data: chats = NONE, isLoading, isError } = notificationQueries.approvals.useQuery()
  const [locals, dispatch] = useReducer((state, { chatId, ...action }) => ({
    ...state, [chatId]: ownerRequestsReducer(state[chatId] || UNTOUCHED, action),
  }), {})
  const [sentNote, setSentNote] = useState('')
  const seen = useRef(new Map())
  const sent = useRef({ count: 0, approvals: true, chats: new Map() }) // everything this screen has sent
  const groups = inSeenOrder(chats, seen.current).map(chat => {
    const local = locals[chat.chat_id] || UNTOUCHED
    return { chat, local, view: ownerRequestsView(chat.requests, local, undefined, heldAs(local, SENDING)) }
  }).filter(({ view }) => view.entries.length > 0)
  const chatOf = new Map(groups.flatMap(({ chat, view }) => view.entries.map(entry => [entry.id, chat.chat_id])))
  const entries = groups.flatMap(({ view }) => view.entries)
  const drafted = entries.filter(entry => entry.state === DRAFTED)
  const sending = groups.some(({ local }) => local.submitting)
  const canSend = drafted.length > 0 && !sending

  function tick(list, on) {
    for (const entry of list) dispatch({ chatId: chatOf.get(entry.id), type: 'tick', requests: [entry.request], on })
  }

  // One request per chat, settled apart: a chat that refuses keeps its
  // answers and says why, and the others go through.
  async function sendChat({ chat, local, view }) {
    const chatId = chat.chat_id
    const answers = view.entries.filter(entry => entry.state === DRAFTED)
    const cid = local.cid || newCid()
    dispatch({ chatId, type: 'submit', entries: answers, cid })
    try {
      const saved = await jsonOrThrow(await api.chats.ownerAnswers(chatId, { answers: answerItems(answers), cid }), 'Answers failed')
      // The response carries the chat's list as it is now; a later read is newer still.
      await queryClient.cancelQueries({ queryKey: notificationQueries.approvals.key })
      const left = (saved.requests || NONE).filter(request => request.kind === 'approval' && !request.muted)
      queryClient.setQueryData(notificationQueries.approvals.key, list => (list || NONE)
        .map(item => (item.chat_id === chatId ? { ...item, requests: left } : item))
        .filter(item => item.requests.length > 0))
      dispatch({ chatId, type: 'submit_ok', keep: true })
      sent.current.chats.set(chatId, chat)
      return answers
    } catch (error) {
      dispatch({ chatId, type: 'submit_refused', code: refusalCode(error), requestIds: error?.detail?.request_ids })
      return NONE
    }
  }

  async function send() {
    if (!canSend) return
    setSentNote('')
    const accepted = (await Promise.all(groups
      .filter(({ view }) => view.entries.some(entry => entry.state === DRAFTED)).map(sendChat))).flat()
    const approving = accepted.every(isApproved)
    const all = sent.current
    all.count += accepted.length
    all.approvals &&= approving
    // Everything ticked went through: back to Notifications, where unticked
    // approvals keep waiting on the line. A refusal keeps the screen and its reason.
    if (accepted.length === drafted.length) onSent({ note: sentAs(all.count, all.approvals), chats: [...all.chats.values()] })
    else if (accepted.length) setSentNote(sentAs(accepted.length, approving))
    void notificationQueries.approvals.invalidate(queryClient)
  }

  const tickable = entries.filter(entry => approvingOption(entry.request))
  return (
    <>
      <div className="notifications__header">
        <button type="button" className="approvals__back" aria-label="Back to notifications" autoFocus={focusBack} onClick={onBack}>
          <ArrowLeft width={18} height={18} aria-hidden="true" />
        </button>
        <h2 id="notification-preview-title" className="notifications__title">Approvals</h2>
        <span className="approvals__sent" role="status">{sentNote}</span>
      </div>
      <div className="notifications__content" aria-busy={isLoading || undefined}>
        {!entries.length && !isLoading && (
          <p className="notifications__hint" role={isError ? 'alert' : 'status'}>
            {isError ? 'Couldn’t load your approvals. Close this and try again.' : 'Nothing is waiting for your approval.'}
          </p>
        )}
        {entries.length > 0 && (
          <div className="qcard owner-requests approvals">
            {tickable.length > 1 && checklistHead({ checklist: tickable, disabled: sending, onTick: tick })}
            {groups.map(group => (
              <ChatApprovals key={group.chat.chat_id} {...group} locked={sending}
                dispatch={action => dispatch({ ...action, chatId: group.chat.chat_id })}
                onSend={send} canSend={canSend} onOpenTarget={onOpenTarget} />
            ))}
          </div>
        )}
      </div>
      {entries.length > 0 && (
        <div className="approvals__foot">
          <button type="button" className="approvals__send" disabled={!canSend} onClick={send}>
            {sendLabel({ drafted, total: entries.filter(entry => isEditable(entry.state)).length, sending })}
          </button>
        </div>
      )}
    </>
  )
}
