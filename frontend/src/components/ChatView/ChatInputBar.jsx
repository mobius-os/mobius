/**
 * ChatInputBar — the chat composer.
 *
 * Composable layout with two button slots so we can add new
 * affordances (model picker, skill runner, thinking-level toggle —
 * Claude.ai's "/" picker etc.) without touching ChatView. To add a
 * button: pass a React element via `leftButtons` or `rightButtons`.
 *
 *   <ChatInputBar
 *     leftButtons={[
 *       <ComposerPopover ... />,  // attach files + model picker
 *     ]}
 *     ...
 *   />
 *
 * The primary action (Send / Steer / Stop) auto-resolves from props —
 * it's part of the bar's identity, not a slot. The bar itself owns
 * the resolution so callers don't have to think about it.
 *
 * ╔══════════════════════════════════════════════════════════════════╗
 * ║                                                                  ║
 * ║   CONTRACTS — small but load-bearing                             ║
 * ║                                                                  ║
 * ║   1. AUTOSIZE THRESHOLD                                          ║
 * ║      Textarea sizing toggles `data-composer-tall` when           ║
 * ║      height > 45px. NOT 30 (single-line is ~31, fires every      ║
 * ║      keystroke), NOT 50 (lags two-line typing). 45 sits          ║
 * ║      safely between single-line and two-line. See ChatView.css   ║
 * ║      composer architecture invariant #7 for rationale.           ║
 * ║                                                                  ║
 * ║   2. FILE-PICKER FOCUS                                           ║
 * ║      `wasInputFocusedAtPickerOpenRef` is captured inside the     ║
 * ║      `attachTriggerRef` closure — BEFORE the OS picker steals    ║
 * ║      focus. ComposerPopover.handleAttach has already restored    ║
 * ║      textarea focus by then iff the keyboard was up before the   ║
 * ║      + tap, so the check is accurate. Refocus after pick is      ║
 * ║      GATED on this ref — unconditional refocus would pop the     ║
 * ║      keyboard up even when the user opened + with kb down.       ║
 * ║      The same restoration runs when the native picker is         ║
 * ║      cancelled, so returning empty-handed does not lose focus.   ║
 * ║                                                                  ║
 * ║   3. CHIP × BUTTON keeps the keyboard                            ║
 * ║      The remove-attachment × has `onPointerDown.preventDefault`  ║
 * ║      just like every other interactive composer element.         ║
 * ║      Without it, tapping × steals focus → iOS collapses kb.      ║
 * ║                                                                  ║
 * ║   4. ICONS COME FROM THE APPS-SDK-UI PACKAGE                     ║
 * ║      Primary action: `ArrowRight` (24) for send, filtered SDK    ║
 * ║      `Stop` (28) while streaming; `Mic` (22) stays available.    ║
 * ║      The package ships these — don't substitute hand-rolled      ║
 * ║      paths.                                                       ║
 * ║                                                                  ║
 * ║   5. ATTACH CARD CLASSIFIER (`classifyFile`) drives the badge    ║
 * ║      colour (PDF red, DOC blue, others muted). The card shows    ║
 * ║      the full filename, extension included. Full-size cards      ║
 * ║      are 96×96 (square, matching images); compact file cards     ║
 * ║      widen and show the name on one line instead.                ║
 * ║                                                                  ║
 * ║   6. SEND BUTTON has both onClick AND onTouchEnd; touchend       ║
 * ║      preventDefault is what makes "tap-and-go" send instantly    ║
 * ║      on iOS Safari without waiting for the 300ms click           ║
 * ║      synthesis. Don't remove either handler.                     ║
 * ║                                                                  ║
 * ║   7. ENTER / SHORTCUT SEND                                       ║
 * ║      `isTouchPrimary()` (shared lib/pointerPrimary.js, also used ║
 * ║      by the inline QA + queued editors) gates plain Enter.        ║
 * ║      Touch devices: Enter inserts a                              ║
 * ║      newline. Desktop: Enter sends or steers queued text.        ║
 * ║      Cmd/Ctrl+Enter fast-forwards composed text into a live      ║
 * ║      turn when possible, otherwise it sends normally.            ║
 * ║      Shift+Enter always inserts a newline.                        ║
 * ║                                                                  ║
 * ║   8. MESSAGE HISTORY AND QUEUED EDITS                            ║
 * ║      Up walks queued messages (newest first), then sent ones;    ║
 * ║      Down comes back to the draft. They switch only from the     ║
 * ║      top or bottom line; elsewhere the caret moves natively.     ║
 * ║      The draft, with its attached files, is kept until it is     ║
 * ║      sent: edits to browsed messages survive moves and Esc       ║
 * ║      drops them. Enter saves a queued message in place or sends  ║
 * ║      an earlier one again without the draft's files, then the    ║
 * ║      draft returns. The queue's pencil opens its message here    ║
 * ║      too. Modifier chords and IME composition stay native.       ║
 * ║                                                                  ║
 * ╚══════════════════════════════════════════════════════════════════╝
 */

import { useCallback, useRef, useState, useEffect, useLayoutEffect } from 'react'
import ComposerEditor from './ComposerEditor.jsx'
import { editorText, editorSelection, selectEditorRange, markdownEditorView } from './textEditor.js'
import FileChips from './FileChips.jsx'
import { ArrowRight, DoubleChevronRight, Stop } from '@openai/apps-sdk-ui/components/Icon'
import {
  composerHistoryDirection,
} from './composerHistory.js'
import { blocksAttachmentSubmission } from './chatAttachmentPayload.js'
import useComposerHistory from './hooks/useComposerHistory.js'
import ComposerHistoryStrip, { composerHistoryKeyHint } from './ComposerHistoryStrip.jsx'
import {
  composerFormattingMarker,
  isPlainTextPasteShortcut,
  linkPasteText,
  resolveComposerEnterAction,
  wrapComposerSelection,
} from './composerShortcuts.js'
import { isTouchPrimary } from '../../lib/pointerPrimary.js'
import ComposerMicIcon from './ComposerMicIcon.jsx'
import { watchComposerMic } from './composerMicVisibility.js'
import SlashMenu from './SlashMenu.jsx'
import ComposerExtras, { composerItem } from '../AppExtras/ComposerExtras.jsx'
import { useAppExtras } from '../AppExtras/appExtrasContext.js'
import { part } from '../AppExtras/part.jsx'
import { composerSlot, openExtra } from '../../lib/openedExtras.js'
import {
  SLASH_COMMANDS,
  applySlashCommand,
  appSlashCommands,
  chatCommandRejection,
  matchSlashCommands,
  mobiusChatCommand,
  resolveSlashMenuKey,
  slashCommandIsAvailable,
  slashCommandUnavailableReason,
  visibleSlashCommands,
} from './slashCommands.js'
import FileMentionMenu from './FileMentionMenu.jsx'
import {
  applyFileMention,
  matchMentionFiles,
  mentionAgentPath,
  mentionQueryFor,
} from './fileMentions.js'
import { useQuery } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectQueries } from '../../hooks/queries.js'
import { filePasteNeedsDefaultPrevented, pastedFiles } from './pasteUpload.js'
import { copiedPhoto } from './copiedPhoto.js'
import CopiedPhotoOffer from './CopiedPhotoOffer.jsx'
import { hasSendablePayload } from './composerSubmission.js'
import {
  assistantClipboardText,
  insertClipboardText,
  literalMarkdownPasteText,
  queueClipboardTextUndoably,
} from './markdownClipboard.js'
import {
  focusComposerElement,
  placeCaretAtTextEnd,
} from './composerFocusPolicy.js'




/** Whether the draft's first word is already a command, as in `/goal …`. */
function draftLeadsWithCommand(text) {
  // Exact case after leading space, as the composer and backend dispatch
  // commands: `/Goal` is plain text, ` /compact` is still a command.
  const word = text.trimStart().match(/^\/([a-z]+)(?:\s|$)/)?.[1]
  return !!word && SLASH_COMMANDS.some(command => (
    command.name === word || command.aliases?.includes(word)
  ))
}

/** The primary action — Steer / Send / Stop, or none — resolves independently
 *  of the microphone, which stays mounted and slides beside it.
 *
 *  When queued work exists (`showSteer`), the Stop square is swapped for a
 *  fast-forward button immediately — including the brief persistence
 *  round-trip. Its handler waits for that write before acting, so the semantic
 *  control does not flash Send → Stop → Steer while the server confirms it.
 *  Stop is NOT lost: clearing the queue (the tray's X) flips showSteer back to
 *  false and the Stop square returns, and while the composer has text the Send
 *  button (queue-another) still wins over both.
 *
 *  Send, Steer, Stop and the empty resting slot are states of the same
 *  button. They deliberately share the `primary` key so React preserves the
 *  element, and its glyph stack stays mounted: CSS can then finish one glyph
 *  before the next appears, and reverse a change that typing interrupts,
 *  without timing state in React. Send and Steer share one disc, so the swap
 *  between them remains immediate. */
export function PrimaryActionGlyphs({ action }) {
  return (
    <span className={`chat__action-glyphs chat__action-glyphs--${action}`} aria-hidden="true">
      <span className="chat__action-disc">
        <ArrowRight className="chat__action-glyph chat__action-glyph--send" width={24} height={24} />
        <DoubleChevronRight className="chat__action-glyph chat__action-glyph--steer" width={20} height={20} />
      </span>
      <Stop className="chat__action-glyph chat__action-glyph--stop" width={28} height={28} />
    </span>
  )
}

// A button that comes to rest while focused lets the focus go, as if removed.
const dropFocus = element => { element?.blur() }

function TurnAction({
  sending, stopReady = true, listening, hasInput, hasUploading, showSteer, steerReady,
  submissionBlocked, questionBlocked, savesQueued = false, queuedEditBlocked = false, resendsHistory = false,
  stopOffered = true, onSubmit, onStop, onSteer,
}) {
  // A queued message open in the chat box is saved in place. That edits the
  // queue rather than sending, so a running turn, a waiting question card, and
  // the draft's own uploads leave the button to it; the save reports anything
  // that blocks it (an empty edit included) in the history strip.
  // A recalled sent message resends without the draft's files (`fromHistory`),
  // so those uploads don't block it either.
  const holdsQueuedEdit = savesQueued && !listening
  if (!holdsQueuedEdit && !questionBlocked && sending && !hasInput && showSteer) {
    return (
      <button
        key="primary"
        className="chat__action chat__steer"
        type="button"
        // Keep focus stable through pointerdown, then let ChatView dismiss the
        // keyboard only after the authoritative steer row is positioned.
        // Dispatching on touchend avoids waiting for Safari's synthesized click.
        onPointerDown={(e) => e.preventDefault()}
        onTouchEnd={(e) => { e.preventDefault(); onSteer() }}
        onClick={onSteer}
        aria-label="Send queued message now"
        aria-busy={!steerReady}
        disabled={!steerReady}
      >
        <PrimaryActionGlyphs action="steer" />
      </button>
    )
  }
  // A pending question is a protocol barrier, not queueable work. Keep the
  // draft editable, but let Stop outrank Send until the card is answered.
  // A shared chat's guest is offered Stop only for a turn guests alone
  // started (`stopOffered`); otherwise the slot falls through to Send or is left empty.
  if (stopOffered && !holdsQueuedEdit && (questionBlocked || (sending && !hasInput))) {
    return (
      <button
        key="primary"
        className="chat__action chat__stop"
        type="button"
        // Match Send's touch handling: the composer keeps focus on
        // pointerdown, then dispatches the action on touchend instead of
        // waiting for a synthesized click. Without this, a focused mobile
        // textarea can eat the first Stop tap while the keyboard settles.
        onPointerDown={(e) => e.preventDefault()}
        onTouchEnd={(e) => { e.preventDefault(); onStop() }}
        onClick={onStop}
        aria-label="Stop"
        // A disabled button still gets touchend; the caller refuses it.
        disabled={!stopReady}
      >
        <PrimaryActionGlyphs action="stop" />
      </button>
    )
  }
  if (holdsQueuedEdit || (hasInput && !listening)) {
    return (
      <button
        key="primary"
        className="chat__action chat__send"
        type="button"
        // A button tap must not take focus from the composer: ordinary Send
        // keeps the keyboard open and lets the owner type a follow-up.
        onPointerDown={(e) => e.preventDefault()}
        onTouchEnd={(e) => { e.preventDefault(); onSubmit(e) }}
        onClick={onSubmit}
        aria-label={holdsQueuedEdit ? 'Save queued message' : 'Send'}
        // Offline is deliberately NOT a disable here. A send composed offline is
        // recorded in the durable outbox (chatOutbox) and auto-replays on
        // reconnect, so the button must reach doSend just like the Enter path
        // (canSubmit ignores offline). Gating it on `offline` was a leftover
        // from the old online-only composer and silently swallowed offline taps.
        disabled={holdsQueuedEdit ? queuedEditBlocked : ((hasUploading && !resendsHistory) || submissionBlocked)}
      >
        <PrimaryActionGlyphs action="send" />
      </button>
    )
  }
  // Nothing to do: the same button rests unseen, so the action can fade out as
  // the mic returns to its slot.
  return (
    <button key="primary" ref={dropFocus} className="chat__action chat__action--rest" type="button" disabled tabIndex={-1} aria-hidden="true">
      <PrimaryActionGlyphs action="rest" />
    </button>
  )
}

export function PrimaryAction({ listening, submissionBlocked, onToggleVoice, ...turnProps }) {
  const groupRef = useRef(null)
  useLayoutEffect(() => watchComposerMic(groupRef.current), [])
  return (
    <div className="chat__input-actions" ref={groupRef}>
      <button
        className={`chat__action chat__mic ${listening ? 'chat__mic--active' : ''}`}
        type="button"
        onPointerDown={(e) => e.preventDefault()}
        onTouchEnd={(e) => { e.preventDefault(); onToggleVoice() }}
        onClick={onToggleVoice}
        aria-label={listening ? 'Stop recording' : 'Voice input'}
        disabled={submissionBlocked && !listening}
      >
        <ComposerMicIcon />
      </button>
      <TurnAction {...turnProps} listening={listening} submissionBlocked={submissionBlocked} />
    </div>
  )
}


/**
 * The input bar. Composes:
 *   • File-upload chips (above the input row)
 *   • Left-slot buttons (file attach by default; future "/" picker)
 *   • Textarea (autosizes, Enter-to-send on desktop)
 *   • Right-slot buttons (none by default; reserved for future use)
 *   • Microphone and primary action (Send / Steer / Stop — auto-resolved)
 *
 * Props:
 *   input              — current textarea value
 *   onInputChange      — receives new string
 *   onInputIntent      — runs after the controlled draft accepts an edit
 *   onSubmit           — called with FormEvent | MouseEvent | TouchEvent and
 *                        `{ fromHistory }`: true when the box holds an
 *                        earlier message, whose send leaves the draft's
 *                        attached files in the composer (contract 8)
 *   onSubmitSteer      — submits composed text and immediately steers
 *                        it when a live turn can accept steering; same
 *                        second argument as onSubmit
 *   inputRef           — for caller to focus/blur (e.g. dismiss keyboard)
 *   sending            — agent is currently streaming
 *   stopReady          — false while a returning chat checks its turn: Stop
 *                        keeps its place but does not act yet
 *   listening          — voice input active
 *   listeningRef       — synchronous mirror of voice input state
 *   onToggleVoice      — mic button handler
 *   onStop             — stop button handler
 *   stopOffered        — false hides Stop (a guest, for a turn they may not stop)
 *   onSteer            — fast-forward handler (steer queued msgs into the
 *                        live turn). Shown in place of Stop while a turn
 *                        is streaming AND `showSteer` is true.
 *   showSteer          — true as soon as queued work exists for a live turn;
 *                        drives the Steer-vs-Stop identity without waiting for
 *                        the queue persistence round-trip.
 *   steerReady         — false while a steer tap is already in flight, or
 *                        while a returning chat checks its turn.
 *   canRequestSteer    — true when the keyboard shortcut may ask the
 *                        existing steer handler to reconcile/steer queued
 *                        messages, even before the visual fast-forward gate
 *                        is ready.
 *   canSubmitSteer     — true when Cmd/Ctrl+Enter may submit the current
 *                        draft through the live-turn steer path.
 *   pendingFiles       — file upload chips state
 *   onAddFiles         — receives FileList from file picker
 *   onRemoveFile       — receives chip id
 *   leftButtons        — buttons rendered to the LEFT of the pill
 *                        (e.g., <ComposerPopover /> — owns its own
 *                        "+" trigger; the bar no longer ships a
 *                        built-in attach button)
 *   rightButtons       — extra buttons before the primary action
 *                        (reserved for future use)
 *   attachTriggerRef   — caller-owned React ref. The bar installs
 *                        `attachTriggerRef.current = () =>
 *                        fileInputRef.current?.click()` in a layout
 *                        effect, so the parent (e.g. ComposerPopover)
 *                        can trigger the hidden <input type="file">
 *                        without the bar shipping a paperclip button.
 *   attachmentsDisabled — suppresses file picker and pasted-file handling
 *                        while a draft-only surface has no server row yet.
 *   submissionBlocked  — true while an atomic provider handoff owns the
 *                        chat; drafting stays available but send/mic-start do
 *                        not race the transition.
 *   questionBlocked    — true while an unanswered owner question holds the
 *                        turn; the draft stays editable and Stop owns the
 *                        primary action until the card is answered.
 *   messageHistory     — sent owner messages as composerHistory entries,
 *                        oldest first (composerHistoryFromMessages).
 *   queuedMessages     — visible queued rows; ↑ and the pencil open them here.
 *   onSaveQueued       — the queue's save, (cid, text, chips) → outcome string.
 *   queuedEditFiles    — the files of queued messages, one chip each with the
 *                        message's cid as `group`; `saved` marks a file already
 *                        on the message (useQueuedEditFiles). While one is open
 *                        here its chips replace the draft's in the tray.
 *   onRemoveQueuedEditFile — takes one of those chips off, by chip.
 *   onDiscardQueuedEditFiles — drops a message's unsaved file changes, by cid.
 *   draftAside         — { set, take }: keeps the draft stored while history
 *                        shows another message, and hands it back.
 *   queuedComposerRef  — caller-owned ref. The bar installs
 *                        `{ open(cid), setAside(cid), back(fromKeyboard) }`
 *                        so the queue tray's pencil, × and Stop editing reach
 *                        the chat box.
 *   onQueuedInComposerChange — receives `{ cid, saving }` for the queued
 *                        message the box is editing, or null, for the tray's
 *                        Stop editing row.
 *   provider           — the chat's provider id ('claude' | 'codex'). Filters
 *                        the "/" menu to commands that actually dispatch on it;
 *                        provider-specific commands stay hidden while unknown.
 *
 * The bar does NOT own send state — ChatView's doSend handles that.
 * The bar's only job: composition + the Send/Steer/Stop resolution and dictation control.
 */
function ChatInputBar({
  chatId,
  hidden = false,
  input,
  onInputChange,
  onInputIntent,
  onSubmit,
  onSubmitSteer,
  inputRef,
  sending,
  stopReady = true,
  listening,
  listeningRef,
  onToggleVoice,
  onStop,
  stopOffered = true,
  onSteer,
  onSendQueue,
  canSteer,
  showSteer = canSteer,
  steerReady = true,
  canRequestSteer = canSteer,
  canSubmitSteer = canRequestSteer,
  sendFailure = null,
  notice = null,
  submissionBlocked = false,
  questionBlocked = false,
  pendingFiles,
  onAddFiles,
  onRemoveFile,
  leftButtons,
  rightButtons,
  attachTriggerRef,
  slashTriggerRef,
  attachmentsDisabled = false,
  messageHistory = [],
  queuedMessages = [],
  onSaveQueued,
  queuedEditFiles = [],
  onRemoveQueuedEditFile,
  onDiscardQueuedEditFiles,
  draftAside,
  queuedComposerRef,
  onQueuedInComposerChange,
  provider,
  projectRef = null,
  onInternalNav,
}) {
  const fileInputRef = useRef(null)
  const pendingComposerCaretRef = useRef(null)
  const pasteAsPlainTextRef = useRef(false)
  // Captures whether the textarea was focused at the moment the file
  // picker opened. Read by `handleFileSelect` to decide whether to
  // refocus the textarea after the picker closes — refocusing
  // unconditionally would pop the soft keyboard up even when the
  // keyboard was down before the `+` tap.
  const wasInputFocusedAtPickerOpenRef = useRef(false)

  // Slash-command menu state. The list itself is derived from the current
  // text every render rather than stored, so it can never disagree with what
  // the composer holds; only the highlight and an explicit dismissal are state.
  const [slashIndex, setSlashIndex] = useState(0)
  const [slashDismissed, setSlashDismissed] = useState(false)
  const [slashInputFocused, setSlashInputFocused] = useState(false)
  // The Brain menu's Slash commands entry with a draft in the box: the menu
  // lists every command, and accepting one puts it in front of the draft.
  // It belongs to that exact draft, so any edit closes it.
  const [slashPrefixDraft, setSlashPrefixDraft] = useState(null)
  const composerChangeRef = useRef(null)
  // Forgotten as soon as the box holds anything else (a send, a recall, a
  // restore), so the same text coming back later never reopens the menu.
  if (slashPrefixDraft !== null && slashPrefixDraft !== input) setSlashPrefixDraft(null)
  const slashPrefixing = slashPrefixDraft !== null && input !== ''
  const appCommands = appSlashCommands(useAppExtras().actions('composer'))
  const slashCandidates = matchSlashCommands(slashPrefixing ? '/' : input, appCommands)
  const slashMatches = visibleSlashCommands(slashCandidates, {
    focused: slashInputFocused,
    dismissed: slashDismissed,
  })
  // Clamped rather than trusted: the list shrinks as the query narrows, and a
  // stale highlight one past the end would accept `undefined`.
  const slashActiveIndex = Math.min(slashIndex, Math.max(slashMatches.length - 1, 0))
  const slashListId = `slash-menu-${chatId}`
  const slashOptionId = `${slashListId}-active`
  const slashNames = slashCandidates.map((command) => command.name).join(',')

  // A narrowed query should highlight the new best match, not keep pointing at
  // wherever the user had arrowed to in the previous, longer list.
  useEffect(() => { setSlashIndex(0) }, [slashNames])

  // Escape silences the menu for the command being typed — not forever. Once
  // the composer leaves slash mode (or the query stops matching anything), the
  // next "/" gets a fresh menu.
  useEffect(() => {
    if (slashCandidates.length === 0) setSlashDismissed(false)
  }, [slashCandidates.length])

  // @-mention of project files, for chats that belong to a project. Mirrors
  // slash-menu mechanics: the token is derived from the text every render,
  // only highlight and dismissal are state, and the textarea keeps focus.
  const [mentionIndex, setMentionIndex] = useState(0)
  const [mentionDismissed, setMentionDismissed] = useState(false)
  const mention = projectRef ? mentionQueryFor(input) : null
  // The whole project's file list is fetched once per mention session (and
  // kept briefly fresh) so filtering is instant while the owner types.
  const mentionFilesQuery = useQuery({
    queryKey: projectQueries.keys.fileIndex(projectRef?.id),
    queryFn: async ({ signal }) => jsonOrThrow(
      await api.projects.files(projectRef.id, '', { signal, recursive: true }),
      'Project files failed:',
    ),
    enabled: !!projectRef && mention !== null,
    staleTime: 15_000,
  })
  const mentionMatches = (mention !== null && slashInputFocused && !mentionDismissed)
    ? matchMentionFiles(mention.query, mentionFilesQuery.data?.entries)
    : []
  const mentionActiveIndex = Math.min(mentionIndex, Math.max(mentionMatches.length - 1, 0))
  const mentionListId = `file-mention-${chatId}`
  const mentionOptionId = `${mentionListId}-active`
  const mentionClosed = mention === null
  useEffect(() => { setMentionIndex(0) }, [mention?.query])
  useEffect(() => {
    if (mentionClosed) setMentionDismissed(false)
  }, [mentionClosed])

  function acceptFileMention(file) {
    if (!file || !mention) return
    const next = applyFileMention(input, mention, mentionAgentPath(projectRef?.root_path, file.path))
    noteComposerEdit()
    onInputChange(next)
    focusComposerElement(inputRef?.current)
    requestAnimationFrame(() => placeCaretAtTextEnd(inputRef?.current))
  }

  // Expose the hidden-file-input trigger to the parent. The parent
  // owns the visible "attach" affordance (now part of ComposerPopover);
  // the bar still owns the <input type="file"> so it can clear .value
  // after each pick. A layout effect keeps the ref pointed at the
  // live click-handler across re-renders without needing a stable
  // callback identity from the caller.
  useLayoutEffect(() => {
    if (!attachTriggerRef || attachmentsDisabled) return
    attachTriggerRef.current = () => {
      // Read focus state synchronously BEFORE the picker steals it.
      // ComposerPopover already restored focus to the textarea by
      // this point if-and-only-if it was focused before the popover
      // opened, so this check accurately reflects the user's
      // intended keyboard state.
      wasInputFocusedAtPickerOpenRef.current = (
        document.activeElement === inputRef?.current
      )
      fileInputRef.current?.click()
    }
    return () => {
      if (attachTriggerRef.current) attachTriggerRef.current = null
    }
  }, [attachTriggerRef, attachmentsDisabled, inputRef])

  // Typing, dictation, paste, and the menus edit whatever the box holds — the
  // draft or a browsed message — without leaving history (contract 8).
  function noteComposerEdit() {
    pendingComposerCaretRef.current = null
    // A Slash commands menu opened over the draft belongs to that exact draft.
    setSlashPrefixDraft(null)
    composerHistory.noteEdit()
  }

  // History moves, queued saves, and the returning draft all put text in the
  // box through this one path, with the same controlled caret handoff as
  // other programmatic edits.
  function showComposerValue(value) {
    pendingComposerCaretRef.current = { value, caret: value.length }
    onInputChange(value)
    // Moving between entries can resolve to the value already shown, so React
    // may not commit a render for the caret layout effect below.
    const textarea = inputRef?.current
    if (textarea && editorText(textarea) === value) {
      try { selectEditorRange(textarea, value.length, value.length) } catch {}
      pendingComposerCaretRef.current = null
    }
  }

  // The hook resets itself when the chat changes, so a traversal or its saved
  // draft never carries into another chat. History list refreshes do not
  // reset it: a queued message can start while the owner is browsing, and that
  // must not erase the draft that Down will restore.
  const composerHistory = useComposerHistory({
    chatId,
    value: input,
    sentHistory: messageHistory,
    queuedMessages,
    showValue: showComposerValue,
    saveQueued: onSaveQueued,
    draftAside,
  })
  const { open: openInComposer, setAside: setAsideFromComposer, escape, openedQueuedKey } = composerHistory

  // The Brain menu's Slash commands entry starts an empty message with "/",
  // which opens the slash menu the same way typing it does. A draft is never
  // replaced: with one in the box the menu opens over it, and the chosen
  // command goes in front of the draft (a long message becomes `/goal …`).
  // A draft that already leads with a command, or is one being typed, is left
  // alone: a second command in front (`/btw /goal …`) would turn the first
  // into plain text.
  useLayoutEffect(() => {
    if (!slashTriggerRef) return undefined
    slashTriggerRef.current = () => {
      setSlashDismissed(false)
      if (!input) composerChangeRef.current('/')
      else if (slashCandidates.length === 0 && !draftLeadsWithCommand(input)) {
        setSlashPrefixDraft(input)
      }
      focusComposerElement(inputRef?.current)
    }
    return () => { slashTriggerRef.current = null }
  }, [slashTriggerRef, input, inputRef, slashCandidates.length])
  // Once the open message starts, its own files went with it; only files added
  // in this edit are still the owner's to place.
  const openedStarted = composerHistory.position?.kind === 'started'
  const editingFiles = openedQueuedKey
    ? queuedEditFiles.filter(file => file.group === openedQueuedKey && !(openedStarted && file.saved))
    : []
  const activeFiles = openedQueuedKey ? editingFiles : pendingFiles
  const startedWithFiles = openedStarted && editingFiles.length > 0
  const backToDraft = useCallback(() => {
    if (composerHistory.saving) return
    if (openedQueuedKey) onDiscardQueuedEditFiles?.(openedQueuedKey)
    escape()
  }, [composerHistory.saving, escape, openedQueuedKey, onDiscardQueuedEditFiles])

  // The queue tray is ChatView's sibling of this bar; its pencil, × and Stop
  // editing reach the box through this caller-owned ref, like
  // attachTriggerRef above.
  useLayoutEffect(() => {
    if (!queuedComposerRef) return undefined
    queuedComposerRef.current = {
      open: (cid) => {
        openInComposer(cid)
        // Focus inside the tap so iOS keeps (or raises) the soft keyboard.
        focusComposerElement(inputRef?.current)
      },
      setAside: setAsideFromComposer,
      back: (fromKeyboard) => {
        backToDraft()
        // Stop editing pressed from the keyboard holds focus, and a collapsed
        // tray removes its row with it: hand focus back to the box. A tap
        // never moved focus, and refocusing would raise the phone keyboard.
        if (fromKeyboard) focusComposerElement(inputRef?.current)
      },
    }
    return () => { queuedComposerRef.current = null }
  }, [queuedComposerRef, openInComposer, setAsideFromComposer, backToDraft, inputRef])

  // The tray marks the row open here; a chat box that goes away takes its
  // mark with it.
  useLayoutEffect(() => {
    const cid = composerHistory.queuedKey
    onQueuedInComposerChange?.(cid ? { cid, saving: composerHistory.saving } : null)
    return () => onQueuedInComposerChange?.(null)
  }, [composerHistory.queuedKey, composerHistory.saving, onQueuedInComposerChange])

  // Programmatic composer edits arrive through the controlled value boundary.
  // Restore their caret after React commits without changing focus or scroll.
  useLayoutEffect(() => {
    const pending = pendingComposerCaretRef.current
    const textarea = inputRef?.current
    if (!pending || pending.value !== input || !textarea) return
    try { selectEditorRange(textarea, pending.anchor ?? pending.caret, pending.caret) } catch {}
    pendingComposerCaretRef.current = null
  }, [input, inputRef])

  // A completed attachment is a complete message in its own right. Feed that
  // through the same primary-action and keyboard-shortcut gate as typed text
  // so an image/file-only draft exposes Send instead of Mic.
  const hasInput = hasSendablePayload(input, activeFiles)
  const hasBlockingFiles = blocksAttachmentSubmission(activeFiles)

  function restoreFocusAfterFilePicker() {
    const shouldRestore = wasInputFocusedAtPickerOpenRef.current
    wasInputFocusedAtPickerOpenRef.current = false
    // The OS picker temporarily replaces the page. Restore the exact state the
    // owner had before opening it, including when they cancel without choosing
    // a file (modern browsers emit `cancel` instead of `change` in that case).
    if (shouldRestore) {
      setTimeout(() => focusComposerElement(inputRef?.current), 0)
    }
  }

  function handleFileSelect(e) {
    const fileList = Array.from(e.target.files || [])
    e.target.value = ''
    if (fileList.length) onAddFiles?.(fileList)
    restoreFocusAfterFilePicker()
  }

  // The latest handler, for the Slash commands entry's click.
  composerChangeRef.current = handleComposerChange
  function handleComposerChange(value) {
    noteComposerEdit()
    onInputChange(value)
  }

  function handlePaste(e) {
    const preferPlainText = pasteAsPlainTextRef.current
    pasteAsPlainTextRef.current = false
    const files = attachmentsDisabled ? [] : pastedFiles(e.clipboardData)
    if (files.length > 0) {
      if (filePasteNeedsDefaultPrevented(e.clipboardData, files)) {
        e.preventDefault()
      }
      onAddFiles?.(files)
      copiedPhoto.forget()
      return
    }

    const textarea = e.currentTarget
    const { start: selectionStart, end: selectionEnd } = editorSelection(textarea)
    // The plain-text chord pastes exactly the copied characters, never
    // formatting. Otherwise a web address pasted over selected text links
    // that text, and copied Möbius text keeps its Markdown.
    const pastedText = preferPlainText
      ? literalMarkdownPasteText(e.clipboardData)
      : linkPasteText(
        editorText(textarea).slice(selectionStart, selectionEnd),
        e.clipboardData?.getData?.('text/plain'),
      ) ?? assistantClipboardText(e.clipboardData)
    if (pastedText === null) return

    e.preventDefault()
    const pasteEvent = e.nativeEvent ?? e
    const applyControlledFallback = () => {
      // Some embedded browsers reject the native editing command. Keep the
      // controlled fallback so Markdown paste itself still works there.
      const next = insertClipboardText(
        input,
        selectionStart,
        selectionEnd,
        pastedText,
      )
      noteComposerEdit()
      pendingComposerCaretRef.current = next
      onInputChange(next.value)
      onInputIntent?.(pasteEvent)
    }

    if (queueClipboardTextUndoably(textarea, pastedText, applyControlledFallback)) return
    applyControlledFallback()
  }

  // Cmd/Ctrl+B, I and E wrap the selection through the same undo-safe edit as
  // paste, then select the wrapped text (or its placeholder) to type over.
  function applyComposerFormatting(textarea, marker) {
    const edit = wrapComposerSelection(
      editorText(textarea),
      editorSelection(textarea).start,
      editorSelection(textarea).end,
      marker,
    )
    const selectWrappedText = () => {
      try { selectEditorRange(textarea, edit.selectionStart, edit.selectionEnd) } catch {}
    }
    const applyControlledFallback = () => {
      noteComposerEdit()
      pendingComposerCaretRef.current = {
        value: edit.value,
        anchor: edit.selectionStart,
        caret: edit.selectionEnd,
      }
      onInputChange(edit.value)
    }
    if (queueClipboardTextUndoably(
      textarea, edit.text, applyControlledFallback, selectWrappedText,
    )) return
    applyControlledFallback()
  }

  const slashCommandValue = command => (slashPrefixing
    ? `${applySlashCommand(command)}${input.replace(/^\s+/, '')}`
    : applySlashCommand(command))
  // Over a draft, a command that cannot take the draft as its text (/context)
  // is shown but cannot be chosen: sending would only be refused.
  const slashCommandFitsDraft = command => !slashPrefixing
    || !chatCommandRejection(mobiusChatCommand(slashCommandValue(command)), provider)
  const slashCommandUsable = command => slashCommandIsAvailable(command, provider)
    && slashCommandFitsDraft(command)

  function acceptSlashCommand(command) {
    if (!command || !slashCommandUsable(command)) return
    if (command.extra) {
      // An app's button works on the draft; the typed "/name" is not part of it.
      const draft = slashPrefixing ? input : ''
      if (!slashPrefixing) handleComposerChange('')
      else setSlashPrefixDraft(null)
      openExtra(composerSlot(chatId), command.extra, composerItem(chatId, draft))
      return
    }
    const value = slashCommandValue(command)
    noteComposerEdit()
    onInputChange(value)
    // The textarea never lost focus (rows suppress pointerdown), but a click
    // accept still needs the caret put back after the controlled update.
    focusComposerElement(inputRef?.current)
    requestAnimationFrame(() => placeCaretAtTextEnd(inputRef?.current))
  }

  // A restored draft starts with its caret at the end, where typing left it,
  // so keyboard focus continues the draft. Once per chat rather than on every
  // focus: later native focus keeps the owner's own selection.
  const caretPlacedForChatRef = useRef(null)
  useLayoutEffect(() => {
    const el = inputRef?.current
    if (!el || !input || caretPlacedForChatRef.current === chatId) return
    caretPlacedForChatRef.current = chatId
    if (el.ownerDocument?.activeElement !== el) placeCaretAtTextEnd(el)
  }, [chatId, input, inputRef])

  const canSubmit = !submissionBlocked && !questionBlocked

  function handleKeyDown(e) {
    // Confirmation keys belong to the input method, never Send or a menu.
    if (e.isComposing || e.nativeEvent?.isComposing || e.keyCode === 229) return
    pasteAsPlainTextRef.current = isPlainTextPasteShortcut(e)
    // The menus claim Enter and the arrows while open — the same keys that
    // otherwise send and walk sent-message history — so they resolve BEFORE
    // both. Keys they don't claim fall through untouched. Mention and slash
    // modes are mutually exclusive (a leading "/" cannot also end in an
    // "@token"), so ordering between them never decides a key.
    const mentionAction = resolveSlashMenuKey(e, {
      open: mentionMatches.length > 0,
      count: mentionMatches.length,
    })
    if (mentionAction) {
      e.preventDefault()
      const total = mentionMatches.length
      if (mentionAction === 'dismiss') setMentionDismissed(true)
      else if (mentionAction === 'next') setMentionIndex((i) => (i + 1) % total)
      else if (mentionAction === 'previous') setMentionIndex((i) => (i - 1 + total) % total)
      else if (mentionAction === 'accept') acceptFileMention(mentionMatches[mentionActiveIndex])
      return
    }

    const slashAction = resolveSlashMenuKey(e, {
      open: slashMatches.length > 0,
      count: slashMatches.length,
    })
    if (slashAction) {
      e.preventDefault()
      const total = slashMatches.length
      if (slashAction === 'dismiss') {
        setSlashDismissed(true)
        setSlashPrefixDraft(null)
      }
      else if (slashAction === 'next') setSlashIndex((i) => (i + 1) % total)
      else if (slashAction === 'previous') setSlashIndex((i) => (i - 1 + total) % total)
      else if (slashAction === 'accept') acceptSlashCommand(slashMatches[slashActiveIndex])
      return
    }

    const formattingMarker = composerFormattingMarker(e)
    if (formattingMarker) {
      e.preventDefault()
      applyComposerFormatting(e.currentTarget, formattingMarker)
      return
    }

    // Esc gives the box back to the draft and drops kept edits. Outside
    // history it stays native; the menus above already claimed theirs.
    if (
      e.key === 'Escape'
      && composerHistory.browsing
      && !e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey
      && !e.isComposing && !e.nativeEvent?.isComposing
    ) {
      e.preventDefault()
      backToDraft()
      return
    }

    const historyDirection = composerHistoryDirection(e)
    const editor = markdownEditorView(inputRef?.current)
    if (historyDirection && editor) {
      const selection = editor.state.selection.main
      const moved = editor.moveVertically(selection, historyDirection === 'newer')
      const caretBox = historyDirection === 'older' && editor.coordsAtPos(selection.head)
      const movedBox = caretBox && editor.coordsAtPos(moved.head)
      const alreadyOnTopRow = caretBox && movedBox && Math.abs(caretBox.top - movedBox.top) < 1
      if (selection.empty && (moved.head === selection.head || alreadyOnTopRow)
          && composerHistory.move(historyDirection)) {
        e.preventDefault()
      }
      return
    }
    const action = resolveComposerEnterAction(e, {
      hasInput,
      canSteer,
      canRequestSteer,
      canSubmitSteer,
      canSendQueue: !!onSendQueue && !submissionBlocked,
      isTouchPrimary: isTouchPrimary(),
    })
    if (!action) return
    e.preventDefault()
    if (action === 'submit' || action === 'submit-steer') {
      submitComposer(e, { steer: action === 'submit-steer' })
      return
    }
    // An empty box asks to steer queued work — unless a message is open here:
    // then Enter belongs to that message (an empty queued edit explains why
    // it can't be saved).
    if (composerHistory.browsing) {
      if (composerHistory.position?.kind === 'queued') composerHistory.submit(editingFiles)
      return
    }
    if (action === 'steer') onSteer()
    if (action === 'send-queue') onSendQueue()
  }

  // Enter and the send button. A queued message open here is saved in place
  // of the original; anything else is sent as a new message, and a draft set
  // aside by history comes back once that send clears the box. The draft's
  // attached files belong to the draft, so an earlier message sent again from
  // history goes without them (`fromHistory`).
  function submitComposer(e, { steer = false } = {}) {
    setSlashPrefixDraft(null)
    const savesQueued = composerHistory.position?.kind === 'queued'
    // If the server just took the row, don't silently turn files from this
    // edit into a new message (or send only the edited text).
    if (startedWithFiles || (savesQueued && hasBlockingFiles)) {
      e?.preventDefault?.()
      return
    }
    if (!savesQueued && !canSubmit) {
      e?.preventDefault?.()
      return
    }
    const fromHistory = composerHistory.browsing
    // A send stops dictation itself. A queued save never reaches it, and the
    // next words would land in the draft that comes back.
    if (savesQueued && listeningRef?.current) onToggleVoice()
    if (composerHistory.submit(editingFiles) === 'handled') {
      e?.preventDefault?.()
      return
    }
    if (steer) onSubmitSteer(e, { fromHistory })
    else onSubmit(e, { fromHistory })
  }

  function handleSubmit(e) {
    submitComposer(e)
  }

  const hasFiles = !!activeFiles?.length
  const touchPrimary = isTouchPrimary()
  const historyKeyHint = composerHistoryKeyHint({
    browsing: composerHistory.browsing,
    hasEntries: composerHistory.hasEntries,
    touch: touchPrimary,
  })
  const historyKeyHintId = `composer-history-keys-${chatId}`

  return (
    // Beside the form, not in it: an app's own form must never send the draft.
    <><ComposerExtras chatId={chatId} hidden={hidden} draft={input} onDraftChange={handleComposerChange} onInternalNav={onInternalNav} />
    <form className="chat__form" onSubmit={handleSubmit}>
      {!attachmentsDisabled && (
        <input
          type="file"
          data-attach="composer"
          aria-label="Attach files to message"
          multiple
          ref={fileInputRef}
          onChange={handleFileSelect}
          onCancel={restoreFocusAfterFilePicker}
          style={{ display: 'none' }}
        />
      )}
      {notice && (
        <div
          className="chat__offline-note"
          role="status"
          aria-live="polite"
          aria-atomic="true"
        >
          {notice}
        </div>
      )}
      {sendFailure && (
        <div
          className="chat__offline-note chat__offline-note--error"
          role="status"
          aria-live="polite"
          aria-atomic="true"
        >
          {sendFailure}
        </div>
      )}
      <SlashMenu
        commands={slashMatches}
        activeIndex={slashActiveIndex}
        onSelect={acceptSlashCommand}
        isAvailable={slashCommandUsable}
        unavailableReason={(command) => (slashCommandIsAvailable(command, provider)
          ? 'Takes no text after it, so it can’t lead this draft.'
          : slashCommandUnavailableReason(command, provider))}
        listId={slashListId}
        optionId={slashOptionId}
      />
      <FileMentionMenu
        files={mentionMatches}
        activeIndex={mentionActiveIndex}
        onSelect={acceptFileMention}
        listId={mentionListId}
        optionId={mentionOptionId}
      />
      <ComposerHistoryStrip
        position={composerHistory.position}
        note={startedWithFiles ? 'The new attachments weren’t sent. Remove them to resend the text.' : composerHistory.note}
        saving={composerHistory.saving}
        draftFileCount={pendingFiles?.length || 0}
        touch={touchPrimary}
        onBack={backToDraft}
      />
      {/* A keyboard has its own paste keys; a phone has no quick way. */}
      {touchPrimary && !attachmentsDisabled && <CopiedPhotoOffer key={chatId} onAddFiles={onAddFiles} />}
      <div className="chat__input-row">
        {leftButtons}
        <div className={`chat__pill${hasFiles ? ' chat__pill--with-attach' : ''}${hasFiles && composerHistory.browsing && !openedQueuedKey ? ' chat__pill--draft-aside' : ''}`}>
          {hasFiles && (
            <FileChips
              files={activeFiles}
              disabled={composerHistory.saving}
              onRemove={openedQueuedKey
                ? id => onRemoveQueuedEditFile?.(editingFiles.find(file => file.id === id))
                : onRemoveFile}
              chatId={chatId}
            />
          )}
          <div className="chat__input-line">
            <ComposerEditor
              key={chatId}
              inputRef={inputRef}
              value={input}
              onChange={handleComposerChange}
              onInputIntent={onInputIntent}
              onPaste={handlePaste}
              onKeyDown={handleKeyDown}
              onKeyUp={() => { pasteAsPlainTextRef.current = false }}
              // Native editing owns selection; explicit app-driven focus
              // still places the caret through focusComposerElement.
              onFocus={() => setSlashInputFocused(true)}
              onBlur={() => {
                setSlashInputFocused(false)
                setSlashPrefixDraft(null)
              }}
              placeholder="Message Möbius…"
              aria-label="Message Möbius…"
              aria-describedby={historyKeyHint ? historyKeyHintId : undefined}
              name="message"
              autoComplete="off"
              // A touch keyboard corrects words itself; the browser's own
              // spelling popup only competes with it. Desktop keeps underlines.
              spellCheck={!touchPrimary}
              // Combobox semantics apply only while the menu is open. Left on
              // permanently they would announce this prose editor as a
              // picker in every ordinary message the user writes.
              {...(slashMatches.length > 0 || mentionMatches.length > 0 ? {
                role: 'combobox',
                'aria-expanded': true,
                'aria-controls': slashMatches.length > 0 ? slashListId : mentionListId,
                'aria-activedescendant': slashMatches.length > 0 ? slashOptionId : mentionOptionId,
                'aria-autocomplete': 'list',
              } : {})}
            />
            {historyKeyHint && (
              <span id={historyKeyHintId} className="chat__sr-only">{historyKeyHint}</span>
            )}
            {rightButtons}
            <PrimaryAction
              sending={sending}
              stopReady={stopReady}
              listening={listening}
              hasInput={hasInput}
              hasUploading={hasBlockingFiles}
              queuedEditBlocked={hasBlockingFiles || composerHistory.saving}
              showSteer={showSteer}
              steerReady={steerReady}
              submissionBlocked={submissionBlocked || startedWithFiles}
              questionBlocked={questionBlocked}
              savesQueued={composerHistory.position?.kind === 'queued'}
              resendsHistory={composerHistory.browsing}
              onSubmit={handleSubmit}
              onStop={onStop}
              stopOffered={stopOffered}
              onSteer={onSteer}
              onToggleVoice={onToggleVoice}
            />
          </div>
        </div>
      </div>
    </form></>
  )
}

export default part('composer', ChatInputBar)
