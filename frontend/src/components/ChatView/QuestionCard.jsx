import DependencyBacklinks from './DependencyBacklinks.jsx'
import { InlineMarkdown, StandardMarkdown } from './markdown/BlockRenderer.jsx'
import { ChevronRight } from '@openai/apps-sdk-ui/components/Icon'
import { LocalAnswersContext } from './localAnswersContext.js'
import { ChatSurfaceHiddenContext } from './chatSurfaceHiddenContext.js'
import { useCallback, useContext, useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import './QuestionCard.css'
// A connected service's owner-only card borrows the owner-requests block's look.
import './OwnerRequestsPanel.css'
import {
  clearQuestionDraft,
  questionDraftKey,
  readQuestionDraft,
  writeQuestionDraft,
} from './questionDraft.js'
import {
  autoGrowTextarea,
  holdTextareaHeightForComposition,
  releaseTextareaCompositionHold,
  textareaUsesNativeSizing,
} from './composerTextareaSizing.js'
import { placeCaretAtTextEnd } from './composerFocusPolicy.js'
import { isInlineEditorSubmit, isPlainTextPasteShortcut } from './composerShortcuts.js'
import {
  assistantClipboardText,
  insertClipboardText,
  queueClipboardTextUndoably,
} from './markdownClipboard.js'
import { isTouchPrimary } from '../../lib/pointerPrimary.js'
import { getOnlineSnapshot } from '../../lib/connectivityStore.js'
import useFileUpload from './useFileUpload.js'
import { getAuthSessionCacheKey } from '../../api/client.js'
import FileChips from './FileChips.jsx'
import Attachments from './Attachments.jsx'
import { pastedFiles, filePasteNeedsDefaultPrevented } from './pasteUpload.js'
import { Paperclip } from '@openai/apps-sdk-ui/components/Icon'
import { ORPHANED_FILE_GROUP, fileBelongsToQuestion, fileQuestionTag, restoredQuestionFiles, resolveQuestionAnswer, questionOptionSubmission, unansweredQuestions } from './questionSubmission.js'
import {
  isRestartCardAction,
  restartCardStatusDetail,
  restartCardStatusLabel,
} from './restartCard.js'
import { questionActionCompleted } from './questionOpen.js'
import { KEY_ALLOW } from './keyRequestCardState.js'
import { earlyAnswerHint } from '../SettingsView/useKeyAnswerGuard.js'
import { keepTypingFocus } from '../../lib/softKeyboard.js'
import { APPROVAL_LABEL, optionRow } from './optionRow.jsx'


// The server's bound on one answer's files; checked here so the owner hears
// it when attaching rather than as a failed submit.
const MAX_ANSWER_FILES = 20


// The workspace keeps a chat mounted in both worlds (Standard and Builder), so
// one question card can have a live twin. The owner's in-progress answers and
// typed text are one record shared by both copies in memory, keyed by draft:
// a selection or keystroke in the copy on screen is already in the hidden
// twin, with no round-trip through storage (storage is only the durable
// backup, and may refuse writes). The twin's files are shared the same way,
// through useFileUpload's shareKey. The record is dropped once its last copy
// unmounts, so a later mount restores from the durable draft afresh.
const answerDrafts = new Map()

function answerDraft(draftKey, seed) {
  let draft = answerDrafts.get(draftKey)
  if (!draft) {
    const initial = seed()
    draft = {
      answers: initial.answers,
      otherTexts: initial.otherTexts,
      pending: null,
      committed: null,
      submitError: '',
      listeners: new Set(),
      mounts: 0,
    }
    answerDrafts.set(draftKey, draft)
  }
  return draft
}


function resizeCustomAnswer(textarea) {
  // The stylesheet owns the cap (whole lines of the card's text).
  autoGrowTextarea(textarea)
}


/**
 * A touch tap on an option while the owner is typing (in this card's reply box
 * or the composer) must not close the phone keyboard. Taking focus is what
 * dismisses it, so the press leaves focus where it is; the click still picks.
 * Mouse presses keep their default so description text stays selectable. The
 * same rule as the shell's logo tap and composer buttons. This stays with the
 * card: it is a capture-phase guard on the card's own options group, not a
 * change to the shared option renderer.
 *
 * Only while the keyboard is up (keepTypingFocus): Android keeps a field
 * focused after Back puts the keyboard away and raises it on the next tap
 * while that field is still focused.
 */
function keepTypingFocusOnOptions(event) {
  const active = document.activeElement
  if (active?.tagName === 'INPUT' || active?.tagName === 'TEXTAREA' || active?.isContentEditable) {
    keepTypingFocus(event)
  }
}


export function CustomAnswerArea({
  answered,
  canSubmit,
  disabled,
  placeholder,
  onChange,
  onSubmitShortcut,
  onPasteFiles,
  questionTextId,
  description,
  value,
}) {
  const id = useId()
  const textareaRef = useRef(null)
  const plainPasteRef = useRef(false)
  const pendingCaretRef = useRef(null)

  useLayoutEffect(() => {
    const textarea = textareaRef.current
    resizeCustomAnswer(textarea)
    const caret = pendingCaretRef.current
    pendingCaretRef.current = null
    if (caret !== null) {
      try { textarea?.setSelectionRange(caret, caret) } catch { /* detached */ }
    }
    // A description marks a reply set aside, drawn on one line: re-measured.
  }, [value, description])

  // Paste behaves as in the message composer: files attach, copied Möbius
  // text keeps its Markdown (plain with Cmd/Ctrl+Shift+V), and the insertion
  // stays undoable where the browser allows it.
  function handlePaste(e) {
    const preferPlainText = plainPasteRef.current
    plainPasteRef.current = false
    if (answered) return
    const files = onPasteFiles ? pastedFiles(e.clipboardData) : []
    if (files.length) {
      if (filePasteNeedsDefaultPrevented(e.clipboardData, files)) e.preventDefault()
      onPasteFiles(files)
      return
    }
    const text = assistantClipboardText(e.clipboardData, preferPlainText)
    if (text === null) return
    e.preventDefault()
    const { selectionStart, selectionEnd } = e.currentTarget
    const insertControlled = () => {
      const next = insertClipboardText(value, selectionStart, selectionEnd, text)
      pendingCaretRef.current = next.caret
      onChange(next.value)
    }
    if (!queueClipboardTextUndoably(e.currentTarget, text, insertControlled)) insertControlled()
  }

  // The final text can equal the last interim result, which changes no value,
  // so the measured fallback sizes the field again once the hold is off.
  function endComposition(e) {
    releaseTextareaCompositionHold(e.currentTarget)
    resizeCustomAnswer(e.currentTarget)
  }

  // The measured fallback also reacts to width: wrapping can add lines without
  // changing the answer value when a pane or device rotates.
  useEffect(() => {
    const textarea = textareaRef.current
    if (
      !textarea
      || textareaUsesNativeSizing()
      || typeof ResizeObserver === 'undefined'
    ) return undefined
    let lastWidth = -1
    const observer = new ResizeObserver(() => {
      const width = textarea.clientWidth
      if (width === lastWidth) return
      lastWidth = width
      resizeCustomAnswer(textarea)
    })
    observer.observe(textarea)
    return () => observer.disconnect()
  }, [])

  return (
    <textarea
      ref={textareaRef}
      className="qcard__input"
      data-chat-scroll-region
      data-chat-inline-editor="question-answer"
      id={id}
      aria-label="Custom answer for:"
      aria-labelledby={`${id} ${questionTextId}`}
      aria-description={description}
      placeholder={answered ? 'No custom answer' : (placeholder || 'Or type your own answer…')}
      autoComplete="off"
      rows={1}
      wrap="soft"
      value={value}
      onChange={e => onChange(e.target.value)}
      onPaste={handlePaste}
      onKeyUp={() => { plainPasteRef.current = false }}
      // Voice typing rewrites its whole phrase per interim result: the field
      // must not collapse between the removal and the replacement, or the
      // chat at its bottom bounces on every update.
      onCompositionStart={e => holdTextareaHeightForComposition(e.currentTarget)}
      onCompositionUpdate={e => holdTextareaHeightForComposition(e.currentTarget)}
      onCompositionEnd={endComposition}
      onBlur={endComposition}
      onFocus={e => placeCaretAtTextEnd(e.currentTarget)}
      readOnly={answered}
      disabled={disabled && !answered}
      onKeyDown={e => {
        plainPasteRef.current = isPlainTextPasteShortcut(e)
        // Let Enter stay a newline until every question is answered, so a
        // half-filled grouped card can still take multi-line custom text.
        if (!canSubmit) return
        if (isInlineEditorSubmit(e, { isTouchPrimary: isTouchPrimary() })) {
          e.preventDefault()
          onSubmitShortcut(e.currentTarget.closest('.qcard'), e)
        }
      }}
    />
  )
}


export default function QuestionCard({
  chatId,
  questions,
  questionId,
  answeredMap,
  neededBy = [],
  onInternalNav,
  platformAction,
  // An agent's key ask (KeyQuestionCard.jsx): the card answers the vault first.
  // It also brings what this card draws for it (`details`, `valueField`), so
  // the key vault's code loads only with a key card.
  keyCard = null,
  submittedOptions,
  attachments,
  onAnswer,
  onPrepareAnswer,
  onCancelAnswer,
  disabled,
  // Open, but only the chat's owner may answer it and a guest is looking: the
  // card says so and offers no reply.
  ownersToAnswer = false,
  // Callback ref that publishes this card's node to the "Möbius asked you
  // something — tap to answer" offscreen observer. Set only by the surface
  // rendering the answerable tail question, and only while the card is still
  // unanswered — the cue exists to send the owner back to a card that is
  // blocking the turn, and a submitted card no longer is. Because a live→
  // durable surface handoff remounts this component, the observer's target
  // has to come from here (the node's own render) rather than a lookup.
  pendingCardRef,
}) {
  // A chat id is not an authority: a shared-browser replacement can reuse it.
  // Keep the durable key stable inside the workspace-scoped storage (a draft
  // must survive refresh). Partition only the in-memory registries by the
  // non-secret generation, which advances when authority is replaced.
  const authority = getAuthSessionCacheKey()
  const durableDraftKey = questionDraftKey(chatId, questionId, questions)
  const draftKey = durableDraftKey && authority !== 'owner'
    ? `${durableDraftKey}:${encodeURIComponent(authority)}` : durableDraftKey
  const authorityIsCurrent = useCallback(() => getAuthSessionCacheKey() === authority, [authority])
  const cardId = useId()
  // The owner's answers and typed text are one in-memory record shared with
  // this card's twin in the other world. Resolve it from the draft key every
  // time, never a once-captured object, so a StrictMode remount or a changed
  // key converges both copies on the same record instead of splitting or
  // crossing. Without a key (no chat yet) the record is private to this copy.
  const privateDraftRef = useRef(null)
  const resolveDraft = useCallback(() => {
    if (draftKey == null) {
      if (!privateDraftRef.current) privateDraftRef.current = { answers: {}, otherTexts: {}, pending: null, committed: null, submitError: '', listeners: new Set(), mounts: 0 }
      return privateDraftRef.current
    }
    // Leaving a keyless identity retires its private record, so a later
    // keyless identity starts empty rather than resurrecting old input.
    privateDraftRef.current = null
    return answerDraft(draftKey, () => {
      const saved = readQuestionDraft(durableDraftKey)
      return { answers: saved.answers, otherTexts: saved.otherTexts }
    })
  }, [draftKey, durableDraftKey])
  // Cleanup only observes whether a submit still owns this key. It must not
  // recreate a retired draft from storage after the final card unmounts.
  const pendingDraft = useCallback(() => draftKey == null
    ? privateDraftRef.current?.pending
    : answerDrafts.get(draftKey)?.pending, [draftKey])
  const subscribeDraft = useCallback((notify) => {
    const live = resolveDraft()
    live.listeners.add(notify)
    return () => live.listeners.delete(notify)
  }, [resolveDraft])
  const answers = useSyncExternalStore(subscribeDraft, () => resolveDraft().answers, () => resolveDraft().answers)
  const otherTexts = useSyncExternalStore(subscribeDraft, () => resolveDraft().otherTexts, () => resolveDraft().otherTexts)
  const pendingSubmit = useSyncExternalStore(subscribeDraft, () => resolveDraft().pending, () => resolveDraft().pending)
  const committedSubmit = useSyncExternalStore(subscribeDraft, () => resolveDraft().committed, () => resolveDraft().committed)
  const sharedSubmitError = useSyncExternalStore(subscribeDraft, () => resolveDraft().submitError, () => resolveDraft().submitError)
  const setAnswers = useCallback((updater) => {
    const live = resolveDraft()
    live.answers = typeof updater === 'function' ? updater(live.answers) : updater
    for (const notify of live.listeners) notify()
  }, [resolveDraft])
  const setOtherTexts = useCallback((updater) => {
    const live = resolveDraft()
    live.otherTexts = typeof updater === 'function' ? updater(live.otherTexts) : updater
    for (const notify of live.listeners) notify()
  }, [resolveDraft])
  const mountedRef = useRef(false)
  // Keep the shared record alive while either copy is mounted; drop it once the
  // last one unmounts, so the next mount restores from the durable draft.
  useEffect(() => {
    mountedRef.current = true
    const live = resolveDraft()
    live.mounts += 1
    return () => {
      mountedRef.current = false
      live.mounts -= 1
      if (live.mounts <= 0 && !live.pending && draftKey != null && answerDrafts.get(draftKey) === live) answerDrafts.delete(draftKey)
    }
  }, [resolveDraft, draftKey])
  const submitting = Boolean(pendingSubmit)
  const [submitError, setSubmitError] = useState('')
  // Set by a tap on Submit while answers are missing: the unanswered
  // questions' hints turn to the accent colour so the gap is easy to find.
  const [showMissing, setShowMissing] = useState(false)
  // The submission lifecycle belongs to the draft identity. When the same card
  // is handed a different question, the submit state starts fresh, and this
  // live key lets an in-flight submit tell whether the card it started on is
  // still on screen before it touches any card state.
  const liveDraftKeyRef = useRef(draftKey)
  if (liveDraftKeyRef.current !== draftKey) {
    liveDraftKeyRef.current = draftKey
    setSubmitError('')
    setShowMissing(false)
  }
  const isLiveCard = () => mountedRef.current && liveDraftKeyRef.current === draftKey && authorityIsCurrent()
  const submitHintId = `qcard-submit-hint-${encodeURIComponent(draftKey)}`
  const pointerSelectionRef = useRef(null)
  const preparedSubmissionRef = useRef(null)
  const fileInputRef = useRef(null)
  // The restored seed belongs to the draft identity: when the same card is
  // handed a different question (its wrapper is keyed by block position, not
  // question id), re-read it for the new key so the new question's own files
  // seed its shared list instead of the previous question's.
  const initialFilesRef = useRef(null)
  const seedDraftKeyRef = useRef(null)
  if (initialFilesRef.current === null || seedDraftKeyRef.current !== draftKey) {
    seedDraftKeyRef.current = draftKey
    initialFilesRef.current = restoredQuestionFiles(readQuestionDraft(durableDraftKey).files, questions)
  }
  const attachTargetRef = useRef(null)
  // Both copies share one upload list per draft (shareKey): a file picked or
  // in flight in the copy on screen is already counted, pending and shown in
  // the hidden twin, so the per-card limit and the submit guard hold across
  // the two worlds rather than per copy. The list is restored from the durable
  // draft only when its first copy mounts. The shared list owns the per-card
  // cap and admits each selection against its live count, so concurrent picks
  // cannot both take the last slot; a full card shows this copy's own notice.
  const { files, getFiles, addFiles, removeFile, releaseSubmittedFiles, releaseIdleFiles, discardFiles } = useFileUpload({
    chatId,
    initialFiles: initialFilesRef.current,
    shareKey: draftKey,
    maxFiles: MAX_ANSWER_FILES,
    isLocked: () => !isLiveCard() || Boolean(resolveDraft().pending || resolveDraft().committed),
    isPendingSubmit: () => Boolean(pendingDraft()),
    onCapExceeded: () => setSubmitError(`Attach at most ${MAX_ANSWER_FILES} files to one card.`),
    onUploadSettled: settledFiles => {
      // The upload may finish after both worlds leave. Re-read the current
      // durable answers rather than saving this copy's stale render snapshot.
      // A discarded upload never reaches this callback.
      if (!draftKey || !authorityIsCurrent()) return
      const current = readQuestionDraft(durableDraftKey)
      writeQuestionDraft(durableDraftKey, { ...current, files: settledFiles })
    },
  })

  // The owner always sees the same answers in both worlds, so only the copy on
  // screen owns the durable write; the hidden twin's identical write is spared.
  const surfaceHidden = useContext(ChatSurfaceHiddenContext)
  const readyFiles = files.filter(file => file.status === 'done')
  // The cap (matching the server's per-submission limit) is enforced by the
  // shared upload list against its live count, not this copy's rendered one.
  function addAnswerFiles(list, question) {
    if (!isLiveCard()) return
    if (resolveDraft().pending || resolveDraft().committed) return
    return addFiles(list, question)
  }
  // Like the composer: wait for uploads in flight; a failed one shows its
  // error on the chip and is simply not sent.
  const pendingFiles = files.some(file => file.status === 'uploading')

  const localAnswers = useContext(LocalAnswersContext)
  const localAnswer = (localAnswers || []).find(record => (
    String(record.chatId) === String(chatId)
    && record.body?.question_id === questionId
  ))
  const actionStatusLabel = restartCardStatusLabel(platformAction)
  const actionStatusDetail = restartCardStatusDetail(platformAction)
  // A legacy Restart card reads back how it ended; it never takes an answer.
  const completedAction = questionActionCompleted(platformAction)
  const answered = Boolean(committedSubmit) || !!answeredMap || completedAction
  const locallyQueued = !answered && Boolean(localAnswer)
  const selectionLocked = answered || locallyQueued
  // The choice hint, paperclip, and Submit slot. A card first shown inactive
  // (history; a stopped or superseded question opened later) stays compact.
  // Once this mount has shown the card answerable, Stop or supersession only
  // makes those controls inert: removing them collapsed the card by ~80px
  // under the owner's eyes, and at the chat bottom the transcript slid down.
  // The flag only ever latches on, so an interrupted render can at worst keep
  // the inert controls; it can never hide them from a live card.
  const shownAnswerableRef = useRef(!disabled)
  if (!disabled) shownAnswerableRef.current = true
  const showsAnswerControls = answered || shownAnswerableRef.current
  const attachLocked = selectionLocked || submitting || disabled
  const displayAnswers = answeredMap || localAnswer?.body?.answers || committedSubmit?.answers || {}
  const grouped = questions.length > 1
  const restartAction = isRestartCardAction(platformAction)
  const writtenRestartAction = restartAction && platformAction?.version === 2
  const respondedRestartAction = (
    writtenRestartAction && platformAction?.status === 'responded'
  )
  // A key card takes only its choices: no typed reply and no files.
  // A connected service's card (Google's permission and held-action cards)
  // only the owner may answer: its listed choices only, drawn as an approval
  // entry of the owner-requests block (OwnerRequestsPanel.css). It waits
  // inside the turn, but reads as the chat's other requests do.
  const ownerOnly = Boolean(questions[0]?.owner_only)
  const choicesOnly = Boolean(ownerOnly || platformAction || keyCard)
  const chosenKeyOption = keyCard
    ? (questions[0]?.options || []).find(option => option.label === answers[questions[0]?.question])?.id
    : null

  // ChatView is keyed by chat, so switching away remounts this card. Keep an
  // unsubmitted selection in the same per-tab cache as composer drafts; the
  // owner can inspect another chat and return without rebuilding their answer.
  // Only a committed answer clears its draft. `disabled` is intentionally NOT
  // a clearing signal: during an offline reconnect the live/persisted render
  // sources can briefly hand off through a disabled card. Clearing there used
  // to erase the owner's selection precisely when the network returned.
  useEffect(() => {
    if (!authorityIsCurrent()) return
    if (committedSubmit) return
    if (answered) {
      clearQuestionDraft(durableDraftKey)
      // Files still held here were never sent from this tab. The server keeps
      // any another tab's answer claimed, so discarding them all is safe.
      if (files.length) discardFiles()
      return
    }
    if (surfaceHidden) return
    writeQuestionDraft(durableDraftKey, { answers, otherTexts, files })
  }, [draftKey, durableDraftKey, answers, otherTexts, files, answered, committedSubmit, discardFiles, surfaceHidden, authorityIsCurrent])

  const unanswered = unansweredQuestions(questions, answers, otherTexts, readyFiles)
  const allAnswered = unanswered.length === 0
  const canSubmit = allAnswered && !pendingFiles && !restartAction
    && (!keyCard || ['pending', 'denied', 'allowed', 'gone'].includes(keyCard.state) && keyCard.ready(chosenKeyOption))
  // Incomplete cards stay tappable to reveal the first missing answer. Pending
  // uploads alone still disable submission until their durable IDs arrive.
  const unansweredLook = !allAnswered && !pendingFiles && !restartAction
    && !selectionLocked
  const needsAnswers = unansweredLook && !disabled && !submitting
  // Quiet until a tap: the card shows no progress count up front.
  const submitHint = needsAnswers && showMissing
    ? 'Answer each question before submitting'
    : ''

  function showFirstUnanswered(questionCard) {
    setShowMissing(true)
    const index = questions.indexOf(unanswered[0])
    const node = questionCard?.querySelector(`[data-question-index="${index}"]`)
    if (!node) return
    const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches
    node.scrollIntoView?.({ block: 'center', behavior: reduce ? 'auto' : 'smooth' })
    node.querySelector('.qcard__opt-choice[tabindex="0"], textarea')?.focus({ preventScroll: true })
  }

  function selectOption(question, label) {
    if (!isLiveCard()) return
    if (selectionLocked || disabled || resolveDraft().pending) return
    const q = questions.find(qq => qq.question === question)
    if (!q?.multiSelect) {
      setOtherTexts(prev => ({ ...prev, [question]: '' }))
    }
    setAnswers(prev => {
      if (q?.multiSelect) {
        const current = prev[question] || []
        const arr = Array.isArray(current) ? current : [current]
        const next = arr.includes(label)
          ? arr.filter(l => l !== label)
          : [...arr, label]
        return { ...prev, [question]: next }
      }
      return { ...prev, [question]: label }
    })
  }

  function setOtherText(question, text) {
    if (!isLiveCard()) return
    if (resolveDraft().pending || resolveDraft().committed) return
    setOtherTexts(prev => ({ ...prev, [question]: text }))
    setAnswers(prev => {
      const q = questions.find(qq => qq.question === question)
      if (q?.multiSelect) {
        const current = prev[question] || []
        const arr = Array.isArray(current) ? current : [current]
        const withoutOther = arr.filter(label => label !== '__other__')
        return {
          ...prev,
          [question]: text.trim()
            ? [...withoutOther, '__other__']
            : withoutOther,
        }
      }
      return {
        ...prev,
        [question]: text.trim()
          ? '__other__'
          : (prev[question] === '__other__' ? '' : prev[question]),
      }
    })
  }

  const cancelPreparedSubmission = useCallback(() => {
    const prepared = preparedSubmissionRef.current
    preparedSubmissionRef.current = null
    if (prepared) onCancelAnswer?.(prepared)
  }, [onCancelAnswer])

  useEffect(() => () => cancelPreparedSubmission(), [cancelPreparedSubmission])

  useEffect(() => {
    // A remote answer, source replacement, or competing submission can make
    // the button inactive between press and click. Retire the provisional hold
    // immediately; there will be no answer handoff to release it later.
    if (selectionLocked || disabled || submitting) cancelPreparedSubmission()
  }, [selectionLocked, cancelPreparedSubmission, disabled, submitting])

  async function handleSubmit(questionCard = null, preparedSubmission = null) {
    if (!isLiveCard()) {
      if (preparedSubmission) onCancelAnswer?.(preparedSubmission)
      return
    }
    const live = resolveDraft()
    const currentFiles = getFiles()
    if (!canSubmit || currentFiles.some(file => file.status === 'uploading') || selectionLocked || disabled || live.pending || live.committed) {
      if (preparedSubmission) onCancelAnswer?.(preparedSubmission)
      return
    }
    // Claim synchronously: stale handlers in the two worlds cannot both send.
    const submittedFiles = currentFiles.filter(file => file.status === 'done')
    const claim = { fileIds: submittedFiles.map(file => file.id) }
    live.pending = claim
    live.submitError = ''
    for (const notify of live.listeners) notify()
    const unlock = () => {
      if (live.pending !== claim) return
      live.pending = null
      for (const notify of live.listeners) notify()
      releaseIdleFiles()
      if (live.mounts <= 0 && submitDraftKey != null && answerDrafts.get(submitDraftKey) === live) answerDrafts.delete(submitDraftKey)
    }
    preparedSubmissionRef.current = null
    // Bind this submission to the card's identity at the moment it starts: its
    // durable clear and server discards target this draft, and it only touches
    // visible card state while the same question is still on screen, so a late
    // success after the card has become a different question can neither show a
    // stale state nor delete the new question's draft or files.
    const submitDraftKey = draftKey
    const submitDurableDraftKey = durableDraftKey
    const stillThisCard = () => liveDraftKeyRef.current === submitDraftKey && authorityIsCurrent()
    if (keyCard) {
      // The owner's answer reaches the vault first; the card only records it.
      setSubmitError('')
      try {
        await keyCard.settle(chosenKeyOption)
      } catch (error) {
        if (!authorityIsCurrent()) { unlock(); return }
        live.submitError = error?.message || 'That answer didn’t save. Please try again.'
        for (const notify of live.listeners) notify()
        if (preparedSubmission) onCancelAnswer?.(preparedSubmission)
        unlock()
        return
      }
    }
    if (!authorityIsCurrent()) { unlock(); return }
    const resolved = {}
    const lines = questions.map(q => {
      const own = submittedFiles.filter(file => fileBelongsToQuestion(file.group, q.question, questions.length))
      const val = resolveQuestionAnswer(answers[q.question], otherTexts[q.question])
        || (own.length ? `Attached ${own.length} file${own.length === 1 ? '' : 's'}` : '')
      resolved[q.question] = val
      const filesLine = own.length ? `\n  Files: ${own.map(file => file.name).join(', ')}` : ''
      return `- ${q.question}: ${val.replace(/\n/g, '\n  ')}${filesLine}`
    })
    const answerAttachments = submittedFiles.map(({ name, size, mime_type, group }) => ({
      name, size, mime_type, ...(fileQuestionTag(group) != null ? { question: group } : {}),
    }))
    // Key settlement may have awaited while this mounted card became a
    // different question. Record the original answer below, but never start
    // a visible submit lifecycle on the replacement card.
    if (stillThisCard()) {
      setSubmitError('')
    }
    try {
      const accepted = await onAnswer?.(
        lines.join('\n'),
        resolved,
        questionId,
        { questionCard, preparedSubmission, attachments: answerAttachments, ...questionOptionSubmission(questions, answers) },
      )
      if (!authorityIsCurrent()) return
      // Only settle (and therefore clear the durable per-tab draft) after the
      // answer endpoint confirms that the transcript write committed.
      if (accepted === false || accepted?.status === 'locally_queued' || accepted?.status === 'locally_settled') {
        if (preparedSubmission) onCancelAnswer?.(preparedSubmission)
      } else {
        // Release only files claimed by this submit from its original store;
        // a late result cannot clear another question's files or draft.
        live.committed = { answers: resolved, attachments: answerAttachments }
        for (const notify of live.listeners) notify()
        const remaining = releaseSubmittedFiles(claim.fileIds)
        // A preexisting upload may have settled while the request was in
        // flight. It was not submitted; keep it in the durable draft.
        writeQuestionDraft(submitDurableDraftKey, { answers: {}, otherTexts: {}, files: remaining })
      }
    } catch (error) {
      if (!authorityIsCurrent()) return
      // Keep the choices and custom text intact so a transient failure is
      // immediately retryable. Keep the notice on the card too: adding an
      // assistant-looking error row after it makes the question cease to be
      // the transcript tail and disables the very retry the owner needs.
      // Only a 409 explains the answer itself (why it cannot be accepted), so
      // show its detail; every other failure keeps the friendly retry copy so
      // raw backend strings never reach the card.
      const rejectionDetail = error?.status === 409 && typeof error?.detail === 'string'
        ? error.detail.trim()
        : ''
      live.submitError = (
        !getOnlineSnapshot()
          ? 'You’re offline. Your choice is saved — submit it when you’re back online.'
          : rejectionDetail
            || 'That answer didn’t save. Your choice is still here — please try again.'
      )
      for (const notify of live.listeners) notify()
    } finally {
      unlock()
    }
  }

  // An owner-only card closed without the owner's choice (it expired, or its
  // turn ended): nothing was submitted.
  const closedWithoutChoice = ownerOnly && answered && questions.some(q => {
    const value = displayAnswers[q.question]
    return value && !(q.options || []).some(option => option.label === value)
  })
  let submitLabel = 'Submit'
  if (answered) submitLabel = 'Submitted'
  if (closedWithoutChoice) submitLabel = 'Closed'
  if (submitting) submitLabel = 'Submitting…'
  if (locallyQueued) submitLabel = localAnswer.deliveryOutcome === 'delivered'
    ? 'Confirming answer…' : 'Queued on this device'

  // Files sit inside the answer they belong to. Card-level files sit below the
  // answers: untagged ones on a grouped card (they predate per-answer files)
  // and restored draft files whose question left the card.
  const sentAttachments = answeredMap
    ? (attachments || [])
    : localAnswer
      ? (localAnswer.body?.attachments || [])
      : (committedSubmit?.attachments || attachments || [])
  const fileTray = (owns, label) => choicesOnly ? null : (
    <div className="qcard__answer-files" role="group" aria-label={label}>
      {selectionLocked
        ? <Attachments attachments={sentAttachments.filter(file => owns(file.question))} chatId={chatId} />
        : <FileChips files={files.filter(file => owns(file.group))} onRemove={removeFile} chatId={chatId} disabled={submitting || disabled} />}
    </div>
  )
  const cardLevel = tag => tag === ORPHANED_FILE_GROUP || (grouped && tag == null)
  const hasCardFiles = selectionLocked
    ? sentAttachments.some(file => cardLevel(file.question))
    : files.some(file => cardLevel(file.group))

  return (
    <div
      className={`qcard${grouped ? ' qcard--grouped' : ''}${answered ? ' qcard--answered' : ''}${ownerOnly ? ` owner-requests qcard--request-look${answered ? ' owner-requests--record' : ''}` : ''}`}
      data-scroll-anchor-key={draftKey}
      data-question-id={questionId}
      tabIndex={-1}
      ref={answered ? null : pendingCardRef}
      aria-disabled={disabled && !answered ? true : undefined}
      aria-label={grouped ? `${questions.length} decisions` : undefined}
    >
      {actionStatusLabel && (
        <div className="qcard__action-status" role="status">
          {actionStatusLabel}
          {actionStatusDetail && (
            <span className="qcard__action-detail">{actionStatusDetail}</span>
          )}
        </div>
      )}
      {grouped && (
        <div className="qcard__group-head">
          <div>
            <div className="qcard__group-title">{questions.length} decisions</div>
            <div className="qcard__group-copy">
              Answer each question, then submit them together.
            </div>
          </div>
          <span className="qcard__group-count">{questions.length}</span>
        </div>
      )}
      <div className="qcard__questions">
        {questions.map((q, qi) => {
        const selected = answers[q.question]
        const isMulti = q.multiSelect
        const options = q.options || []
        // Allow on a key another app saved for itself stays hidden until the
        // owner opens "use that key anyway", unless Allow is already chosen.
        const visibleOptions = writtenRestartAction
          ? options.filter(opt => opt.id === platformAction.restart_option_id)
          : keyCard?.hidesAllow && chosenKeyOption !== KEY_ALLOW
            ? options.filter(opt => opt.id !== KEY_ALLOW)
            : options
        const hasOptions = visibleOptions.length > 0
        const selectedArr = isMulti
          ? (Array.isArray(selected) ? selected : [])
          : []
        // An owner-requests entry captions only a several-choice question.
        const showsChoiceHint = isMulti || !ownerOnly
        const isOtherSelected = isMulti
          ? selectedArr.includes('__other__')
          : selected === '__other__'
        const inactive = selectionLocked || disabled || submitting

        const answeredValue = displayAnswers[q.question]
          || (!answeredMap && !localAnswer && committedSubmit
            ? resolveQuestionAnswer(answers[q.question], otherTexts[q.question])
            : '')
        const answeredArr = selectionLocked && isMulti
          ? (answeredValue ? answeredValue.split(', ').map(s => s.trim()) : [])
          : []
        const unmatchedAnswers = selectionLocked
          ? (isMulti
              ? answeredArr.filter(v => !options.some(o => o.label === v))
              : (answeredValue && !options.some(o => o.label === answeredValue)
                  ? [answeredValue]
                  : []))
          : []
        const writtenRestartResponse = Boolean(
          respondedRestartAction
          && submittedOptions
          && Object.keys(submittedOptions).length === 0
        )
        const writtenAnswer = writtenRestartResponse || !hasOptions
          ? answeredValue
          : unmatchedAnswers.join(', ')
        const answeredWithOther = writtenAnswer.length > 0
        const selectionCount = selectionLocked
          ? (isMulti ? answeredArr.length : (answeredValue ? 1 : 0))
          : selectedArr.length
        // Screen-reader names point at the rendered question, not its Markdown.
        const questionTextId = `${cardId}-q${qi}`
        const attachId = `${questionTextId}-attach`

        return (
          <div
            key={qi}
            className={`qcard__q${showMissing && needsAnswers && unanswered.includes(q) ? ' qcard__q--missing' : ''}${ownerOnly ? ' owner-requests__entry' : ''}`}
            data-question-index={qi}
          >
            {ownerOnly
              ? <div className="qcard__header">{APPROVAL_LABEL}</div>
              : q.header && <div className="qcard__header"><InlineMarkdown text={q.header} /></div>}
            <div className="qcard__text" id={questionTextId}><StandardMarkdown text={q.question} literalTags onInternalNav={onInternalNav} /></div>
            {keyCard && !answered && keyCard.details}
            {/* Single- vs multi-select was indistinguishable until you tapped
                and watched whether a prior pick cleared. Surface it up front:
                a caption (with a live count for multi) plus a per-option glyph
                (□ checkbox for multi, ○ radio for single). */}
            {!completedAction && showsAnswerControls && hasOptions && showsChoiceHint && (
              <div className="qcard__hint">
                {isMulti
                  ? `Select all that apply${selectionCount ? ` · ${selectionCount} selected` : ''}`
                  : 'Choose one'}
              </div>
            )}
            {/* Selection state was conveyed only by a CSS class — silent to
                screen readers. Expose it as a radiogroup (single) / group of
                checkboxes (multi) with per-option aria-checked. */}
            {!completedAction && hasOptions && <div
              className="qcard__opts"
              role={isMulti ? 'group' : 'radiogroup'}
              aria-labelledby={questionTextId}
              onPointerDownCapture={keepTypingFocusOnOptions}
            >
              {/* For multi-select answered state, the comma-joined value is
                  parsed above so each chosen option highlights correctly. */}
              {visibleOptions.map((opt, oi) => {
                const isChosen = selectionLocked
                  ? (isMulti ? answeredArr.includes(opt.label) : answeredValue === opt.label)
                  : false
                const isActive = selectionLocked
                  ? isChosen
                  : (isMulti ? selectedArr.includes(opt.label) : selected === opt.label)
                return optionRow({
                  rowKey: oi,
                  label: opt.label,
                  description: opt.description,
                  descriptionId: `${questionTextId}-opt${oi}`,
                  role: isMulti ? 'checkbox' : 'radio',
                  active: isActive,
                  dimmed: answered && !isChosen,
                  inactive,
                  selectionRef: pointerSelectionRef,
                  onPick: () => selectOption(q.question, opt.label),
                  onInternalNav,
                  number: ownerOnly ? oi + 1 : undefined,
                  // An owner-only card reads as an owner-requests entry, so its
                  // choices are that block's rows: in the block's stacked list a
                  // chip's 220 px flex basis becomes each row's height.
                  rowClass: ownerOnly ? 'owner-requests__opt' : undefined,
                })
              })}
            </div>}
            {/* An owner-only card takes no typed reply, so an answer that is none
                of its choices is how it closed ("No answer in time…"): say so. */}
            {ownerOnly && selectionLocked && writtenAnswer && (
              <div className="qcard__action-status" role="status">{writtenAnswer}</div>
            )}
            {keyCard?.state === 'pending' && keyCard.needsValue && !answered && chosenKeyOption === KEY_ALLOW
              && keyCard.valueField(inactive)}
            {/* A legacy Restart card keeps only a written response to read back. */}
            {(restartAction ? respondedRestartAction : !completedAction)
              && !keyCard && !ownerOnly && (
              <div className="qcard__answer-row">
                {/* Each answer has its own paperclip on the left of its box.
                    It stays while the action row does, so Submit, queueing
                    and the Submitted state never move the card; once the
                    answer is locked it only stops taking files. */}
                {!choicesOnly && showsAnswerControls && (
                  <button type="button" className="qcard__attach"
                    id={attachId}
                    aria-label={grouped ? 'Attach a photo or file to your answer to:' : 'Attach a photo or file'}
                    aria-labelledby={grouped ? `${attachId} ${questionTextId}` : undefined}
                    title="Attach a photo or file" disabled={attachLocked} onClick={() => {
                      attachTargetRef.current = { draftKey, question: q.question }
                      fileInputRef.current?.click()
                    }}>
                    <Paperclip width={18} height={18} aria-hidden="true" />
                  </button>
                )}
                <div className={`qcard__composer${isOtherSelected || answeredWithOther ? ' qcard__composer--active' : ''}`}>
                  {fileTray(tag => fileBelongsToQuestion(tag, q.question, questions.length), 'Files for this answer')}
                  <CustomAnswerArea
                    answered={selectionLocked}
                    canSubmit={canSubmit}
                    disabled={inactive}
                    placeholder={hasOptions ? undefined : 'Type your answer…'}
                    onChange={text => setOtherText(q.question, text)}
                    onPasteFiles={platformAction || inactive ? undefined : pasted => addAnswerFiles(pasted, q.question)}
                    onSubmitShortcut={(questionCard) => {
                      if (canSubmit) handleSubmit(questionCard, null)
                    }}
                    questionTextId={questionTextId}
                    value={selectionLocked
                      ? writtenAnswer
                      : (otherTexts[q.question] || '')}
                  />
                </div>
              </div>
            )}
          </div>
        )
        })}
      </div>
      {!!neededBy.length && <details className="qcard__related-work">
        <summary>Related work<ChevronRight className="chat__panel-chevron" width={14} height={14} aria-hidden="true" /></summary>
        <DependencyBacklinks chats={neededBy} onInternalNav={onInternalNav} />
      </details>}
      {ownersToAnswer && (
        <div className="qcard__submit-hint">Only the chat’s owner can answer this</div>
      )}
      {hasCardFiles && fileTray(cardLevel, 'Files for all answers')}
      {!choicesOnly && showsAnswerControls && (
        <input ref={fileInputRef} type="file" multiple className="qcard__file-input"
          disabled={attachLocked}
          aria-label="Attach files to your answer"
          onChange={e => {
            const selected = Array.from(e.target.files || [])
            e.target.value = ''
            const origin = attachTargetRef.current
            attachTargetRef.current = null
            // A native picker may finish after this mounted card is reused
            // for another draft. Its question text can even be identical.
            if (!attachLocked && (!origin || origin.draftKey === draftKey)) {
              addAnswerFiles(selected, origin?.question ?? null)
            }
          }} />
      )}
      {!completedAction && showsAnswerControls && (
        <>
          {locallyQueued && (
            <div className="qcard__queue-status" role="status">
              {localAnswer.deliveryOutcome === 'delivered'
                ? 'Your answer reached Möbius. Confirming this card…'
                : 'Your answer is saved here and will send when Möbius reconnects.'}
            </div>
          )}
          {(sharedSubmitError || submitError) && !answered && !locallyQueued && (
            <div className="qcard__submit-error" role="status">{sharedSubmitError || submitError}</div>
          )}
          {submitHint && (
            <div className="qcard__submit-hint" id={submitHintId}>{submitHint}</div>
          )}
          {keyCard && keyCard.guard.early !== null && !answered && (
            <div className="qcard__submit-hint" role="status">{earlyAnswerHint(keyCard.guard.early)}</div>
          )}
          <button
            type="button"
            // A card stopped before it was answered keeps the quiet outline it had,
            // dimmed by :disabled, rather than turning into a dimmed primary.
            className={`qcard__submit${unansweredLook ? ' qcard__submit--incomplete' : ''}`}
            aria-disabled={needsAnswers || (keyCard && !keyCard.guard.active) || undefined}
            aria-describedby={submitHint ? submitHintId : undefined}
            onPointerDown={(event) => {
              if (needsAnswers) return
              if (event.button !== 0 || event.isPrimary === false) return
              const questionCard = event.currentTarget.closest('.qcard')
              preparedSubmissionRef.current = onPrepareAnswer?.(questionCard) || null
            }}
            onPointerCancel={cancelPreparedSubmission}
            onBlur={cancelPreparedSubmission}
            onPointerLeave={(event) => {
              if (event.buttons !== 0) cancelPreparedSubmission()
            }}
            onClick={(event) => {
              if (needsAnswers) {
                showFirstUnanswered(event.currentTarget.closest('.qcard'))
                return
              }
              const prepared = preparedSubmissionRef.current
              preparedSubmissionRef.current = null
              // Submit on a key card wakes only once the card has been still
              // and untouched for a moment, as every key answer does.
              if (keyCard && !keyCard.guard.counts(event)) {
                if (prepared) onCancelAnswer?.(prepared)
                return
              }
              handleSubmit(event.currentTarget.closest('.qcard'), prepared)
            }}
            disabled={(!canSubmit && !needsAnswers) || disabled || selectionLocked || submitting}
          >
            {submitLabel}
          </button>
        </>
      )}
    </div>
  )
}
