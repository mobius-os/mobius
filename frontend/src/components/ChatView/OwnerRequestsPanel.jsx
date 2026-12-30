/* The chat's open owner requests as one block in the conversation, and the read-only record of it an answer leaves where it was asked. */

import { memo, useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { ArrowUpRight, ChevronDown, Paperclip } from '@openai/apps-sdk-ui/components/Icon'
import { api, jsonOrThrow } from '../../api/client.js'
import { getOnlineSnapshot } from '../../lib/connectivityStore.js'
import { StandardMarkdown } from './markdown/BlockRenderer.jsx'
import { CustomAnswerArea } from './QuestionCard.jsx'
import FileChips from './FileChips.jsx'
import useFileUpload from './useFileUpload.js'
import { APPROVAL_LABEL, numberMark, optionRow } from './optionRow.jsx'
import { ActivityTypeIcon } from './ActivityLineHeader.jsx'
import { disclosureIsOpen, persistDisclosureOpen, useDisclosureState } from './disclosureState.js'
import { openInternalLink } from './internalLink.js'
import { preserveTogglePosition } from './preserveTogglePosition.js'
import { ownerAskedHeading, ownerAskedIcon } from './toolActivityLabel.js'
import { SecureFields, SecureReceipts, secureFormAutoComplete, useSecureSubmission } from './SecureInputCard.jsx'
import { ownerRequestsFileKey, ownerRequestsRecordFiles, ownerRequestsRecordLive, ownerRequestsRescuing, useOwnerRequestsLocal } from './ownerRequestsStore.js'
import {
  CHANGED, DRAFTED, RESTART_OPTION, RESTART_PRESSING, RESTART_REQUESTED, SECRET_CONSUMING, SECRET_OPEN, SENDING, SENT, wentFromBlock,
  UPDATED, answerAttachments, answerItems, answeredBlockView, approvalChecklist, approvingOption, asideReply, canTick, checklistNote,
  isApproved, isEditable, isRestartPress, isSetCard, linkedPrompt, ownerRequestsView, rescuedDrafts, retriedCid, sentPart, shownOptionLabel,
  takesFiles,
} from './ownerRequests.js'
import { PullSetEntry, PullSetRecord } from './PullSetCard.jsx'
import './QuestionCard.css'
import './OwnerRequestsPanel.css'

// The panel row's transcript key: never a message id or cid.
export const OWNER_REQUESTS_ROW_KEY = 'owner-requests'
const NONE = []
const NO_OUTCOMES = {}
// Fixed copy only: server text never reaches the panel.
export const SUBMIT_ERRORS = {
  request_changed: 'A question changed while you were answering. Nothing was sent; your answers are kept.',
  answer_invalid: 'Möbius couldn’t accept these answers as sent. Check them and submit again.',
  offline: 'You’re offline. Your answers are kept; submit them when you’re back online.',
  failed: 'Your answers weren’t sent. Try again.',
  forbidden: 'You can’t send these answers here.',
}
const PRESS_NOTES = {
  offered: 'Möbius didn’t confirm that press. Press Restart now again if you still want it.',
  unavailable: 'Möbius can’t restart right now. Try again later, or reply instead.',
  gone: 'This restart changed before your press reached it. Nothing was restarted.',
  forbidden: 'You can’t restart Möbius from here.',
}
// The mute control's one name, and what a failed press says.
const MUTE_LABEL = 'Not now'
const MUTE_ERROR = 'Couldn’t set these aside. Try again.'
// The browser closed a paperclip's chooser by itself, at once
// (ownerAnswerFiles): what it was, and what still works. A file dropped on
// the chat goes to the message box, so only paste is offered here.
export const PICKER_CLOSED_NOTE = 'Your browser closed the file picker straight away. A file dialog may already be open in another window. Quit and reopen the browser, or paste the file into your reply here.'
// The server's bound on one submission's files, checked as they are attached.
export const MAX_ANSWER_FILES = 20
const fileLimitNote = left => `Answers take at most ${MAX_ANSWER_FILES} files at once; ${left === 1 ? '1 file wasn’t' : `${left} files weren’t`} attached.`
const SECRET_STATUS = {
  cancelled: 'You cancelled this.',
  consuming: 'Your values went straight to the local process. Waiting for it to finish.',
}

/** A submission's failure in the reducer's terms. */
export function refusalCode(error) {
  const code = error?.code || error?.detail?.code
  if (code === 'request_changed' || code === 'answer_invalid') return code
  // A permission refusal is final: never an invitation to try again.
  if (Number(error?.status) === 403) return 'forbidden'
  return getOnlineSnapshot() ? 'failed' : 'offline'
}

/** Fixed copy for a sealed entry's failed submit or cancel. */
function secretError(error, action) {
  const status = Number(error?.status)
  if (status === 410) return 'This secure input is no longer offered.'
  if (status === 400) return 'Those values weren’t accepted. Check them and enter them again.'
  if (!getOnlineSnapshot()) return 'You’re offline. Try again when you’re back online.'
  return action === 'cancel' ? 'Couldn’t cancel. Please try again.' : 'That didn’t go through. Please enter the values again.'
}

export function newCid() {
  return typeof crypto !== 'undefined' && crypto.randomUUID
    ? crypto.randomUUID()
    : `cid-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`
}

/**
 * `requests` is the chat's shown `owner_requests`. `onSubmitAnswers({answers, attachments, cid}, {fold, pressing})`
 * (`pressing`: the ids of the restarts picked in the same Submit) and
 * `onPressRestart(entry)` reach the server and throw on failure;
 * `onPressRestart` reads the chat once after a failure and throws with
 * `pressOutcome` set to what that read showed; after a lost response
 * `onSubmitAnswers` does too, and throws with `answersRecorded` when that
 * read found the answers' own record (then accepted here, never resent).
 *
 * Where the block sits is the chat's choice; it tells the chat
 * `onEngagedChange(engaged, how)` whether the owner is in it (focus inside,
 * or a press held on it, while the page is shown), so it is never moved
 * under them (`how.withdraw`: a press that turned into a scroll let go;
 * `how.seen`: judged as the page was hidden or shown again), and
 * `onDrawsChange(draws)` whether it draws any entry, so the asking reply's
 * footer follows the block. An answer the server accepted is not drawn here:
 * the chat commits its record, where the block stands, with the response.
 * `onRescue({text, files, focus})` takes what the
 * owner had typed or attached for an entry closed by anything but their own
 * submit here (another tab or participant, the agent), so nothing typed is
 * dropped with it; `focus` is whether the owner was in that entry.
 * `requests` changes only with an accepted, versioned server projection, so
 * an entry missing from it is closed. `authoritative` says one was applied
 * since the chat mounted; until then drafts restored for requests no longer
 * listed are kept.
 *
 * `offscreen` says this chat view is a retained copy not on screen (the
 * workspace keeps one per world). Both copies render the chat's one record
 * of picks, replies, files and sends (ownerRequestsStore.js), and the message
 * box is chat-scoped, so only the copy on screen rescues into it; a copy
 * coming on screen judges once which of the record's drafts belong to
 * requests closed meanwhile.
 *
 * `attachControl({ requestId, revision }, { disabled })` gives an entry's
 * paperclip the props that make it the label of the chat's file chooser
 * (ownerAnswerFiles.jsx: the input lives with the chat, not here, so a file
 * chosen while the block moved, stepped aside or was drawn again still
 * arrives); the panel installs on `attachRef` the attach a chosen file is
 * delivered through, which says whether that entry took it.
 * `attachClosedAtOnce`, the `{ requestId, revision }` whose chooser the
 * browser closed by itself (ownerAnswerFiles), shows that entry a hint.
 *
 * `presentation` (ownerBlockPresentation) is the chat's one decision about
 * what the block draws: `aside` while a turn runs or the owner's own message
 * waits (ownerBlockAside), when the owner is not counted as in the block;
 * `sentOnly` when only what this tab already sent or pressed is drawn, with
 * Submit reading "Submitted"; the unanswered entries then fold away at once,
 * leaving no slot. Drafts, picks and files stay as they were for when the
 * block is live again. `placementHidden` draws nothing (a detached older
 * history window) while keeping the panel's state.
 *
 * `onSubmitAccepted(focusedUnanswered)` reports an accepted Submit (or a
 * recorded Restart now press) and whether
 * the owner is still in an unanswered entry.
 *
 * `recorded` lists the requests an answer record in the transcript shows
 * settled, and each Submit it holds (recordedSettlements): an answer, a
 * Restart now press or a secure input. This tab's own settlement of them, or its answers still on their way
 * when a read brought their record first, is then no longer drawn, so it is
 * never drawn twice.
 *
 * `pressed` is what became of a Restart now press the block still draws
 * beside open questions (pressOutcomes), by request id.
 *
 * `onMute({ muted, requests })` mutes or unmutes the open requests at the
 * revisions shown and throws on failure: they stop (or start again) needing
 * the owner, and nothing about them changes here. Each request says whether
 * it is muted (`request.muted`); a new or reworded one is not.
 *
 * `suggestion` (`{ requestId, label, by }`), from an app the owner answers
 * through (ownerRequestAnswer.js), tags that request's option with that
 * label as suggested by `by`. It only marks the row: nothing is picked.
 * `submitGate(event)`, from a surface that raises the card over something
 * else (OwnerRequestAnswerSheet's answer guard), says whether the press or
 * key behind a Submit counts; both Submit and a reply box's Enter ask it.
 * `onlyListed`, from a surface that shows some of the chat's requests (that
 * sheet), draws nothing the chat's shared record holds of any other.
 */
export default function OwnerRequestsPanel({
  chatId, requests, authoritative = false, hidden = false, offscreen = false, placementHidden = false, presentation = null, onSubmitAnswers, onPressRestart, onMute, onInternalNav,
  onEngagedChange, onSubmitAccepted, onDrawsChange, onRescue, attachControl, attachRef, attachClosedAtOnce,
  rowNodeRef,
  recorded = NONE, pressed = NO_OUTCOMES,
  suggestion = null, submitGate = null, onlyListed = false,
}) {
  const [local, dispatch] = useOwnerRequestsLocal(chatId)
  const rescuing = () => ownerRequestsRescuing(chatId)
  // The composer's upload path, shared with the other world's copy like the
  // record; each chip's group is the request it answers.
  const { addFiles, removeFile, restoreFiles, releaseFiles, getFiles } = useFileUpload({
    chatId,
    shareKey: ownerRequestsFileKey(chatId),
    isPendingSubmit: () => ownerRequestsRecordLive(chatId),
    initialFiles: () => ownerRequestsRecordFiles(chatId),
    onFilesChange: files => dispatch({ type: 'files', files }),
  })
  // Why files offered to an answer were not all attached, shown until the next attach.
  const [fileNote, setFileNote] = useState('')
  // A mute or unmute on its way: the control waits for the server's answer;
  // one that failed says so under the foot until the next press.
  const [muting, setMuting] = useState(false)
  const [muteFailed, setMuteFailed] = useState(false)
  const selectionRef = useRef(null)
  const details = useChecklistDetails(chatId)
  const panelId = useId()
  // Whether the owner is in the block: focus inside it, or a press held on it.
  const rowRef = useRef(null)
  const publishRow = useCallback(node => { rowRef.current = node; rowNodeRef?.(node) }, [rowNodeRef])
  const pressRef = useRef(false)
  const releasePressRef = useRef(null)
  const deferredBlurRef = useRef(null)
  const engagedRef = useRef(false)
  const focusedEntryRef = useRef(null)
  const aside = Boolean(presentation?.aside)
  const asideRef = useRef(aside)
  // A block stepped aside holds nothing the owner is in, and nor does a
  // hidden page (the owner switched away or the device slept; the file
  // chooser the block opened holds it apart, as the chat's `chooser`).
  const reportEngaged = how => {
    const shown = typeof document === 'undefined' || document.visibilityState !== 'hidden'
    const engaged = !asideRef.current && shown
      && (pressRef.current || Boolean(rowRef.current?.contains?.(document.activeElement)))
    if (engaged === engagedRef.current) return
    engagedRef.current = engaged
    onEngagedChange?.(engaged, how)
  }
  const reportEngagedRef = useRef(reportEngaged)
  reportEngagedRef.current = reportEngaged
  useEffect(() => {
    if (typeof document === 'undefined') return undefined
    const seen = () => reportEngagedRef.current({ seen: true })
    document.addEventListener('visibilitychange', seen)
    return () => document.removeEventListener('visibilitychange', seen)
  }, [])
  // Re-judged, from the committed tree, when it steps aside or back.
  useLayoutEffect(() => {
    asideRef.current = aside
    reportEngaged()
  }, [aside]) // eslint-disable-line react-hooks/exhaustive-deps -- judged per step
  useEffect(() => () => {
    if (deferredBlurRef.current) clearTimeout(deferredBlurRef.current)
    releasePressRef.current?.()
    if (engagedRef.current) onEngagedChange?.(false)
  }, []) // eslint-disable-line react-hooks/exhaustive-deps -- on unmount only
  const onRowFocus = event => {
    focusedEntryRef.current = event.target?.closest?.('[data-request-id]')?.dataset?.requestId || null
    reportEngaged()
  }
  // Leaving the window keeps focus where it was; only a real move away (or
  // the page being hidden) counts.
  const onRowBlur = event => {
    if (rowRef.current?.contains(event.relatedTarget)) return
    if (deferredBlurRef.current) clearTimeout(deferredBlurRef.current)
    deferredBlurRef.current = setTimeout(() => {
      deferredBlurRef.current = null
      if (!rowRef.current?.contains(document.activeElement)) focusedEntryRef.current = null
      reportEngaged()
    }, 0)
  }
  // A press is held from pointerdown. Only one that ends as a press counts
  // as having been in the block: a touch the browser took for a scroll
  // (pointercancel) is withdrawn, with no grace.
  const onRowPointerDown = () => {
    pressRef.current = true
    reportEngaged()
    const release = event => {
      window.removeEventListener('pointerup', release, true)
      window.removeEventListener('pointercancel', release, true)
      releasePressRef.current = null
      pressRef.current = false
      reportEngaged(event?.type === 'pointercancel' ? { withdraw: true } : undefined)
    }
    releasePressRef.current?.()
    releasePressRef.current = release
    window.addEventListener('pointerup', release, true)
    window.addEventListener('pointercancel', release, true)
  }
  // A request this panel showed that left the open list closed elsewhere
  // (answered in another tab or by another participant, withdrawn or
  // resolved by the agent): the list is the server's versioned projection,
  // where a late snapshot can never replace a newer one, so it goes at once,
  // and text or files the owner typed or attached for it move to the message
  // box. Never on a list that is only `hidden` by a barring card, and never
  // for the owner's own submission whose response was lost while the read
  // after it could not tell whether it was saved (it most likely landed).
  const shownRef = useRef(new Set())
  const restoredDraftsCheckedRef = useRef(false)
  // Coming on screen before the list can be judged (a barring card, or no
  // authoritative projection yet): its one judgement waits, and the live
  // closure leaves every closure to it.
  const judgePendingRef = useRef(false)
  // Both a live closure and a first authoritative projection after remount
  // use the same rescue-before-delete path. Choices alone are discarded.
  const rescueClosed = (ids, drafts = local.drafts) => {
    for (const id of ids) shownRef.current.delete(id)
    // A request whose files are already being moved is not moved again.
    ids = ids.filter(id => !rescuing().has(id))
    if (!ids.length) return
    const rescue = rescuedDrafts(ids, drafts, getFiles())
    if (rescue.ids.length) {
      const active = typeof document === 'undefined' ? null : document.activeElement
      const focus = rescue.ids.includes(focusedEntryRef.current) && (!active || active === document.body)
      if (focus) focusedEntryRef.current = null
      onRescue?.({ text: rescue.text, files: rescue.files, focus })
      for (const file of rescue.waiting) rescuing().add(file.group)
    }
    dispatch({ type: 'closed', ids })
    const dropped = new Set(ids)
    const kept = file => !dropped.has(file.group) || (rescuing().has(file.group) && file.status === 'uploading')
    if (getFiles().some(file => !kept(file))) restoreFiles(getFiles().filter(kept))
  }
  // Closed requests among the record's drafts and files and the entries this
  // copy showed, judged once against an authoritative list.
  const judgeClosed = (drafts, files) => {
    const open = new Set((requests || []).filter(request => request?.id).map(request => request.id))
    for (const id of open) shownRef.current.add(id)
    const closed = [...new Set([...Object.keys(drafts), ...files.map(file => file.group), ...shownRef.current])]
      .filter(id => id && !open.has(id) && !local.held[id])
    rescueClosed(closed, drafts)
  }
  // Coming on screen: requests may have closed while no copy was on screen
  // to rescue their typing, so judge the record once, as on a remount.
  // Declared before the live closure below, which then finds nothing left.
  const wasOffscreenRef = useRef(offscreen)
  useLayoutEffect(() => {
    const cameOnScreen = wasOffscreenRef.current && !offscreen
    wasOffscreenRef.current = offscreen
    if (!cameOnScreen) return
    restoredDraftsCheckedRef.current = true
    judgePendingRef.current = hidden || !authoritative
    if (!judgePendingRef.current) judgeClosed(local.drafts, getFiles())
  }, [offscreen]) // eslint-disable-line react-hooks/exhaustive-deps -- judged at the visibility boundary
  useLayoutEffect(() => {
    // A barring card hides the list but never closes anything; an offscreen
    // copy judges closures when it comes on screen.
    if (hidden || offscreen) return
    if (judgePendingRef.current) {
      if (!authoritative) return
      judgePendingRef.current = false
      judgeClosed(local.drafts, getFiles())
      return
    }
    const open = new Set((requests || []).filter(request => request?.id).map(request => request.id))
    for (const id of open) shownRef.current.add(id)
    rescueClosed([...shownRef.current].filter(id => !open.has(id) && !local.held[id]))
    // Also once a submission settles: answers it held may have closed meanwhile.
  }, [requests, hidden, offscreen, authoritative, local.submitting]) // eslint-disable-line react-hooks/exhaustive-deps -- judged per server projection
  // A remount may restore drafts for requests closed while this chat was
  // away. Do not revive those choices in a later request with the same key.
  useLayoutEffect(() => {
    if (restoredDraftsCheckedRef.current || !authoritative || hidden || offscreen) return
    restoredDraftsCheckedRef.current = true
    const open = new Set((requests || []).map(request => request.id))
    const stale = [...new Set([...Object.keys(local.drafts), ...getFiles().map(file => file.group)])]
      .filter(id => id && !open.has(id) && !shownRef.current.has(id))
    rescueClosed(stale)
  }, [authoritative, hidden, offscreen, requests]) // eslint-disable-line react-hooks/exhaustive-deps -- one authoritative check after hydration
  // Only the copy on screen hands landed files over, so they move once.
  useLayoutEffect(() => {
    if (hidden || offscreen || !rescuing().size) return
    const groups = rescuing()
    const landed = local.files.filter(file => groups.has(file.group) && file.status === 'done')
    const settled = local.files.filter(file => groups.has(file.group) && file.status !== 'uploading')
    if (!settled.length) return
    if (landed.length) onRescue?.({ text: '', files: landed, focus: false })
    for (const group of groups) if (!local.files.some(file => file.group === group && file.status === 'uploading')) groups.delete(group)
    restoreFiles(getFiles().filter(file => !settled.includes(file)))
  }, [local.files, hidden, offscreen]) // eslint-disable-line react-hooks/exhaustive-deps -- judged per upload change
  // Focus can leave without a blur: the entry or the whole block it was in
  // left the page. Then the owner is no longer in the block.
  useLayoutEffect(() => {
    if (!engagedRef.current || pressRef.current || typeof document === 'undefined') return
    if (!rowRef.current?.contains?.(document.activeElement)) reportEngaged()
  })
  // A press made alone leaves the block for good once its record is drawn; one
  // sent with answers is let be, since their record may show it only through
  // this tab (withPressesInRecords).
  const recordedPress = Object.values(local.held)
    .find(held => held.status === RESTART_REQUESTED && !held.cid && recorded.includes(held.request.id))?.request.id
  useEffect(() => {
    if (recordedPress) dispatch({ type: 'press_recorded', id: recordedPress })
  }, [recordedPress, dispatch])
  const drawn = onlyListed ? { ...local, held: heldOf(requests, local.held) } : local
  const view = ownerRequestsView(requests, drawn, new Set(recorded), new Set(presentation?.sending || NONE))
  const { submit } = view

  // The server bounds one submission's files: count those of open entries,
  // not of a request no longer shown (closed elsewhere, or hidden while a
  // barring card is pending, when they must survive its return).
  function fileRoom() {
    const open = new Set(view.entries.filter(entry => isEditable(entry.state)).map(entry => entry.id))
    return Math.max(0, MAX_ANSWER_FILES - getFiles().filter(file => open.has(file.group)).length)
  }
  function attach(list, request) {
    const room = fileRoom()
    const left = list.length - room
    setFileNote(left > 0 ? fileLimitNote(left) : '')
    if (!room) return
    // Files belong to the wording they were attached to, like typed text.
    dispatch({ type: 'attach', request })
    void addFiles(list.slice(0, room), request.id)
  }
  // A chosen file reaches its entry wherever the block now is, stepped aside
  // included; one the entry can no longer take (closed, sent, reworded since
  // the chooser opened, in a submission, or, stepped aside where no note can
  // say so, beyond what one submission takes) is refused, and the chat moves
  // it to the message box.
  useLayoutEffect(() => {
    if (!attachRef) return undefined
    const deliver = ({ requestId, revision }, list) => {
      const entry = view.entries.find(item => item.id === requestId)
      if (!entry || entry.request.revision !== revision || !isEditable(entry.state) || !takesFiles(entry.request)
        || local.submitting || (aside && list.length > fileRoom())) return false
      attach(list, entry.request)
      // Focus the chooser took comes back to the paperclip that opened it, so
      // the owner is still in the block and it does not fold away under them.
      if (typeof document !== 'undefined' && (!document.activeElement || document.activeElement === document.body)) {
        const clip = [...(rowRef.current?.querySelectorAll?.('[data-request-id]') || [])]
          .find(node => node.dataset.requestId === requestId)?.querySelector('.qcard__attach')
        clip?.focus?.({ preventScroll: true })
      }
      return true
    }
    attachRef.current = deliver
    return () => { if (attachRef.current === deliver) attachRef.current = null }
  })
  // ChatView owns which entries remain live. Once the block steps aside (an
  // accepted Submit starts or joins a turn in the commit that draws its
  // record) only what is still being sent or was pressed is drawn: an
  // unanswered entry folds away in that same frame, leaving no slot, and the
  // chat draws its trace where it was (questionTracePlaces).
  const sentOnly = Boolean(presentation?.sentOnly)
  const entries = sentOnly ? view.entries.filter(entry => !foldsAside(entry)) : view.entries
  // Whether the block draws anything is this panel's to say: entries it
  // still holds (a pressed Restart now, answers shown as sent) are drawn
  // though the chat's open list no longer has them. Reported before paint, so
  // the asking reply's footer is placed below the block in the same frame.
  const draws = entries.length > 0
  useLayoutEffect(() => { onDrawsChange?.(draws) }, [draws]) // eslint-disable-line react-hooks/exhaustive-deps -- reported per change
  useLayoutEffect(() => () => onDrawsChange?.(false), []) // eslint-disable-line react-hooks/exhaustive-deps -- unmount draws nothing
  if (placementHidden || !draws) return null

  // Submit and a reply box's Enter: the one way in, through the gate.
  const submitFrom = event => {
    if (submitGate && !submitGate(event)) return
    void submitAnswers()
  }

  async function submitAnswers() {
    if (!submit.ready) return
    const drafted = entries.filter(entry => entry.state === DRAFTED)
    const presses = drafted.filter(isRestartPress)
    const sending = drafted.filter(entry => !isRestartPress(entry))
    // A picked Restart now is pressed through its own endpoint, once, and
    // only after the answers sent with it were accepted; it is drawn as going
    // out with them, so the block stays one block throughout.
    if (sending.length && !await sendAnswers(sending, presses)) return
    for (const entry of presses) void pressRestart(entry)
  }

  // Whether focus is in an entry this submission does not answer.
  const inUnansweredEntry = sending => {
    const id = rowRef.current?.contains?.(document.activeElement)
      ? document.activeElement?.closest?.('[data-request-id]')?.dataset?.requestId : null
    return Boolean(id) && !sending.some(sent => sent.id === id) && view.entries.some(entry => entry.id === id)
  }

  async function sendAnswers(sending, presses) {
    const cid = retriedCid(local, sending) || newCid()
    // The owner still in an unanswered entry keeps the block live;
    // otherwise it minimises on this press.
    const fold = !inUnansweredEntry([...sending, ...presses])
    dispatch({ type: 'submit', entries: [...sending, ...presses], cid })
    try {
      await onSubmitAnswers({ answers: answerItems(sending), attachments: answerAttachments(sending), cid },
        { fold, pressing: presses.map(entry => entry.id) })
    } catch (error) {
      // A lost response whose answers the chat then found recorded is an
      // accepted Submit: never shown unsent, nor resent.
      if (!error?.answersRecorded) {
        dispatch({ type: 'submit_refused', code: refusalCode(error), requestIds: error?.detail?.request_ids,
          notRecorded: !!error?.answersNotRecorded })
        return false
      }
    }
    // Sent files now belong to their answers; the panel holds no chip of
    // them. A failed upload was not sent and keeps its chip.
    const sent = new Set(sending.flatMap(entry => sentPart(entry).files.filter(file => file.status === 'done').map(file => file.id)))
    // A reply set aside by a pick was not sent; it moves to the message
    // box rather than being lost with the entry.
    const aside = sending.map(asideReply).filter(Boolean)
    const moved = new Set(aside.flatMap(reply => reply.files.map(file => file.id)))
    releaseFiles(getFiles().filter(file => sent.has(file.id)))
    restoreFiles(getFiles().filter(file => !sent.has(file.id) && !moved.has(file.id)))
    dispatch({ type: 'submit_ok' })
    completed([...sending, ...presses])
    moveAside(aside)
    return true
  }

  // An accepted Submit or Restart now press is a completed interaction, not
  // a blur that should pin the remaining requests for another grace
  // interval. A genuinely focused unanswered entry is the sole exception.
  function completed(sent) {
    const focusedUnanswered = inUnansweredEntry(sent)
    onSubmitAccepted?.(focusedUnanswered)
    if (!focusedUnanswered && engagedRef.current) {
      engagedRef.current = false
      onEngagedChange?.(false)
    }
  }

  function moveAside(aside) {
    const text = aside.map(reply => reply.text).filter(Boolean).join('\n\n')
    const files = aside.flatMap(reply => reply.files)
    if (text || files.length) onRescue?.({ text, files, focus: false })
  }

  const checklist = approvalChecklist(entries)
  const showSubmit = submit.visible && (!sentOnly || entries.some(wentFromBlock))
  // Mute: the open entries shown here stop needing the owner, as one state
  // the server keeps per request and revision. Muted only while every one is.
  // It joins Submit's foot and never makes one: a block with nothing to
  // submit (a secure input alone, or beside a pressed Restart now) keeps its
  // look and its size, so "Not now" never sits beside "Submitted".
  const muteable = sentOnly || !onMute || !showSubmit || !submit.total ? [] : entries.filter(foldsAside)
  const muted = muteable.length > 0 && muteable.every(entry => entry.request.muted)
  async function toggleMute() {
    if (muting || !muteable.length) return
    setMuting(true)
    setMuteFailed(false)
    try {
      await onMute({ muted: !muted, requests: muteable.map(entry => entry.request) })
    } catch {
      setMuteFailed(true)
    } finally {
      setMuting(false)
    }
  }
  // "Not now": one name, and aria-pressed says whether it is on. Set aside,
  // the same button reads Undo after a quiet "Set aside ·".
  const muteControl = (
    <span className="owner-requests__mute-group">
      {muted && <span className="owner-requests__set-aside" aria-hidden="true">Set aside ·</span>}
      <button type="button" className={`owner-requests__mute${muted ? ' owner-requests__mute--undo' : ''}`}
        aria-pressed={muted} aria-label={MUTE_LABEL}
        title={muted ? 'Set aside: these questions don’t ask for your attention. Undo to bring them back.' : 'Set these questions aside for now; they stay here to answer'}
        disabled={muting} onClick={toggleMute}>
        {muted ? 'Undo' : MUTE_LABEL}
      </button>
    </span>
  )
  const submitControl = showSubmit && (
    <button type="button" className="qcard__submit" disabled={sentOnly || !submit.ready} onClick={sentOnly ? undefined : submitFrom}>
      {sentOnly ? 'Submitted' : submit.label}
    </button>
  )

  async function pressRestart(entry) {
    dispatch({ type: 'press', entry })
    try {
      await onPressRestart(entry)
      dispatch({ type: 'press_ok', id: entry.id })
      moveAside([asideReply(entry)].filter(Boolean))
    } catch (error) {
      const outcome = error?.pressOutcome || 'offered'
      dispatch({ type: 'press_failed', id: entry.id, outcome })
      if (outcome !== 'recorded') return
    }
    completed([entry])
  }

  return (
    // Keyed like a transcript row so the scroll controller can hold the
    // reader's place on it, by entry (data-anchor-entries): the entry worked
    // in, or the one at the top of the view.
    <li ref={publishRow} className="chat__msg chat__msg--assistant owner-requests-row" data-key={OWNER_REQUESTS_ROW_KEY} data-anchor-entries=""
      onFocus={onRowFocus} onBlur={onRowBlur} onPointerDown={onRowPointerDown}>
    <section className="qcard qcard--grouped owner-requests" aria-label="What the agent needs from you">
      <div className="qcard__questions">
        {entries.flatMap(entry => [
          entry === checklist[0] && checklistHead({
            checklist, disabled: local.submitting,
            onTick: (list, on) => dispatch({ type: 'tick', requests: list.map(item => item.request), on }),
          }),
          <div key={entry.id} className={entryClass(entry, checklist)} data-request-id={entry.id} data-state={entry.state}
            data-scroll-anchor-key={`request:${entry.id}`}>
            {entry.request.kind === 'secret'
              ? <SecretEntry chatId={chatId} entry={entry} onDone={status => dispatch({ type: 'secret_done', entry, status })} />
              : isSetCard(entry.request)
                // Its own ticks and buttons; an answer goes out alone, through the same send.
                ? <PullSetEntry entry={{ ...entry, ...pressed[entry.id] }} textId={`${panelId}-${entry.index}`}
                    locked={local.submitting} error={!showSubmit && local.error ? SUBMIT_ERRORS[local.error] : ''}
                    onTick={rows => dispatch({ type: 'rows', request: entry.request, rows })}
                    onAnswer={answer => void sendAnswers([{ ...entry, answer, files: [], replyAside: false }], [])} />
              : (checklist.includes(entry) ? checklistEntry : answerEntry)({
                  entry: { ...entry, ...pressed[entry.id] },
                  details,
                  textId: `${panelId}-${entry.index}`,
                  selectionRef,
                  dispatch,
                  onSubmitShortcut: (_card, event) => submitFrom(event),
                  canSubmit: submit.ready,
                  onInternalNav,
                  chatId,
                  locked: local.submitting,
                  attachControl,
                  pickerClosed: attachClosedAtOnce?.requestId === entry.id && attachClosedAtOnce?.revision === entry.request.revision,
                  onPasteFiles: list => attach(list, entry.request),
                  onRemoveFile: removeFile,
                  withFiles: takesFiles(entry.request),
                  suggested: suggestion?.requestId === entry.id ? suggestion : null,
                })}
          </div>,
        ])}
      </div>
      {fileNote && !sentOnly && <div className="qcard__submit-error owner-requests__error" role="status">{fileNote}</div>}
      {showSubmit && (
        <>
          {/* Without Mute (a sent block) the foot is exactly its record's. */}
          <div className="owner-requests__foot">
            {muteable.length > 0 ? <>{muteControl}{submitControl}</> : submitControl}
          </div>
          {local.error && <div className="qcard__submit-error owner-requests__error" role="status">{SUBMIT_ERRORS[local.error]}</div>}
          {muteable.length > 0 && muteFailed && <div className="qcard__submit-error owner-requests__error" role="status">{MUTE_ERROR}</div>}
        </>
      )}
    </section>
    </li>
  )
}

/** Sent files as the cards they were while attached: a record's are the
 * answer's attachments (name and type), this tab's the upload chips. */
const sentFileChips = files => (files || []).map((file, index) => ({
  ...file, id: file.id || `sent-${index}-${file.name}`, status: 'done',
}))

// Of what this tab sent or pressed (`held`), only what answers `requests`.
const heldOf = (requests, held) => Object.fromEntries((requests || []).filter(({ id }) => held[id]).map(({ id }) => [id, held[id]]))

/** An entry still open, which a block stepped aside folds into its line. */

const foldsAside = entry => isEditable(entry.state) || entry.state === SECRET_OPEN || entry.state === SECRET_CONSUMING

function entryHead(entry) {
  // Only an approval is labelled: its choice is an authority, not an answer.
  const label = entry.request.kind === 'approval' ? APPROVAL_LABEL : ''
  const tag = entry.state === UPDATED || entry.state === CHANGED ? 'Updated' : ''
  if (!label && !tag) return null
  return (
    <div className="qcard__header">
      {label}
      {tag && <span className="owner-requests__tag">{tag}</span>}
    </div>
  )
}

const ASIDE_NOTE = 'Not sent: an option is picked. Type here to send this reply instead.'

/**
 * A question, approval or restart: its options (a restart's is Restart now)
 * as numbered rows (round chips for one choice, square ones for several),
 * and the owner's own reply as the last row, in the same shape, which stays,
 * read-only, once sent. A plain render function, so the panel's own tree
 * holds the controls.
 */
// What a pressed restart came to, as its record shows it once it is known.
const RESTARTED_NOTES = {
  activated: 'Möbius restarted',
  activation_uncertain: 'Restart not confirmed; the agent is checking the outcome',
  restart_refused: 'Not restarted; nothing was stopped. The agent is checking why',
}
// Why, for the refusals that name one.
const RESTART_REFUSED_NOTES = {
  platform_source_locked: 'Not restarted: Git had Möbius’s own source locked. The agent is checking it',
  platform_source_off_main: 'Not restarted: Möbius’s own source is on a work branch. The agent is checking it',
}
const restartedNote = entry => RESTARTED_NOTES[entry.restartStatus]
  && ((entry.restartStatus === 'restart_refused' && RESTART_REFUSED_NOTES[entry.restartReason])
    || RESTARTED_NOTES[entry.restartStatus])

export const entryClass = (entry, checklist) => `qcard__q owner-requests__entry owner-requests__entry--${entry.request.kind}${checklist.includes(entry) ? ' owner-requests__entry--check' : ''}`

/** Which checklist rows the owner opened. Kept with the chat's other
 * disclosures, so the record an approval leaves keeps the row as it was. */
export function useChecklistDetails(chatId) {
  const [, redraw] = useState(0)
  const key = id => `request:${id}`
  return {
    isOpen: id => disclosureIsOpen(chatId, key(id)),
    toggle: id => {
      persistDisclosureOpen(chatId, key(id), !disclosureIsOpen(chatId, key(id)))
      redraw(count => count + 1)
    },
  }
}

/** The checklist's heading: how many approvals, and one control that ticks
 * every one not answered yet, or clears the ticks once none is left. A record
 * passes no `onTick` and shows the heading alone. */
export function checklistHead({ checklist, disabled, onTick }) {
  const left = checklist.filter(canTick)
  const ticked = checklist.filter(entry => isEditable(entry.state) && isApproved(entry))
  const selecting = left.length > 0
  return (
    <div key="checklist" className="owner-requests__check-head">
      <span>{checklist.length} approvals</span>
      {onTick && (selecting || ticked.length > 0) && (
        <button type="button" className="owner-requests__check-all" disabled={disabled}
          onClick={() => onTick(selecting ? left : ticked, selecting)}>
          {selecting ? 'Select all' : 'Clear'}
        </button>
      )}
    </div>
  )
}

// A bare yes says itself, and its explanation waits under Details; any other
// wording is what the tick chooses, and is shown before the owner ticks it.
const PLAIN_YES = /^(approve|yes)( this exact action)?$/i

/**
 * One approval as a checklist row: a tick that chooses its approving option,
 * what it is about, how much it changes, and Details, which opens the rest of the
 * ordinary entry under the row (every option, the owner's own reply) and shows
 * a long context whole where it stands. The row's own top is held through it.
 */
export function checklistEntry(props) {
  const { entry, textId, selectionRef, dispatch, details, onInternalNav, locked } = props
  const { request, state } = entry
  const open = details.isOpen(entry.id)
  const detailsId = `${textId}-details`
  const on = isApproved(entry)
  const option = approvingOption(request)
  const yes = shownOptionLabel(option.label).label
  const { prompt, links } = linkedPrompt(request)
  return (
    <>
      <div id={textId}>
        {optionRow({
          rowClass: 'owner-requests__opt',
          title: <StandardMarkdown text={prompt} literalTags onInternalNav={onInternalNav} />,
          titleId: `${textId}-title`,
          tag: checklistNote(entry),
          description: PLAIN_YES.test(yes) ? undefined : yes,
          descriptionId: `${textId}-means`,
          number: '',
          role: 'checkbox',
          active: on,
          inactive: !isEditable(state) || locked,
          selectionRef,
          onPick: () => dispatch({ type: 'tick', requests: [request], on: !on }),
          onInternalNav,
        })}
      </div>
      <div className="owner-requests__check-body">
        {/* `whole`: it says what the action sends or allows, so it is never cut short. */}
        {request.context && <div className={`owner-requests__context${open || request.whole ? '' : ' owner-requests__check-preview'}`}>{contextText(request)}</div>}
        <div className="owner-requests__check-foot">
          {requestChanges(request)}
          {requestLinks(links, onInternalNav)}
          <button type="button" className="owner-requests__check-details" aria-expanded={open} aria-controls={detailsId}
            aria-describedby={textId}
            onClick={event => {
              const row = event.currentTarget.closest('.owner-requests__entry')
              preserveTogglePosition(row, row.querySelector('.owner-requests__check-more'))
              details.toggle(entry.id)
            }}>
            {open ? 'Less' : 'Details'}
            <ChevronDown width={14} height={14} aria-hidden="true" />
          </button>
        </div>
        <div id={detailsId} className="owner-requests__check-more" hidden={!open}>{open && answerEntry({ ...props, nested: true })}</div>
      </div>
    </>
  )
}

/** The context as drawn. One the platform wrote whole states a fact a line, so
 * each line hangs: where a long one wraps, its rest stays indented and cannot
 * pass for a line of its own. */
function contextText({ context, whole }) {
  if (!whole) return context
  return context.split('\n').map((line, index, lines) => (
    <span key={index} className="owner-requests__fact">{index < lines.length - 1 ? `${line}\n` : line}</span>
  ))
}

/** How much a GitHub approval changes: files, then lines added and removed, then any files only earlier commits
 * touch (named on Contribute's sheet, never here). */
function requestChanges({ changes }) {
  if (!changes) return null
  return (
    <div className="owner-requests__context owner-requests__changes">
      <span>{changes.files.toLocaleString()} {changes.files === 1 ? 'file' : 'files'} changed</span>{' '}
      <span className="owner-requests__added">+{changes.added.toLocaleString()}</span>{' '}
      <span className="owner-requests__removed">−{changes.removed.toLocaleString()}</span>
      {changes.earlier > 0 && <span>{` · ${changes.earlier.toLocaleString()} more ${changes.earlier === 1 ? 'file' : 'files'} only in earlier commits`}</span>}
    </div>
  )
}

/** The pages a request is about that its prompt does not already link
 * (linkedPrompt), to open before answering. Never part of a choice's control. */
function requestLinks(links, onInternalNav) {
  if (!links.length) return null
  return (
    <div className="owner-requests__links">
      {links.map(link => (
        <a key={link.url} href={link.url} title={link.url} target="_blank" rel="noopener noreferrer"
          onClick={event => openInternalLink(event, link.url, onInternalNav)}>
          {link.label}<ArrowUpRight width={13} height={13} aria-hidden="true" />
        </a>
      ))}
    </div>
  )
}

// `nested`: the open details of a checklist row, which already shows the
// prompt, the context and the links.
export function answerEntry({
  entry, textId, selectionRef, dispatch, onSubmitShortcut, canSubmit, onInternalNav, nested = false,
  chatId, locked, attachControl, pickerClosed, onPasteFiles, onRemoveFile, withFiles, suggested = null,
}) {
  const { request, state, answer, files } = entry
  const { prompt, links } = linkedPrompt(request)
  const editable = isEditable(state)
  // A draft for an older revision keeps its text; its picks answered other options.
  const picked = state === UPDATED ? [] : (answer?.selected || [])
  // A pressed restart says so in its option's place, so nothing moves.
  const restartOption = {
    ...RESTART_OPTION,
    ...(state === RESTART_PRESSING || entry.restartStatus === RESTART_PRESSING ? { description: 'Requesting the restart…' } : {}),
    ...(state === RESTART_REQUESTED || entry.restartStatus === RESTART_REQUESTED
      ? { description: 'Requested. Restarts once work finishes.' } : {}),
    ...(restartedNote(entry) ? { description: restartedNote(entry) } : {}),
  }
  const options = request.kind === 'restart' ? [restartOption] : (request.options || [])
  const role = request.kind === 'question' && request.multiple ? 'checkbox' : 'radio'
  const spent = (state === SENT || state === SENDING) && !(files?.length)
  // A reply set aside, when there is one: typed text or files beside a pick.
  const aside = Boolean(entry.replyAside) && editable && Boolean(answer?.text || files?.length)
  const replyOn = Boolean(answer?.text) && !aside
  return (
    <>
      {!nested && entryHead(entry)}
      {!nested && <div className="qcard__text" id={textId}><StandardMarkdown text={prompt} literalTags onInternalNav={onInternalNav} /></div>}
      {!nested && request.context && <div className="owner-requests__context">{contextText(request)}</div>}
      {!nested && requestChanges(request)}
      {!nested && requestLinks(links, onInternalNav)}
      {/* Several answers can be chosen: said once, in the context's style,
          and shown in the record too, so the entry keeps its height. The
          checkboxes' own role already tells assistive technology. */}
      {role === 'checkbox' && options.length > 0 && (
        <div className="owner-requests__context owner-requests__hint">Select all that apply</div>
      )}
      {options.length > 0 && (
        <div className="qcard__opts" role={role === 'checkbox' ? 'group' : 'radiogroup'} aria-labelledby={textId}>
          {options.map((option, index) => {
            const shown = shownOptionLabel(option.label)
            const tags = [
              shown.recommended && 'Recommended',
              suggested && [option.label, shown.label].includes(suggested.label) && `Suggested by ${suggested.by || 'the app'}`,
            ].filter(Boolean)
            return optionRow({
              rowKey: option.id,
              rowClass: 'owner-requests__opt',
              label: shown.label,
              tag: tags.join(' · '),
              number: index + 1,
              description: option.description,
              descriptionId: `${textId}-opt${option.id}`,
              role,
              active: picked.includes(option.id),
              dimmed: !editable && !picked.includes(option.id),
              inactive: !editable,
              selectionRef,
              onPick: () => dispatch({ type: 'pick', request, optionId: option.id }),
              onInternalNav,
            })
          })}
        </div>
      )}
      {request.kind === 'restart' && entry.note && (
        <div className="qcard__action-status" role="status">{PRESS_NOTES[entry.note]}</div>
      )}
      {/* Where a pick and the reply exclude each other, a pick sets the
          reply aside: it stays, muted and struck, and is not sent. */}
      <div className={`qcard__answer-row owner-requests__own${replyOn ? ' owner-requests__own--on' : ''}${aside ? ' owner-requests__own--aside' : ''}`}
        title={aside ? ASIDE_NOTE : undefined}>
        {options.length > 0 && numberMark({ number: options.length + 1, role, active: replyOn })}
        <div className={`qcard__composer${replyOn ? ' qcard__composer--active' : ''}`}>
          {withFiles && (
            <div className="qcard__answer-files" role="group" aria-label="Files for this answer">
              {/* Sent, the same cards without their remove, so nothing moves. */}
              {editable
                ? <FileChips files={files} onRemove={onRemoveFile} chatId={chatId} disabled={locked} />
                : <FileChips files={sentFileChips(files)} chatId={chatId} readOnly />}
            </div>
          )}
          <CustomAnswerArea
            answered={!editable}
            canSubmit={canSubmit}
            placeholder={request.kind === 'restart' ? 'Or tell me what you’d like to do instead…'
              : request.kind === 'approval' || request.kind === 'edit_mode' ? 'Or reply without deciding…'
                : options.length ? 'Something else…' : 'Type your answer…'}
            onChange={text => dispatch({ type: 'type', request, text })}
            onPasteFiles={withFiles && editable && !locked ? onPasteFiles : undefined}
            onSubmitShortcut={onSubmitShortcut}
            questionTextId={textId}
            description={aside ? ASIDE_NOTE : undefined}
            value={answer?.text || ''}
          />
        </div>
        {/* The paperclip keeps its place once sent, so the row never moves;
            sent with no file it is not drawn and hidden from assistive tech
            (inert, it is already out of the tab order), so it never reads as
            one still to press. It is the label of the chat's file input, so
            a click opens the chooser natively; the control's props say how
            (ownerAnswerFiles). */}
        {withFiles && (
          <label className={`qcard__attach${spent ? ' qcard__attach--spent' : ''}`}
            aria-label="Attach a photo or file to your answer to:"
            aria-labelledby={`${textId}-attach ${textId}`} id={`${textId}-attach`}
            title="Attach a photo or file" aria-hidden={spent || undefined}
            {...(attachControl?.({ requestId: entry.id, revision: request.revision }, { disabled: !editable || locked })
              || { 'aria-disabled': 'true' })}>
            <Paperclip width={18} height={18} aria-hidden="true" />
          </label>
        )}
      </div>
      {pickerClosed && withFiles && editable && !locked
        ? <div className="qcard__action-status owner-requests__attach-note" role="status">{PICKER_CLOSED_NOTE}</div>
        : null}
    </>
  )
}

/**
 * A secret: its sealed fields with their own Enter securely and Cancel. The
 * values live only in the uncontrolled inputs until submit takes and clears
 * them, and go only to the secure endpoint, bound to the revision shown.
 */
export function SecretEntry({ chatId, entry, onDone }) {
  const { request, state } = entry
  const secure = request.secure_input || {}
  const fields = secure.fields || []
  const titleId = useId()
  const open = state === SECRET_OPEN
  const readSavedState = () => api.secureInputs.savedState(chatId, request.id)
    .then(response => jsonOrThrow(response, 'Could not check secure input'))
    .then(result => { if (result.status && result.status !== 'pending') onDone(result.status) })
    .catch(() => {})
  const { formRef, submitting, cancelling, error, submit, cancel } = useSecureSubmission({
    chatId, requestId: request.id, fields, revealFlag: false, open,
    shown: { request_revision: request.revision },
    onStatus: onDone,
    describeError: secretError,
    // Never resent: after a failure with no verdict, read what was recorded.
    afterFailure: failure => {
      const status = Number(failure?.status)
      if (!status || status >= 500) return readSavedState()
    },
  })
  const status = state === SECRET_CONSUMING ? 'consuming' : entry.secretStatus
  return (
    <>
      <div className="qcard__header owner-requests__secret-head">
        <span className="secure-card__receipt-lock" aria-hidden="true" />
        Secure input
      </div>
      <div className="qcard__text" id={titleId}>{secure.title || request.prompt}</div>
      {open && (secure.description || request.context) && (
        <div className="owner-requests__context">{secure.description || request.context}</div>
      )}
      {open ? (
        <form ref={formRef} className="secure-card__form" autoComplete={secureFormAutoComplete(fields)} aria-labelledby={titleId} onSubmit={submit}>
          <SecureFields fields={fields} disabled={submitting || cancelling} />
          {error && <p className="secure-card__error" role="alert">{error}</p>}
          <div className="secure-card__actions">
            <button className="secure-card__submit" type="submit" disabled={submitting || cancelling}>
              {submitting ? 'Entering…' : 'Enter securely'}
            </button>
            <button className="secure-card__cancel" type="button" onClick={cancel} disabled={submitting || cancelling}>
              {cancelling ? 'Cancelling…' : 'Cancel'}
            </button>
          </div>
        </form>
      ) : (
        <>
          <SecureReceipts fields={fields} status={status} />
          {SECRET_STATUS[status] && <p className="owner-requests__context" role="status">{SECRET_STATUS[status]}</p>}
        </>
      )}
    </>
  )
}

/**
 * The record an answer leaves where its block was answered: the answered
 * entries as they were sent, read-only, in the block's own layout (the picks
 * marked, the typed reply in its box, the files under it). The rest of the
 * block is not drawn here; each unanswered question keeps its one trace at the
 * reply that first asked it. `answers` and `attachments` are a hidden request
 * continuation's `owner_answers` and `attachments`. Memoized: a chat with many
 * answers holds many of these, and the chat renders on every written word.
 */
export const AnsweredBlock = memo(function AnsweredBlock({ answers, attachments = [], chatId, onInternalNav }) {
  const baseId = useId()
  const selectionRef = useRef(null)
  const details = useChecklistDetails(chatId)
  const view = answeredBlockView(answers, attachments)
  const checklist = approvalChecklist(view.entries)
  // A record saved before answers carried the question as it was asked has
  // no option rows and was never this block greyed in place: it is drawn
  // compactly, the question and the reply, with no foot to hold a size.
  const bare = !(Array.isArray(answers) ? answers : []).some(item => item && typeof item.asked === 'object' && item.asked)
  // A closure without an answer leaves only its trace at the asking reply.
  if (!view.entries.length) return null
  return (
    <section className={`qcard qcard--grouped owner-requests owner-requests--record${bare ? ' owner-requests--record-bare' : ''}`} aria-label="Your answers">
      <div className="qcard__questions">
        {view.entries.flatMap(entry => [
          entry === checklist[0] && checklistHead({ checklist }),
          <div key={entry.id} className={entryClass(entry, checklist)} data-request-id={entry.id} data-state={SENT}>
            {isSetCard(entry.request)
              ? <PullSetRecord entry={entry} textId={`${baseId}-${entry.index}`} />
              : entry.request.kind === 'secret'
              ? (
                <>
                  <div className="qcard__header owner-requests__secret-head">
                    <span className="secure-card__receipt-lock" aria-hidden="true" />
                    Secure input
                  </div>
                  <div className="qcard__text">{entry.request.prompt}</div>
                  {entry.answer.text && <p className="owner-requests__context" role="status">{entry.answer.text}</p>}
                </>
              )
              : (checklist.includes(entry) ? checklistEntry : answerEntry)({
                  entry,
                  details,
                  textId: `${baseId}-${entry.index}`,
                  selectionRef,
                  dispatch: () => {},
                  canSubmit: false,
                  onInternalNav,
                  chatId,
                  locked: true,
                  withFiles: takesFiles(entry.request),
                })}
          </div>,
        ])}
      </div>
      {/* The block's own foot as it was once sent, so the record is the
          block greyed, at the same size. */}
      {!bare && !view.entries.every(entry => isSetCard(entry.request)) && (
        <div className="owner-requests__foot">
          <button type="button" className="qcard__submit" disabled>Submitted</button>
        </div>
      )}
    </section>
  )
})

const TRACE_KIND_NAMES = { approval: 'Approval', restart: 'Restart', secret: 'Secure input' }

// What the server records for a guarded action the owner's words approved (owner_input_requests.OWNER_MESSAGE_APPROVED).
const APPROVED_IN_MESSAGE = 'Approved in your message'

// What the owner's words did. An approval they answered names the option they
// chose, without the approval tick: it may be the one that says no, and only
// its label tells.
function messageOutcome({ kind, selected: [chosen] }) {
  if (kind === 'edit_mode') return { icon: 'approved', outcome: chosen }
  return chosen === APPROVED_IN_MESSAGE ? { icon: 'approved', outcome: 'You approved' }
    : { icon: 'ask', outcome: `You answered \u201c${chosen}\u201d` }
}

/**
 * An approval the owner settled in words they typed: one quiet line naming
 * the action and what they decided, with their words on request. Nothing was
 * tapped, so it is not drawn as an answered block; one message can cover
 * several actions, and its words would repeat under each. Leave to change
 * Möbius counts in this chat only, so its line says that instead.
 */
export function MessageApprovalRecord({ chatId, rowKey, answers }) {
  const [open, setOpen] = useDisclosureState(chatId, rowKey)
  const detailId = useId()
  return (
    <li className="chat__msg chat__msg--assistant owner-requests-row owner-requests-row--aside owner-requests-row--approved" data-key={rowKey}>
      {answers.map(answer => ({ answer, ...messageOutcome(answer) })).map(({ answer, icon, outcome }, i) => (
        <div key={answer.key || i} className="chat__tool chat__tool--done chat__tool--compact owner-requests__unanswered">
          <button type="button" className="chat__tool-header" aria-expanded={open} aria-controls={`${detailId}-${i}`}
            onClick={event => {
              preserveTogglePosition(event.currentTarget)
              setOpen(value => !value)
            }}>
            <span className="chat__tool-icon" data-tool-kind={icon} aria-hidden="true"><ActivityTypeIcon kind={icon} /></span>
            <span className="chat__tool-name">{outcome}: {answer.prompt}</span>
          </button>
          <p id={`${detailId}-${i}`} className="owner-requests__approved-words" hidden={!open}>
            In your message: {answer.text}
          </p>
        </div>
      ))}
    </li>
  )
}

// The chat collects these per render; only what they say counts.
const sameAsked = (a, b) => a === b || (a?.length === b?.length
  && a.every((item, i) => item.id === b[i].id && item.kind === b[i].kind && item.prompt === b[i].prompt))

/**
 * The quiet, read-only mark a question leaves at the reply that first asked
 * it, once its open block is no longer drawn there: one short line per prompt
 * in the tool-call style, always under its own "Asked …" header with the
 * question icon, even at a reply whose own ask step line shows (unlabelled,
 * the lines read as stray text in a long reply).
 * `asked` is a list of askedItem values; `rowKey` keys it among the
 * transcript's rows.
 */
export const AsideTrace = memo(function AsideTrace({ chatId, rowKey, asked }) {
  const [open, setOpen] = useDisclosureState(chatId, rowKey)
  const detailId = useId()
  if (!asked?.length) return null
  // The heading names the kind of request; mixed lines name their own.
  const mixed = new Set(asked.map(item => item.kind)).size > 1
  const icon = ownerAskedIcon(asked)
  return (
    <li className="chat__msg chat__msg--assistant owner-requests-row owner-requests-row--aside" data-key={rowKey}>
      <div className="chat__tool chat__tool--done chat__tool--compact">
        <button type="button" className="chat__tool-header" aria-expanded={open} aria-controls={detailId}
          onClick={event => {
            preserveTogglePosition(event.currentTarget)
            setOpen(value => !value)
          }}>
          <span className="chat__tool-icon" data-tool-kind={icon} aria-hidden="true"><ActivityTypeIcon kind={icon} /></span>
          <span className="chat__tool-name">{ownerAskedHeading(asked)}</span>
        </button>
        <ul id={detailId} className="owner-requests__trace-list" hidden={!open}>
          {asked.map(item => <li key={item.id} title={item.prompt}>
            {mixed && TRACE_KIND_NAMES[item.kind] && <span className="owner-requests__trace-kind">{TRACE_KIND_NAMES[item.kind]} · </span>}
            {item.prompt}
          </li>)}
        </ul>
      </div>
    </li>
  )
}, (before, after) => before.chatId === after.chatId && before.rowKey === after.rowKey
  && sameAsked(before.asked, after.asked))
