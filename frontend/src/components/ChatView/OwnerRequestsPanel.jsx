/* The chat's open owner requests as one block in the conversation, and the read-only record of it an answer leaves where it was asked. */

import { useCallback, useEffect, useId, useLayoutEffect, useReducer, useRef, useState } from 'react'
import { Paperclip } from '@openai/apps-sdk-ui/components/Icon'
import { api, jsonOrThrow } from '../../api/client.js'
import { getOnlineSnapshot } from '../../lib/connectivityStore.js'
import { StandardMarkdown } from './markdown/BlockRenderer.jsx'
import { CustomAnswerArea } from './QuestionCard.jsx'
import FileChips from './FileChips.jsx'
import useFileUpload from './useFileUpload.js'
import { APPROVAL_LABEL, numberMark, optionRow } from './optionRow.jsx'
import { ActivityTypeIcon } from './ActivityLineHeader.jsx'
import { ownerAskedHeading, ownerAskedIcon } from './toolActivityLabel.js'
import { SecureFields, SecureReceipts, secureFormAutoComplete, useSecureSubmission } from './SecureInputCard.jsx'
import { readOwnerRequestDrafts, writeOwnerRequestDrafts } from './questionDraft.js'
import {
  CHANGED, DRAFTED, RESTART_OPTION, RESTART_PRESSING, RESTART_REQUESTED, SECRET_CONSUMING, SECRET_OPEN, SENDING, SENT,
  UPDATED, answerAttachments, answerItems, answeredBlockView, asideReply, heldAnswerCids, initialOwnerRequestsLocal, isEditable,
  isRestartPress, ownerRequestsReducer, ownerRequestsView, rescuedDrafts, sentPart, shownOptionLabel, takesFiles, withLingering,
} from './ownerRequests.js'
import './QuestionCard.css'
import './OwnerRequestsPanel.css'

// The panel row's transcript key: never a message id or cid.
export const OWNER_REQUESTS_ROW_KEY = 'owner-requests'
// Fixed copy only: server text never reaches the panel.
const SUBMIT_ERRORS = {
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

function newCid() {
  return typeof crypto !== 'undefined' && crypto.randomUUID
    ? crypto.randomUUID()
    : `cid-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`
}

/**
 * `requests` is the chat's shown `owner_requests`; `phase` names whether an
 * agent turn is running. `onSubmitAnswers({answers, attachments, cid})` and
 * `onPressRestart(entry)` reach the server and throw on failure;
 * `onPressRestart` reads the chat once after a failure and throws with
 * `pressOutcome` set to what that read showed.
 *
 * Where the block sits is the chat's choice; it tells the chat
 * `onEngagedChange(engaged)` whether the owner is in it (focus inside, or a
 * press held on it), so it is never moved under them, and
 * `onHeldAnswers(cids)` which submissions it still shows as sent, so their
 * records do not show twice. `onRescue({text, files, focus})` takes what the
 * owner had typed or attached for an entry closed by anything but their own
 * submit here (another tab or participant, the agent), so nothing typed is
 * dropped with it; `focus` is whether the owner was in that entry.
 * `onConfirmClosed()` asks the chat to read its open requests once, when an
 * entry with such text left the list, before that text is moved.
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
 * Submit reading "Submitted"; `reserveOpenSlots` while the owner's own partial
 * answer waits for the reply's first text, when each hidden entry keeps its
 * measured height. Drafts, picks and files stay as they were for when the
 * block is live again. `holdFootprint` keeps the block's measured height
 * through that answer turn. `placementHidden` draws nothing (a detached older
 * history window) while keeping the panel's state.
 *
 * `onSubmitAccepted(focusedUnanswered)` reports an accepted Submit and whether
 * the owner is still in an unanswered entry; `onHandoffMeasure(height)`
 * reports, at Submit, the list's content height the chat holds as its floor
 * until the reply's first text, and `null` when Submit is refused.
 *
 * `onMute({ muted, requests })` mutes or unmutes the open requests at the
 * revisions shown and throws on failure: they stop (or start again) needing
 * the owner, and nothing about them changes here. Each request says whether
 * it is muted (`request.muted`); a new or reworded one is not.
 */
export default function OwnerRequestsPanel({
  chatId, requests, requestsVersion = 0, projectionSerial = 0, confirmedClosed = null, hidden = false, placementHidden = false, phase, presentation = null, holdFootprint = false, onHandoffMeasure, onSubmitAnswers, onPressRestart, onMute, onInternalNav,
  onEngagedChange, onSubmitAccepted, onHeldAnswers, onRescue, onConfirmClosed, attachControl, attachRef, attachClosedAtOnce,
  rowNodeRef,
  recordedRestarts = [],
}) {
  const [saved] = useState(() => {
    const { drafts, files } = readOwnerRequestDrafts(chatId)
    return { drafts, files: files.map((file, index) => ({ ...file, id: `restored-${index}-${file.name}` })) }
  })
  const [local, dispatch] = useReducer(ownerRequestsReducer, saved, ({ drafts, files }) => initialOwnerRequestsLocal(drafts, files))
  // The composer's upload path; each chip's group is the request it answers.
  const filesRef = useRef(saved.files)
  const { addFiles, removeFile, restoreFiles, releaseFiles } = useFileUpload({
    chatId,
    initialFiles: saved.files,
    onFilesChange: files => { filesRef.current = files; dispatch({ type: 'files', files }) },
  })
  // Why files offered to an answer were not all attached, shown until the next attach.
  const [fileNote, setFileNote] = useState('')
  // A mute or unmute on its way: the control waits for the server's answer;
  // one that failed says so under the foot until the next press.
  const [muting, setMuting] = useState(false)
  const [muteFailed, setMuteFailed] = useState(false)
  const selectionRef = useRef(null)
  const panelId = useId()
  // Before paint, so a turn's end never shows sent entries both here and in
  // their record.
  const phaseKind = phase?.kind ?? 'idle'
  useLayoutEffect(() => { dispatch({ type: 'turn', active: phaseKind === 'running' }) }, [phaseKind])
  const heldCids = heldAnswerCids(local).join('\n')
  useLayoutEffect(() => { onHeldAnswers?.(heldCids ? heldCids.split('\n') : []) }, [heldCids]) // eslint-disable-line react-hooks/exhaustive-deps -- reported per change
  // Whether the owner is in the block: focus inside it, or a press held on it.
  const rowRef = useRef(null)
  const [submittedHeight, setSubmittedHeight] = useState(null)
  const publishRow = useCallback(node => { rowRef.current = node; rowNodeRef?.(node) }, [rowNodeRef])
  const pressRef = useRef(false)
  const releasePressRef = useRef(null)
  const deferredBlurRef = useRef(null)
  const engagedRef = useRef(false)
  const focusedEntryRef = useRef(null)
  const aside = Boolean(presentation?.aside)
  const asideRef = useRef(aside)
  asideRef.current = aside
  // A block stepped aside holds nothing the owner is in.
  const reportEngaged = () => {
    const engaged = !asideRef.current && (pressRef.current || Boolean(rowRef.current?.contains?.(document.activeElement)))
    if (engaged === engagedRef.current) return
    engagedRef.current = engaged
    onEngagedChange?.(engaged)
  }
  useLayoutEffect(() => { reportEngaged() }, [aside]) // eslint-disable-line react-hooks/exhaustive-deps -- re-judged when it steps aside or back
  useEffect(() => () => {
    if (deferredBlurRef.current) clearTimeout(deferredBlurRef.current)
    releasePressRef.current?.()
    if (engagedRef.current) onEngagedChange?.(false)
  }, []) // eslint-disable-line react-hooks/exhaustive-deps -- on unmount only
  const onRowFocus = event => {
    focusedEntryRef.current = event.target?.closest?.('[data-request-id]')?.dataset?.requestId || null
    reportEngaged()
  }
  // Leaving the window keeps focus where it was; only a real move away counts.
  const onRowBlur = event => {
    if (rowRef.current?.contains(event.relatedTarget)) return
    if (deferredBlurRef.current) clearTimeout(deferredBlurRef.current)
    deferredBlurRef.current = setTimeout(() => {
      deferredBlurRef.current = null
      if (!rowRef.current?.contains(document.activeElement)) focusedEntryRef.current = null
      reportEngaged()
    }, 0)
  }
  const onRowPointerDown = () => {
    pressRef.current = true
    reportEngaged()
    const release = () => {
      window.removeEventListener('pointerup', release, true)
      window.removeEventListener('pointercancel', release, true)
      releasePressRef.current = null
      pressRef.current = false
      reportEngaged()
    }
    releasePressRef.current?.()
    releasePressRef.current = release
    window.addEventListener('pointerup', release, true)
    window.addEventListener('pointercancel', release, true)
  }
  useEffect(() => { writeOwnerRequestDrafts(chatId, { drafts: local.drafts, files: local.files }) }, [chatId, local.drafts, local.files])
  // A press an answer's record in the conversation now shows leaves the
  // block, so it is drawn once and reads as it stands there.
  const recordedKey = recordedRestarts.join(' ')
  useEffect(() => {
    if (recordedRestarts.length) dispatch({ type: 'recorded', ids: recordedRestarts })
  }, [recordedKey, local.held]) // eslint-disable-line react-hooks/exhaustive-deps -- judged per recorded set and press
  // A request this panel showed that left the open list closed elsewhere
  // (answered in another tab or by another participant, withdrawn or
  // resolved by the agent) goes once two lists in a row lack it, so one late
  // or racing snapshot cannot drop a live draft. One with text or files the
  // owner typed or attached stays on the block meanwhile, still editable,
  // and the chat is asked to read the list once (`onConfirmClosed`); once
  // closed, that text and those files move to the message box. Never on a
  // list that is only `hidden` by a barring card, and never for the owner's
  // own submission whose response was lost (it most likely landed).
  const shownRef = useRef(new Map())
  const checkingRef = useRef(new Map())
  const failedCheckRef = useRef(new Map())
  const seenFailureRef = useRef(null)
  const [lingering, setLingering] = useState(() => new Map())
  // Files still uploading for a closed request: moved when they land.
  const rescueGroupsRef = useRef(new Set())
  const restoredDraftsCheckedRef = useRef(false)
  // Both a live closure and a first authoritative projection after remount
  // use the same rescue-before-delete path. Choices alone are discarded.
  const rescueClosed = ids => {
    if (!ids.length) return
    const rescue = rescuedDrafts(ids.filter(id => !(local.unsent[id] && local.unsent[id] === local.drafts[id])), local.drafts, filesRef.current)
    if (rescue.ids.length) {
      const active = typeof document === 'undefined' ? null : document.activeElement
      const focus = rescue.ids.includes(focusedEntryRef.current) && (!active || active === document.body)
      if (focus) focusedEntryRef.current = null
      onRescue?.({ text: rescue.text, files: rescue.files, focus })
      for (const file of rescue.waiting) rescueGroupsRef.current.add(file.group)
    }
    for (const id of ids) { shownRef.current.delete(id); checkingRef.current.delete(id); failedCheckRef.current.delete(id) }
    dispatch({ type: 'closed', ids })
    const dropped = new Set(ids)
    const kept = file => !dropped.has(file.group) || (rescueGroupsRef.current.has(file.group) && file.status === 'uploading')
    if (filesRef.current.some(file => !kept(file))) restoreFiles(filesRef.current.filter(kept))
  }
  useLayoutEffect(() => {
    // A barring card hides the list but never confirms closure.
    if (hidden) { checkingRef.current.clear(); failedCheckRef.current.clear(); setLingering(prev => (prev.size ? new Map() : prev)); return }
    if (confirmedClosed?.failed && confirmedClosed !== seenFailureRef.current && confirmedClosed.chatId === chatId) {
      seenFailureRef.current = confirmedClosed
      for (const id of checkingRef.current.keys()) failedCheckRef.current.set(id, confirmedClosed.serial)
      checkingRef.current.clear()
    }
    const list = (requests || []).filter(request => request?.id)
    const open = new Set(list.map(request => request.id))
    list.forEach((request, index) => {
      shownRef.current.set(request.id, { request, index, version: requestsVersion })
      checkingRef.current.delete(request.id)
      failedCheckRef.current.delete(request.id)
    })
    const gone = [...shownRef.current.keys()].filter(id => !open.has(id) && !local.held[id])
    // Picks, as well as text and files, stay editable until an authoritative
    // version confirms closure; only text and files need composer rescue.
    const protectedIds = new Set(gone.filter(id => (local.drafts[id] || filesRef.current.some(file => file.group === id))
      && !(local.unsent[id] && local.unsent[id] === local.drafts[id])))
    const confirmedIds = confirmedClosed?.chatId === chatId && Number.isInteger(confirmedClosed.version)
      && confirmedClosed.version >= requestsVersion ? new Set(confirmedClosed.ids) : null
    const closed = gone.filter(id => !protectedIds.has(id) || (confirmedIds && !confirmedIds.has(id)
      && confirmedClosed.version >= (checkingRef.current.get(id) ?? 0)
      && confirmedClosed.version > (shownRef.current.get(id)?.version ?? 0)))
    const waiting = gone.filter(id => protectedIds.has(id) && !closed.includes(id))
    const ready = id => !checkingRef.current.has(id)
      && projectionSerial > (failedCheckRef.current.get(id) ?? -1)
    const needConfirm = waiting.some(ready)
    for (const id of waiting) if (ready(id)) checkingRef.current.set(id, requestsVersion)
    const nextLingering = new Map(waiting.map(id => [id, shownRef.current.get(id)]))
    setLingering(prev => (prev.size === nextLingering.size && [...prev.keys()].every(id => nextLingering.has(id)) ? prev : nextLingering))
    if (needConfirm) onConfirmClosed?.()
    if (!closed.length) return
    rescueClosed(closed)
  }, [requests, requestsVersion, projectionSerial, confirmedClosed, hidden]) // eslint-disable-line react-hooks/exhaustive-deps -- judged per authoritative projection
  // A remount may restore drafts for requests closed while this chat was
  // away. Do not revive those choices in a later request with the same key.
  useLayoutEffect(() => {
    if (restoredDraftsCheckedRef.current || !projectionSerial || hidden) return
    restoredDraftsCheckedRef.current = true
    const open = new Set((requests || []).map(request => request.id))
    const stale = [...new Set([...Object.keys(local.drafts), ...filesRef.current.map(file => file.group)])]
      .filter(id => id && !open.has(id) && !shownRef.current.has(id))
    rescueClosed(stale)
  }, [projectionSerial, hidden, requests]) // eslint-disable-line react-hooks/exhaustive-deps -- one authoritative check after hydration
  useLayoutEffect(() => {
    if (!rescueGroupsRef.current.size) return
    const groups = rescueGroupsRef.current
    const landed = local.files.filter(file => groups.has(file.group) && file.status === 'done')
    const settled = local.files.filter(file => groups.has(file.group) && file.status !== 'uploading')
    if (!settled.length) return
    if (landed.length) onRescue?.({ text: '', files: landed, focus: false })
    for (const group of groups) if (!local.files.some(file => file.group === group && file.status === 'uploading')) groups.delete(group)
    restoreFiles(filesRef.current.filter(file => !settled.includes(file)))
  }, [local.files]) // eslint-disable-line react-hooks/exhaustive-deps -- judged per upload change
  // Focus can leave without a blur: the entry or the whole block it was in
  // left the page. Then the owner is no longer in the block.
  useLayoutEffect(() => {
    if (!engagedRef.current || pressRef.current || typeof document === 'undefined') return
    if (!rowRef.current?.contains?.(document.activeElement)) reportEngaged()
  })
  const view = ownerRequestsView(withLingering(requests, lingering), local)
  const { submit } = view

  // The server bounds one submission's files: count those of open entries,
  // not of a request no longer shown (closed elsewhere, or hidden while a
  // barring card is pending, when they must survive its return).
  function fileRoom() {
    const open = new Set(view.entries.filter(entry => isEditable(entry.state)).map(entry => entry.id))
    return Math.max(0, MAX_ANSWER_FILES - filesRef.current.filter(file => open.has(file.group)).length)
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
  // ChatView owns which entries remain live and which are hidden by this
  // answer turn. A hidden middle entry keeps only its measured, inert slot
  // until first text, so answered entries below it cannot jump upward.
  const sentOnly = Boolean(presentation?.sentOnly)
  const reserveOpenSlots = Boolean(presentation?.reserveOpenSlots)
  const entries = sentOnly ? view.entries.filter(entry => !foldsAside(entry)
    || (reserveOpenSlots && Number.isFinite(submittedHeight?.entries?.[entry.id]))) : view.entries
  if (placementHidden || !entries.length) return null

  async function submitAnswers() {
    if (!submit.ready) return
    const drafted = entries.filter(entry => entry.state === DRAFTED)
    const presses = drafted.filter(isRestartPress)
    const sending = drafted.filter(entry => !isRestartPress(entry))
    if (sending.length && !await sendAnswers(sending)) return
    // A picked Restart now is pressed through its own endpoint, once, and
    // only after the answers sent with it were accepted.
    for (const entry of presses) void pressRestart(entry)
  }

  async function sendAnswers(sending) {
    // Keep the entire old row slot until the continuing reply has text.
    onHandoffMeasure?.(listContentHeight(rowRef.current?.closest('.chat__list')))
    setSubmittedHeight({
      row: rowRef.current?.getBoundingClientRect().height || 0,
      card: rowRef.current?.querySelector('.owner-requests')?.getBoundingClientRect().height || 0,
      entries: Object.fromEntries([...(rowRef.current?.querySelectorAll('.owner-requests__entry[data-request-id]') || [])]
        .map(node => [node.dataset.requestId, node.getBoundingClientRect().height])),
    })
    const cid = local.cid || newCid()
    dispatch({ type: 'submit', entries: sending, cid })
    try {
      await onSubmitAnswers({ answers: answerItems(sending), attachments: answerAttachments(sending), cid })
      // Sent files now belong to their answers; the panel holds no chip of
      // them. A failed upload was not sent and keeps its chip.
      const sent = new Set(sending.flatMap(entry => sentPart(entry).files.filter(file => file.status === 'done').map(file => file.id)))
      // A reply set aside by a pick was not sent; it moves to the message
      // box rather than being lost with the entry.
      const aside = sending.map(asideReply).filter(Boolean)
      const moved = new Set(aside.flatMap(reply => reply.files.map(file => file.id)))
      releaseFiles(filesRef.current.filter(file => sent.has(file.id)))
      restoreFiles(filesRef.current.filter(file => !sent.has(file.id) && !moved.has(file.id)))
      dispatch({ type: 'submit_ok' })
      // Submit is a completed interaction, not a blur that should pin the
      // remaining requests for another grace interval. A genuinely focused
      // unanswered entry is the sole exception.
      const focusedUnanswered = Boolean(rowRef.current?.contains?.(document.activeElement)
        && view.entries.some(entry => !sending.some(sent => sent.id === entry.id)
          && document.activeElement?.closest?.('[data-request-id]')?.dataset?.requestId === entry.id))
      onSubmitAccepted?.(focusedUnanswered)
      if (!focusedUnanswered && engagedRef.current) {
        engagedRef.current = false
        onEngagedChange?.(false)
      }
      moveAside(aside)
      return true
    } catch (error) {
      onHandoffMeasure?.(null)
      dispatch({ type: 'submit_refused', code: refusalCode(error), requestIds: error?.detail?.request_ids })
      return false
    }
  }

  function moveAside(aside) {
    const text = aside.map(reply => reply.text).filter(Boolean).join('\n\n')
    const files = aside.flatMap(reply => reply.files)
    if (text || files.length) onRescue?.({ text, files, focus: false })
  }

  const heldHeight = submittedHeight && (local.submitting || holdFootprint) ? submittedHeight : null

  const showSubmit = submit.visible && (!sentOnly || entries.some(entry => entry.state === SENT || entry.state === SENDING))
  // Mute: the open entries shown here stop needing the owner, as one state
  // the server keeps per request and revision. Muted only while every one is.
  // It joins Submit's foot and never makes one: a block with nothing to
  // submit (a secure input alone) keeps its look and its size.
  const muteable = sentOnly || !onMute || !showSubmit ? [] : entries.filter(foldsAside)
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
    <button type="button" className="qcard__submit" disabled={sentOnly || !submit.ready} onClick={sentOnly ? undefined : submitAnswers}>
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
      dispatch({ type: 'press_failed', id: entry.id, outcome: error?.pressOutcome || 'offered' })
    }
  }

  return (
    // Keyed like a transcript row so the scroll controller can hold the
    // reader's place on it, by entry (data-anchor-entries): the entry worked
    // in, or the one at the top of the view.
    <li ref={publishRow} className="chat__msg chat__msg--assistant owner-requests-row" data-key={OWNER_REQUESTS_ROW_KEY} data-anchor-entries="" style={heldHeight ? { minHeight: heldHeight.row } : undefined}
      onFocus={onRowFocus} onBlur={onRowBlur} onPointerDown={onRowPointerDown}>
    <section className={`qcard qcard--grouped owner-requests${heldHeight ? ' owner-requests--held' : ''}`} aria-label="What the agent needs from you" style={heldHeight ? { minHeight: heldHeight.card } : undefined}>
      <div className="qcard__questions">
        {entries.map(entry => reserveOpenSlots && foldsAside(entry) ? (
          <div key={entry.id} className="qcard__q owner-requests__entry owner-requests__entry--reserved"
            data-request-slot={entry.id} aria-hidden="true" inert
            style={{ height: submittedHeight.entries[entry.id] }} />
        ) : (
          <div key={entry.id} className={`qcard__q owner-requests__entry owner-requests__entry--${entry.request.kind}`} data-request-id={entry.id} data-state={entry.state}
            data-scroll-anchor-key={`request:${entry.id}`}>
            {entry.request.kind === 'secret'
              ? <SecretEntry chatId={chatId} entry={entry} onDone={status => dispatch({ type: 'secret_done', entry, status })} />
              : answerEntry({
                  entry,
                  textId: `${panelId}-${entry.index}`,
                  selectionRef,
                  dispatch,
                  onSubmitShortcut: submitAnswers,
                  canSubmit: submit.ready,
                  onInternalNav,
                  chatId,
                  locked: local.submitting,
                  attachControl,
                  pickerClosed: attachClosedAtOnce?.requestId === entry.id && attachClosedAtOnce?.revision === entry.request.revision,
                  onPasteFiles: list => attach(list, entry.request),
                  onRemoveFile: removeFile,
                  withFiles: takesFiles(entry.request),
                })}
          </div>
        ))}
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

/** An entry still open, which a block stepped aside folds into its line. */
// The list's content height: the floor is applied as its min-height, which
// sizes the content box, so its padding and border are not part of it.
function listContentHeight(list) {
  if (!list) return null
  const style = getComputedStyle(list)
  const edges = ['paddingTop', 'paddingBottom', 'borderTopWidth', 'borderBottomWidth']
    .reduce((sum, name) => sum + (parseFloat(style[name]) || 0), 0)
  return Math.max(0, list.getBoundingClientRect().height - edges) || null
}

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
// What a pressed restart came to, as its record shows it once Möbius restarted.
const RESTARTED_NOTES = {
  activated: 'Möbius restarted',
  activation_uncertain: 'Restart not confirmed; the agent is checking the outcome',
}

function answerEntry({
  entry, textId, selectionRef, dispatch, onSubmitShortcut, canSubmit, onInternalNav,
  chatId, locked, attachControl, pickerClosed, onPasteFiles, onRemoveFile, withFiles,
}) {
  const { request, state, answer, files } = entry
  const editable = isEditable(state)
  // A draft for an older revision keeps its text; its picks answered other options.
  const picked = state === UPDATED ? [] : (answer?.selected || [])
  // A pressed restart says so in its option's place, so nothing moves.
  const restartOption = {
    ...RESTART_OPTION,
    ...(state === RESTART_PRESSING ? { description: 'Requesting the restart…' } : {}),
    ...(state === RESTART_REQUESTED || entry.restartStatus === RESTART_REQUESTED
      ? { description: 'Requested. Restarts once work finishes.' } : {}),
    ...(entry.restartStatus && RESTARTED_NOTES[entry.restartStatus] ? { description: RESTARTED_NOTES[entry.restartStatus] } : {}),
  }
  const options = request.kind === 'restart' ? [restartOption] : (request.options || [])
  const role = request.kind === 'question' && request.multiple ? 'checkbox' : 'radio'
  const spent = state === SENT && !(files?.length)
  // A reply set aside, when there is one: typed text or files beside a pick.
  const aside = Boolean(entry.replyAside) && editable && Boolean(answer?.text || files?.length)
  const replyOn = Boolean(answer?.text) && !aside
  return (
    <>
      {entryHead(entry)}
      <div className="qcard__text" id={textId}><StandardMarkdown text={request.prompt || ''} literalTags onInternalNav={onInternalNav} /></div>
      {request.context && <div className="owner-requests__context">{request.context}</div>}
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
            return optionRow({
              rowKey: option.id,
              label: shown.label,
              tag: shown.recommended ? 'Recommended' : '',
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
              : request.kind === 'approval' ? 'Or reply without deciding…'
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
 * continuation's `owner_answers` and `attachments`.
 */
export function AnsweredBlock({ answers, attachments = [], chatId, onInternalNav }) {
  const baseId = useId()
  const selectionRef = useRef(null)
  const view = answeredBlockView(answers, attachments)
  // A record saved before answers carried the question as it was asked has
  // no option rows and was never this block greyed in place: it is drawn
  // compactly, the question and the reply, with no foot to hold a size.
  const bare = !(Array.isArray(answers) ? answers : []).some(item => item && typeof item.asked === 'object' && item.asked)
  // A closure without an answer leaves only its trace at the asking reply.
  if (!view.entries.length) return null
  return (
    <section className={`qcard qcard--grouped owner-requests owner-requests--record${bare ? ' owner-requests--record-bare' : ''}`} aria-label="Your answers">
      <div className="qcard__questions">
        {view.entries.map(entry => (
          <div key={entry.id} className={`qcard__q owner-requests__entry owner-requests__entry--${entry.request.kind}`} data-request-id={entry.id} data-state={SENT}>
            {entry.request.kind === 'secret'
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
              : answerEntry({
                  entry,
                  textId: `${baseId}-${entry.index}`,
                  selectionRef,
                  dispatch: () => {},
                  canSubmit: false,
                  onInternalNav,
                  chatId,
                  locked: true,
                  withFiles: takesFiles(entry.request),
                })}
          </div>
        ))}
      </div>
      {/* The block's own foot as it was once sent, so the record is the
          block greyed, at the same size. */}
      {!bare && (
        <div className="owner-requests__foot">
          <button type="button" className="qcard__submit" disabled>Submitted</button>
        </div>
      )}
    </section>
  )
}

const TRACE_KIND_NAMES = { approval: 'Approval', restart: 'Restart', secret: 'Secure input' }

/**
 * The quiet, read-only mark a question leaves at the reply that first asked
 * it, once its open block is no longer drawn there: one short line per prompt
 * in the tool-call style. `asked` is a list of askedItem values; `rowKey` keys
 * it among the transcript's rows; `nativeHeader` drops the header when that
 * reply already shows its own owner_input activity row.
 */
export function AsideTrace({ rowKey, asked, nativeHeader = false }) {
  if (!asked?.length) return null
  // The heading names the kind of request; mixed lines name their own.
  const mixed = new Set(asked.map(item => item.kind)).size > 1
  const icon = ownerAskedIcon(asked)
  return (
    <li className={`chat__msg chat__msg--assistant owner-requests-row owner-requests-row--aside${nativeHeader ? ' owner-requests-row--detail' : ''}`} data-key={rowKey}>
      <div className="chat__tool chat__tool--done chat__tool--compact">
        {!nativeHeader && <div className="chat__tool-header">
          <span className="chat__tool-icon" data-tool-kind={icon} aria-hidden="true"><ActivityTypeIcon kind={icon} /></span>
          <span className="chat__tool-name">{ownerAskedHeading(asked)}</span>
        </div>}
        <ul className="owner-requests__trace-list">
          {asked.map(item => <li key={item.id} title={item.prompt}>
            {mixed && TRACE_KIND_NAMES[item.kind] && <span className="owner-requests__trace-kind">{TRACE_KIND_NAMES[item.kind]} · </span>}
            {item.prompt}
          </li>)}
        </ul>
      </div>
    </li>
  )
}
