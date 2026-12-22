/* Every chat's open approvals in one list: the line in Notifications that
   says some are waiting, and the screen that approves them together. Rows,
   ticks and answers are the chat's own (OwnerRequestsPanel, ownerRequests);
   each chat's answers go to that chat in one request of their own. What was
   sent stays in its place, greyed, until the owner leaves the screen. */

import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useId, useReducer, useRef, useState } from 'react'
import { ArrowLeft, ArrowUpRight, ChevronRight, ShieldCheck } from '@openai/apps-sdk-ui/components/Icon'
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

async function fetchApprovals() {
  const response = await api.chats.openApprovals()
  // A shared-browser guest has no list of the owner's approvals.
  if (response.status === 403) return NONE
  return jsonOrThrow(response, 'Approvals failed')
}

/** The chats with approvals open: `[{ chat_id, title, requests }]`. */
export function useOpenApprovals() {
  return useQuery({ queryKey: notificationQueries.approvals.key, queryFn: fetchApprovals, staleTime: 0 })
}

export const countApprovals = chats => chats.reduce((sum, chat) => sum + chat.requests.length, 0)
const plural = (count, one, many = `${one}s`) => `${count} ${count === 1 ? one : many}`
const chatTitle = chat => chat.title || 'Untitled chat'

/** The line at the top of Notifications; nothing while none is waiting. */
export function ApprovalsLine({ onOpen, focusLine = false }) {
  const { data: chats = NONE } = useOpenApprovals()
  const count = countApprovals(chats)
  if (!count) return null
  return (
    <button type="button" className="notifications__row notifications__row--link approvals-line" autoFocus={focusLine} onClick={onOpen}>
      <span className="notifications__row-icon" aria-hidden="true"><ShieldCheck width={17} height={17} /></span>
      <span className="notifications__row-main">
        <span className="notifications__row-title">{plural(count, 'approval')} waiting</span>
        <span className="notifications__row-body">{chats.length === 1 ? chatTitle(chats[0]) : `In ${chats.length} chats`}</span>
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
export function sendLabel({ drafted, total, sending }) {
  if (sending) return 'Sending…'
  if (!total) return 'Sent'
  if (!drafted.length) return 'Approve'
  if (!drafted.every(isApproved)) return `Send ${drafted.length} of ${plural(total, 'answer')}`
  if (total === 1) return 'Approve'
  return drafted.length === total ? `Approve all ${total}` : `Approve ${drafted.length} of ${total}`
}

/** `chats` with each one something was sent to (`sent`: a chat and its place)
 * still there once its last request is answered. */
export function withSentChats(chats, sent) {
  const list = [...chats]
  for (const { chat, at } of [...sent].sort((a, b) => a.at - b.at)) {
    if (!list.some(item => item.chat_id === chat.chat_id)) list.splice(at, 0, { ...chat, requests: NONE })
  }
  return list
}

const heldAs = (local, status) => new Set(Object.values(local.held).filter(held => held.status === status).map(held => held.request.id))

export default function ApprovalsScreen({ onBack, onOpenTarget, focusBack = false }) {
  const queryClient = useQueryClient()
  const { data: chats = NONE, isLoading, isError } = useOpenApprovals()
  const [locals, dispatch] = useReducer((state, { chatId, ...action }) => ({
    ...state, [chatId]: ownerRequestsReducer(state[chatId] || UNTOUCHED, action),
  }), {})
  const [sentNote, setSentNote] = useState('')
  const [sentChats, setSentChats] = useState(NONE)
  const groups = withSentChats(chats, sentChats).map(chat => {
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
      return answers.length
    } catch (error) {
      dispatch({ chatId, type: 'submit_refused', code: refusalCode(error), requestIds: error?.detail?.request_ids })
      return 0
    }
  }

  async function send() {
    if (!canSend) return
    setSentNote('')
    const approving = drafted.every(isApproved)
    setSentChats(groups.map(({ chat }, at) => ({ chat, at })))
    const counts = await Promise.all(groups
      .filter(({ view }) => view.entries.some(entry => entry.state === DRAFTED)).map(sendChat))
    const done = counts.reduce((sum, count) => sum + count, 0)
    if (done) setSentNote(approving ? `Approved ${done}` : `Sent ${plural(done, 'answer')}`)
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
      <div className="notifications__content">
        {!entries.length && (
          <p className="notifications__hint" role={isError ? 'alert' : 'status'}>
            {isLoading ? 'Loading…' : isError ? 'Couldn’t load your approvals. Close this and try again.' : 'Nothing is waiting for your approval.'}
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
