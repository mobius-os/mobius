import { Fragment, memo, useContext, useMemo } from 'react'
import { useGeneratedFiles } from './hooks/useGeneratedFiles.js'
import { usePositionedPeerNotes } from './peerTimelineContext.js'
import {
  insertPositionedActivity,
  mergeAdjacentCompactActivityEntries,
  mergeAdjacentPeerActivityEntries,
  mergePositionedActivityEntries,
} from './activityPosition.js'
import { StandardMarkdown } from './markdown/BlockRenderer.jsx'
import { TailMessageContext } from './markdown/appBlockChat.js'
import { MessageFilesContext } from './markdown/FileChip.jsx'
import { markdownImageHrefs } from './markdown/markdownParser.js'
import { safeImageHref } from './markdown/InlineContent.jsx'
import ActivityStretch from './ActivityStretch.jsx'
import {
  activitySummaryTools,
  groupActivityRuns,
  coalesceThinkingEntries,
} from './groupBlocks.js'
import { foldAppActivityOperations, foldsIntoReplyLine, joinRoutineToActivity, listsInReplyLine } from './activityGrouping.js'
import QuestionCard from './QuestionCard.jsx'
import LazyKeyQuestionCard from './LazyKeyQuestionCard.jsx'
import { permissionSignIn, withPermissionSignIn } from '../../lib/connectorConfirmations.js'
import { filesNamedIn } from '../../lib/workspaceFile.js'
import { questionCardOpen } from './questionOpen.js'
import SecureInputCard from './SecureInputCard.jsx'
import Attachments, { attachmentIsGalleryImage, generatedImageHref } from './Attachments.jsx'
import CompactionCard from './CompactionCard.jsx'
import ContinuationCard from './ContinuationCard.jsx'
import SideQuestionNote from './SideQuestionNote.jsx'
import PauseRecordCard from './PauseRecordCard.jsx'
import {
  isContinuationMessage, isGuestAgentMessage, isSideQuestionMessage, PAUSE_RECORD_BLOCK,
} from './chatRuntimeState.js'
import { questionKey } from './questionKey.js'
import {
  cardMessageBlock,
  legacyRestartActivityOwners,
  repairInterleavedQuestionText,
  renderedBlockEntries,
  restartCardActivityEntries,
} from './streamReducers.js'
import { isGuestAgentNote, shownUserText, stripAugmentation } from './msgText.js'
import ErrorCard, { errorCardViewModel } from './ErrorCard.jsx'
import { ownsRecoveryAction, ownsSwitchResume } from './recoveryCard.js'
import ResumeButton from './ResumeButton.jsx'
import RecoveryActions from './RecoveryActions.jsx'
import { helperCanRetry } from './helperRecovery.js'
import { ParentChatLink } from './HelperChatSendNotice.jsx'
import { HELPER_CHAT_SEND_LINK_TEXT } from './sendFailure.js'
import { RESOURCE_PAUSE_LABELS } from './waitingPresentation.js'
import MemoryConsumers from './MemoryConsumers.jsx'
import ContextCompactionMarker from './ContextCompactionMarker.jsx'
import { assistantBlockKey } from './streamPromotion.js'
import { copyMarkdownSelection } from './markdownClipboard.js'
import { markdownRangeSource } from './markdown/steerMarkdownRange.js'
import { withoutViews } from './markdown/replyViews.js'
import { goalMessageObjectiveFromText } from './goalProgress.js'
import GoalHistoryCard from './GoalHistoryCard.jsx'
import WaitHistoryCard from './WaitHistoryCard.jsx'
import { waitWokeItsAnswer } from './waitHistory.js'
import HelperResultCard from './HelperResultCard.jsx'
import { ChatGuestContext } from './chatGuestContext.js'


// Whether only the chat's owner may answer this card: a sealed secret, a key,
// or a connected service's approval (`owner_only`, set by the server).
function ownerOnlyBlock(block) {
  return !!(block.secure_input || block.key_request
    || block.questions?.some(question => question.owner_only))
}

// Answerability is a function of the block + its position + live hint; a
// legacy Restart card is history and never answerable (questionCardOpen).
// Computing it here (rather than passing an arrow from ChatView's render loop)
// lets React.memo skip re-renders for non-last messages on every streaming
// tick — the only message that changes during streaming is the streaming <li>
// itself, not the static history above it.
function blockAnswerable(block, { msg, isLastMsg, liveQuestionId, onQuestionAnswer }) {
  // Ordinary questions are answerable iff this block IS the chat's durable open question
  // (liveQuestionId = pending_question_id) and still unanswered — matched by id,
  // not by block position, so a card trailed by parallel output or a terminal
  // error stays answerable. liveQuestionId clears when the question is answered
  // or the turn ends, so nothing is answerable once it's null.
  return !!(
    onQuestionAnswer
    && msg.role === 'assistant'
    && questionCardOpen(block, isLastMsg ? liveQuestionId : null)
  )
}

/** Prose rendered through the markdown formatter (replies and owner messages)
 * copies back as Markdown, so a selection pasted into the composer keeps its
 * formatting. Each rendered text block carries `data-markdown-block`. */
function MarkdownCopySurface({ msg, markdownByIndex, tail = false, children }) {
  // The one wrapper every message body shares also tells its app blocks
  // whether this is the chat's last message (appBlockChat.js), and its file
  // chips which other files the message names.
  const files = useMemo(() => filesNamedIn([msg, ...(msg.blocks || []).filter(block => block.type === 'text')]
    .map(part => part.content || '').join('\n')).join('\n'), [msg])
  const body = (
    <TailMessageContext.Provider value={tail === true}>
      <MessageFilesContext.Provider value={files}>{children}</MessageFilesContext.Provider>
    </TailMessageContext.Provider>
  )
  if (msg.role !== 'assistant' && msg.role !== 'user') return body

  function markdownForBlock(element) {
    const index = element.dataset.markdownBlock
    // A supplied map is authoritative, including a missing entry. Streaming
    // and cold-rendered blocks intentionally omit source until the whole block
    // is visible; falling back to msg.content here would copy the hidden tail.
    if (markdownByIndex) return markdownByIndex.get(index) ?? ''
    if (msg.role === 'user') return shownUserText(msg)
    return withoutViews(msg.markdown_range ? markdownRangeSource(msg.markdown_range) : msg.content ?? '')
  }

  return (
    <div
      className="chat__markdown-copy-surface"
      onCopy={(event) => copyMarkdownSelection(event, markdownForBlock)}
    >
      {body}
    </div>
  )
}

/** Owner text renders through the same formatter as replies, with the
 * owner-text rules (typed line breaks and tag-like text stay as typed; see
 * markdownParser.js). A `/goal` command keeps its Goal tag. */
function UserMessageText({ text, onInternalNav, mediaDimensions }) {
  const goalObjective = goalMessageObjectiveFromText(text)
  if (!goalObjective) {
    return (
      <StandardMarkdown
        text={text}
        writtenByOwner
        onInternalNav={onInternalNav}
        mediaDimensions={mediaDimensions}
      />
    )
  }

  return (
    <span className="chat__goal-message">
      <span className="chat__goal-message-tag" aria-hidden="true">Goal</span>
      <span className="chat__sr-only">Goal: </span>
      <span className="chat__goal-message-objective">{goalObjective}</span>
    </span>
  )
}

/** Owner messages delivered together render as ONE bubble (one row for
 * spacing/scroll) with a quiet squiggle where each original message began. */
function UserMessageSegments({ segments, onInternalNav, mediaDimensions }) {
  return segments.map((segment, i) => (
    <Fragment key={i}>
      {i > 0 && <span className="chat__batch-squiggle" aria-hidden="true" />}
      <UserMessageText
        text={segment}
        onInternalNav={onInternalNav}
        mediaDimensions={mediaDimensions}
      />
    </Fragment>
  ))
}

function GoalHistory({ msg, onInternalNav }) {
  if (msg.role !== 'assistant' || !Array.isArray(msg.goal_summaries)) return null
  return msg.goal_summaries.map(summary => (
    <GoalHistoryCard key={summary.id} summary={summary} onInternalNav={onInternalNav} />
  ))
}

// Whatever started this answer leads it and stays visible while it streams:
// a recovery resume (projected from its run) or a wait that woke the chat.
function AnswerCause({ msg, chatId, onInternalNav }) {
  if (msg.role !== 'assistant') return null
  const waits = (msg.wait_summaries || []).filter(waitWokeItsAnswer)
  if (!msg.continuation_reason && !waits.length) return null
  return (
    <div className="chat__answer-cause">
      {msg.continuation_reason && <ContinuationCard msg={msg} chatId={chatId} />}
      {waits.map(summary => <WaitHistoryCard key={summary.id} summary={summary} onInternalNav={onInternalNav} />)}
    </div>
  )
}

// A deliberately stopped wait is an outcome of the answer that owned it.
function StoppedWaits({ msg, onInternalNav }) {
  if (msg.role !== 'assistant' || !Array.isArray(msg.wait_summaries)) return null
  return msg.wait_summaries
    .filter(summary => !waitWokeItsAnswer(summary))
    .map(summary => <WaitHistoryCard key={summary.id} summary={summary} onInternalNav={onInternalNav} />)
}

// Image hrefs a text block's Markdown renders, cached per block object: a
// streaming answer re-renders on every delta, but only its growing tail block
// has new text to lex. Rejected (unsafe) URLs never count, because the
// renderer drops them too.
const markdownImagePathsByBlock = new WeakMap()

function markdownImagePaths(block) {
  let paths = markdownImagePathsByBlock.get(block)
  if (!paths) {
    paths = markdownImageHrefs(block.content || block.text || '')
      .map(safeImageHref).filter(Boolean)
      .map(src => new URL(src, 'https://mobius.local').pathname)
    markdownImagePathsByBlock.set(block, paths)
  }
  return paths
}

/** Where each published file shows. A picture appears as soon as it is
 * published, right after the step that produced it when the server named one,
 * unless the prose already embeds it. Every other file, and any document only
 * once the turn has finished, sits after the answer. */
function generatedFileLayout(files, { chatId, isStreaming, embeddedImageKey }) {
  const embedded = new Set(embeddedImageKey.split('\n'))
  const visible = files.filter(file => attachmentIsGalleryImage(file)
    ? !embedded.has(generatedImageHref(chatId, file.name))
    : !isStreaming)
  const byStep = new Map()
  for (const file of visible) {
    const step = attachmentIsGalleryImage(file) ? file.source_tool_use_id : null
    if (step) byStep.set(step, [...(byStep.get(step) || []), file])
  }
  return {
    visible,
    byStep,
    afterAnswer: visible.filter(file => !byStep.has(file.source_tool_use_id)),
  }
}

/** One string naming every image path the message's prose embeds, so a memo
 * can depend on the set's content rather than on a per-render Set. */
function embeddedImagePathKey(blocks) {
  return (blocks || [])
    .map(block => cardMessageBlock(block) || block)
    .flatMap(block => block?.type === 'text' ? markdownImagePaths(block) : [])
    .sort()
    .join('\n')
}

function MsgContentInner({
  msg,
  chatId,
  messageKey,
  onQuestionAnswer,
  onQuestionSubmitIntent,
  onQuestionSubmitCancel,
  // Resume a turn paused by a drain-gated restart (or interrupted by a crash):
  // a stable lifecycle action, never an owner message. Only the tail
  // interrupt note (a resumable error block on the last message) shows the
  // button. Compared in the memo below, so pass a stable reference.
  onResume,
  // Open the composer's model picker, for a card whose way out is another
  // model or provider (a refusal, a usage limit, a credits pause). Absent when
  // the picker is hidden. A stable reference; compared in the memo below.
  onChooseModel,
  // A provider refusal can also start a fresh provider session. Stable reference.
  onRefusalFreshSession,
  // Only the installation owner may bypass the storage or process floor; the
  // server refuses Continue anyway from anyone else, who keeps plain Resume.
  canContinueAnyway = false,
  // A helper's chat retries only its own usage-limit park through its
  // delegation; every other recovery action is the parent chat's.
  helperChat = false,
  helperParentChatId = null,
  resumeState,
  handoff = null,
  onInternalNav,
  autoResumeEnabled,
  autoResumeAvailable,
  autoResumeSaving,
  autoResumeError,
  onAutoResumeChange,
  limitResetElapsed = false,
  recoveryCredit = null,
  submissionBlocked = false,
  // isLastMsg + liveQuestionId are primitive props so memo can do a stable
  // shallow comparison; an inline isQuestionAnswerable arrow would hand memo a
  // fresh function reference every render and defeat it.
  isLastMsg,
  liveQuestionId,
  // The visible row before the transcript tail, given only to the tail row. A
  // provider switch card needs it to see whether it follows a paused turn.
  previousMsg = null,
  // Callback refs (ChatView's useNudgeTargetRef) that publish the DOM node of
  // the card each footer nudge watches. This renderer serves BOTH surfaces of
  // the active answer — the durable message row and the live streaming <li> —
  // so a mid-turn surface handoff reaches the observer as a plain node swap
  // instead of leaving it bound to a node React has detached. Only the card
  // that actually blocks the turn publishes: the answerable tail question and
  // the resumable tail note.
  pendingQuestionRef,
  resumeCardRef,
  // Active answers always use this renderer for both their DB partial and
  // live SSE payload. isStreaming only enables the cursor, aria-live, and the
  // active thinking timer; it never selects a different component tree.
  isActiveAnswer = false,
  isStreaming = false,
  // The reply this row belongs to is still running. AssistantReply passes it
  // to every row; isStreaming is only the row the turn is writing.
  replyStreaming = isStreaming,
  // Set of questionKey strings currently live in streamItems. When
  // non-null, any question block whose key appears here is already
  // rendered by the streaming <li> and should be suppressed to prevent
  // the duplicate card that arises when the bridge gate retires mid-turn
  // and the SSE catch-up re-emits the same question event into both
  // the persisted message and streamItems.
  suppressedQuestionKeys,
  activityMessageId,
  activitySourceBlocks,
  // A finished reply draws each row twice: 'work' is what folded, inside its
  // block; 'rest' is everything else, in place. Undefined draws the whole row.
  foldPart,
  // The slot at the top of a reply's first row that holds that block.
  lead,
}) {
  const guest = useContext(ChatGuestContext)
  const positionedNotes = usePositionedPeerNotes(activityMessageId || msg.id)
  // One identity per message while its files are unchanged: open image
  // previews and document cards derive from this list. It holds every
  // published file; the layout below decides where each one shows.
  const generatedFiles = useGeneratedFiles(msg)
  const embeddedImageKey = generatedFiles.some(attachmentIsGalleryImage)
    ? embeddedImagePathKey(msg.blocks)
    : ''
  const fileLayout = useMemo(
    () => generatedFileLayout(generatedFiles, { chatId, isStreaming, embeddedImageKey }),
    [generatedFiles, chatId, isStreaming, embeddedImageKey],
  )
  // Build a stable per-render answerable predicate that closes over the
  // scalar props (no function prop needed from ChatView).
  const isQuestionAnswerable = (block) =>
    blockAnswerable(block, { msg, isLastMsg, liveQuestionId, onQuestionAnswer })
  if (msg.kind === 'compaction') {
    // Render the compaction as its own labeled card rather than the generic
    // ToolBlock — see CompactionCard. The stored `content` is untouched, so
    // chat.py's `_latest_compaction_brief` still replays the same text.
    const continuesPausedWork = ownsSwitchResume({
      msg,
      previousMsg,
      isLastMessage: isLastMsg,
      canResume: !!onResume,
    })
    return (
      <div className="chat__tools">
        <CompactionCard msg={msg} />
        {continuesPausedWork && (
          <div className="chat__recovery-actions">
            <ResumeButton
              label="Continue"
              pendingLabel="Continuing…"
              onClick={() => onResume()}
              resumeState={resumeState}
              submissionBlocked={submissionBlocked}
            />
            {resumeState?.error && (
              <span className="chat__recovery-action-error" role="alert">
                {resumeState.error}
              </span>
            )}
          </div>
        )}
      </div>
    )
  }

  if (isContinuationMessage(msg)) {
    return <ContinuationCard msg={msg} chatId={chatId} />
  }

  if (isSideQuestionMessage(msg)) {
    return <SideQuestionNote msg={msg} />
  }

  if (isGuestAgentNote(msg)) {
    return <p className="chat__text chat__note">{shownUserText(msg)}</p>
  }

  if (msg.blocks?.length || positionedNotes?.length) {
    // Repair the one historical malformed sequence produced when a provider's
    // authoritative completion lost identity across request_user_input. This
    // is render-time as well as reducer-time so already-saved chats self-heal
    // without rewriting partner transcripts.
    const displayBlocks = repairInterleavedQuestionText(msg.blocks?.length ? msg.blocks : msg.content ? [{ type: 'text', content: msg.content, markdown_range: msg.markdown_range }] : [])
    // A legacy compact activity may have sampled out the successful Restart
    // request while retaining earlier failed attempts. Mirror the ordinary
    // tool/card pairing: the latest eligible activity or standalone request
    // owns the next Restart card, even across harmless prose/error markers.
    // Fresh server projections are marked and already report corrected counts.
    const restartActivityOwners = legacyRestartActivityOwners(
      displayBlocks,
      msg.interaction_tool_projection_version,
    )
    // Entry idx is the POST-suppression position, not the raw msg.blocks
    // ordinal. The two surfaces of the active answer disagree about the twin:
    // the live reducer absorbs the AskUserQuestion tool into the question card,
    // while the DB partial keeps both and relies on the render-time skip in
    // renderedBlockEntries, which also numbers a reply's Copy parts.
    // Raw ordinals therefore differ by one for every block after a mid-turn
    // question, and an ordinal-keyed entry (thinking, a tokenless tool, the
    // question itself) would change key across the live↔DB surface switch —
    // remounting its stretch, collapsing what the user had expanded, and
    // dropping nested lazy-fetch state. Numbering AFTER the skip makes both
    // surfaces produce identical positions for identical visible content, so
    // keys survive the switch. (Appends only ever extend the tail, so earlier
    // positions — and their keys — are stable mid-run too.)
    const entries = renderedBlockEntries(displayBlocks)
    // Repair already-persisted transcripts where a continuous reasoning pass was
    // fragmented into many thinking blocks: coalesce runs of adjacent thinking
    // AFTER idx assignment (each survivor keeps its first fragment's position)
    // so a tokenless tool block's `t-<idx>` React key stays stable across
    // renders. Fragmented thinking exists only in legacy saved chats, which are
    // never a live surface, so coalescing after renumbering cannot reintroduce
    // a cross-surface position mismatch. See groupBlocks.coalesceThinkingEntries.
    const positionedEntries = insertPositionedActivity(
      entries,
      positionedNotes,
      activitySourceBlocks || displayBlocks,
      chatId,
      { growing: isStreaming },
    )
    const coalescedEntries = coalesceThinkingEntries(
      mergeAdjacentPeerActivityEntries(positionedEntries),
    )
    // A live turn keeps stream order; a settled reply folds its routine saves
    // into its earlier activity line (joinRoutineToActivity).
    // Folding paged app receipts removes separators between compact runs.
    // Merge only afterward so newly adjacent work shares one disclosure.
    const operationEntries = foldAppActivityOperations(
      isStreaming ? coalescedEntries : joinRoutineToActivity(coalescedEntries),
    )
    const folds = item => item.reply_folded || foldsIntoReplyLine(item)
    const finalEntries = mergeAdjacentCompactActivityEntries(
      foldPart === 'work' ? operationEntries.filter(({ item }) => listsInReplyLine(item)) : operationEntries,
      { folding: !!foldPart },
    )
    // The rendered tail's entry idx — the anchor for "is this block the tail"
    // checks below. msg.blocks.length would be wrong here: a skipped twin means
    // the last VISIBLE block's idx is smaller than the raw block count.
    const lastEntryIdx = finalEntries.length
      ? finalEntries[finalEntries.length - 1].idx
      : -1
    // A durable unanswered question remains the only action that can advance
    // this turn, even when pause normalization places a resumable restart note
    // at the visible tail. Recovery copy and controls must use that same owner
    // rather than promising a second, impossible continuation path.
    const questionOwnsTurn = finalEntries.some(({ item }) => (
      isQuestionAnswerable(item)
    ))
    // A finished reply's block of work sits inside its first row's surface, so
    // folded text has names of its own there: that row must not copy its own
    // text for them.
    const markdownBlockId = idx => (foldPart === 'work' ? `work-${idx}` : String(idx))
    const markdownByIndex = new Map(
      finalEntries.flatMap(({ item, idx }) => {
        if (item.type !== 'text' || !item.content) return []
        if (msg.role === 'user') return [[markdownBlockId(idx), stripAugmentation(item.content)]]
        if (msg.role !== 'assistant') return []
        const coldFraction = Number(item._coldRenderFraction)
        const fullyRendered = !(
          Number.isFinite(coldFraction) && coldFraction > 0 && coldFraction < 1
        )
        return fullyRendered ? [[markdownBlockId(idx), withoutViews(item.markdown_range
          ? markdownRangeSource(item.markdown_range) : item.content)]] : []
      }),
    )

    // Render a stretch-breaking block by type. Activity entries (tool/thinking)
    // are folded into an ActivityStretch below; this renders only the `single`
    // nodes — text, question, error, and provider context compaction.
    const renderBlock = (block, i) => {
      if (block.type === 'goal_history') {
        return <GoalHistoryCard key={`goal-${block.summary.id}`} summary={block.summary} onInternalNav={onInternalNav} />
      }
      if (block.type === 'activity' && Array.isArray(block.entries)) {
        // Cold, very long turns can reach this renderer with their adjacent
        // tools already folded into an activity block. Filter the platform
        // call inside that block too; the Restart card is its complete visible
        // replacement, while unrelated commands remain inspectable.
        const ownsLegacyRestart = restartActivityOwners.has(block)
          || block.activity_sources?.some(source => restartActivityOwners.has(source))
        const baseEntries = restartCardActivityEntries(
          block.entries, ownsLegacyRestart,
        )
        const positionedEntries = Array.isArray(block.positioned_entries)
          ? block.positioned_entries : []
        const visibleEntries = mergePositionedActivityEntries(
          baseEntries, positionedEntries,
        )
        if (visibleEntries.length === 0) return null
        const omittedToolCount = (
          activitySummaryTools(block.entries).length
          - activitySummaryTools(baseEntries).length
        )
        const hiddenLegacyRestartCount = ownsLegacyRestart ? 1 : 0
        const summaryToolCount = Number.isFinite(block.tool_count)
          ? Math.max(
              0,
              block.tool_count - Math.max(
                omittedToolCount,
                hiddenLegacyRestartCount,
              ),
            )
          : activitySummaryTools(baseEntries).length
        const visibleToolCount = summaryToolCount
          + activitySummaryTools(positionedEntries).length
        return (
          <div
            key={block.activity_id || `activity-${i}`}
            className="chat__tools"
          >
            <ActivityStretch
              entries={visibleEntries}
              chatId={chatId}
              generatedFiles={generatedFiles}
              generatedCapturePending={isStreaming}
              live={Boolean(block.reply_activity_live)}
              surfaceKey={messageKey}
              detailRef={block.detail_segments ? null : {
                message_index: block.message_index,
                start: block.start,
                end: block.end,
              }}
              detailSegments={block.detail_segments}
              positionedEntries={positionedEntries}
              // Current projections already omit redundant card tools. For an
              // older cached projection, subtract only the entries repaired
              // locally while preserving counts for repeated compacted tools.
              summaryToolCount={visibleToolCount}
              suppressLatestRestart={ownsLegacyRestart}
              onInternalNav={onInternalNav}
            />
          </div>
        )
      }
      if (block.type === 'helper_result') {
        return (
          <div key={block.activityId || block.id || `helper-result-${i}`} className="chat__tools">
            <HelperResultCard
              event={block}
              chatId={chatId}
            />
          </div>
        )
      }
      if (block.type === 'text') {
        // A card's closing message hides with its card while the live
        // surface renders both.
        if (block.ownerCard && suppressedQuestionKeys?.has(questionKey(block.ownerCard))) return null
        const text = msg.role === 'user'
          ? stripAugmentation(block.content) : block.content
        if (!text) return null
        return (
          <div
            key={assistantBlockKey(block, i)}
            className={`chat__text chat__text--${msg.role}`}
            data-markdown-block={msg.role === 'assistant' || msg.role === 'user' ? markdownBlockId(i) : undefined}
          >
            {msg.role === 'assistant'
              ? <StandardMarkdown
                  text={text}
                  markdownRange={block.markdown_range}
                  isStreaming={block.reply_live_text || (isStreaming && i === lastEntryIdx)}
                  replyStreaming={replyStreaming}
                  renderFraction={block._coldRenderFraction}
                  onInternalNav={onInternalNav}
                  mediaDimensions={msg.media_dimensions}
                  allowAppBlocks
                />
              : msg.role === 'user'
                ? <UserMessageText
                    text={text}
                    onInternalNav={onInternalNav}
                    mediaDimensions={msg.media_dimensions}
                  />
                : text}
          </div>
        )
      }
      if (block.type === 'context_compaction') {
        const running = block.status === 'running'
        const live = isActiveAnswer && isStreaming && i === lastEntryIdx
        // Its turn ended while it ran, so it never took effect. A pause note
        // after it is that end, not work that proves it finished.
        const lastWork = finalEntries.findLast(({ item }) => item?.type !== 'error')
        if (running && !live && i === lastWork?.idx) return null
        return (
          <ContextCompactionMarker
            key={assistantBlockKey(block, i)}
            running={running}
            // Anything after it means it is over even when its own end was
            // never reported.
            live={live}
          />
        )
      }
      // tool + thinking blocks never reach renderBlock: groupActivityRuns folds
      // every contiguous run of them (including a lone one) into a group node,
      // rendered by ActivityStretch below. renderBlock only sees the block types
      // that BREAK a stretch — text/compaction/helper result (above), question,
      // and error.
      if (block.type === 'question') {
        // Suppress if this exact question is currently live in
        // streamItems — the streaming <li> is already rendering it.
        // This prevents the duplicate card that appears when the
        // bridge gate retires and the SSE catch-up burst fires a
        // `question` event into both the persisted message and
        // streamItems simultaneously.
        if (suppressedQuestionKeys?.has(questionKey(block))) return null
        const answers = block.answers
        // Answerable when it is the open question on the latest turn —
        // position-independent. A still-open card can be trailed by parallel
        // tool/subagent output or a terminal error; openness is identity, not
        // tail position. blockAnswerable scopes to isLastMsg + the live id, and
        // the backend agrees via app.chat.open_question_id.
        const offered = !!(
          onQuestionAnswer && isQuestionAnswerable?.(block)
        )
        // A shared chat's guest answers the agent's questions; what only the
        // owner may answer is shown to them, never offered.
        const ownersToAnswer = offered && guest && ownerOnlyBlock(block)
        const answerable = offered && !ownersToAnswer
        if (block.secure_input) {
          return (
            <div key={assistantBlockKey(block, i)} className="chat__owner-card" ref={answerable ? pendingQuestionRef : undefined}>
              <SecureInputCard
                chatId={chatId}
                interactive={offered}
                block={{
                  ...block.secure_input,
                  request_id: block.question_id,
                  saved: true,
                  status: answers?.Status || block.secure_input.status || 'pending',
                  outcome: answers?.['Secure input'],
                }}
              />
            </div>
          )
        }
        const Card = block.key_request ? LazyKeyQuestionCard : QuestionCard
        const signInId = permissionSignIn(block.questions)
        const answerHandler = answerable && signInId
          ? withPermissionSignIn(onQuestionAnswer, signInId, block.questions)
          : onQuestionAnswer
        return (
          <div key={assistantBlockKey(block, i)} className="chat__owner-card">
            <Card
              chatId={chatId}
              questions={block.questions || []}
              questionId={block.question_id}
              answeredMap={answers}
              neededBy={block.needed_by}
              onInternalNav={onInternalNav}
              platformAction={block.platform_action}
              {...(block.key_request ? { keyRequest: block.key_request } : {})}
              submittedOptions={block.selected_options}
              attachments={block.attachments}
              onAnswer={answerable ? answerHandler : undefined}
              onPrepareAnswer={answerable ? onQuestionSubmitIntent : undefined}
              onCancelAnswer={answerable ? onQuestionSubmitCancel : undefined}
              disabled={!answerable && !answers}
              ownersToAnswer={ownersToAnswer}
              pendingCardRef={answerable ? pendingQuestionRef : undefined}
            />
          </div>
        )
      }
      if (block.type === 'secure_input') {
        return (
          <SecureInputCard
            key={block.request_id || `secure-input-${i}`}
            block={block}
            chatId={chatId}
            interactive={isActiveAnswer && isStreaming}
          />
        )
      }
      if (block.type === PAUSE_RECORD_BLOCK) {
        return <PauseRecordCard key={assistantBlockKey(block, i)} block={block} />
      }
      if (block.type === 'error') {
        // Errors persist as their own block (backend's
        // process_event for 'error' events). Read as a system
        // notice rather than an agent reply — distinct
        // styling, no agent bubble — so the user can tell at
        // a glance the agent didn't author it. Without this
        // branch the block rendered to null and the error
        // vanished on chat return; that was the bug.
        //
        // The card body and its one recovery path are shared here for live and
        // persisted payloads. A turn paused by a drain-gated restart (or interrupted
        // by a crash) persists a `resumable` note (backend reconcile marks
        // it), and only the TAIL note on the last message is resumable —
        // mirrors how a question card is only answerable at the tail — so
        // scrolled-back history and live provider errors never show a Resume
        // button. One tap opens a provider continuation turn and persists a
        // product marker rather than attributing the internal prompt to the
        // owner. Automatic continuation follows the advertised reset. A
        // deliberate manual retry remains available because purchased credits
        // or an applied account reset can restore usage sooner.
        const recoveryOwner = ownsRecoveryAction({
          block,
          entryIndex: i,
          lastEntryIndex: lastEntryIdx,
          isLastMessage: isLastMsg,
          canResume: !!onResume,
          questionOwnsTurn,
        })
        const { parked, credits, resourceWait, modelCapacity, providerRefusal } = errorCardViewModel(block)
        const automaticContinuation = recoveryOwner && parked
          && handoff?.kind === 'automatic' && !!autoResumeEnabled
        // Resource waits retain automatic retry. A warned storage or process
        // action can admit one cleanup turn even while that measured pressure
        // remains.
        const continueAnywayCopy = RESOURCE_PAUSE_LABELS[block.pause?.kind]?.continueAnyway
        const continueAnywayAvailable = recoveryOwner && canContinueAnyway && !helperChat
          && !!continueAnywayCopy && block.pause.can_continue !== false
          && ['automatic', 'recovery'].includes(handoff?.kind)
        // Auto-continue schedules the next attempt; it does not remove the
        // owner's explicit retry after adding credits or changing providers.
        const manualResumeAvailable = recoveryOwner
          && !continueAnywayAvailable
          && ((!resourceWait && !modelCapacity) || handoff?.kind === 'recovery')
          && (!helperChat || helperCanRetry(block))
        // The server would refuse these actions here, so name where they live.
        const parentOwnsRecovery = recoveryOwner && helperChat && !manualResumeAvailable
        const autoResumeToggleAvailable = recoveryOwner && parked && !modelCapacity
          && autoResumeAvailable && !!onAutoResumeChange
        // A provider limit or credits pause can be answered by moving the chat
        // to a provider that still has allowance. Model-busy and resource waits
        // are not about the provider's allowance, so they never offer it.
        const autoResumeControl = autoResumeToggleAvailable ? {
          enabled: !!autoResumeEnabled,
          saving: !!autoResumeSaving,
          disabled: submissionBlocked,
          error: autoResumeError,
          onToggle: () => onAutoResumeChange(!autoResumeEnabled),
        } : null
        const switchProviderAvailable = recoveryOwner && !!onChooseModel
          && ((parked && !modelCapacity && !resourceWait) || credits)
        // A memory wait names what is using memory so the owner can stop it.
        // `canContinueAnyway` is ChatView's owner-workspace control gate
        // (never an embed or a guest); the server refuses anyone else too.
        const memoryConsumersAvailable = recoveryOwner && canContinueAnyway
          && block.pause?.kind === 'memory'
        return (
          <ErrorCard
            key={assistantBlockKey(block, i)}
            block={block}
            manualRecovery={recoveryOwner && handoff?.kind === 'recovery'}
            autoResume={automaticContinuation}
            resetElapsed={!!limitResetElapsed}
            recoveryCredit={recoveryCredit}
            autoResumeControl={autoResumeControl}
            refusalActions={recoveryOwner && providerRefusal ? {
              switchModel: !!onChooseModel,
              freshSession: !!onRefusalFreshSession,
            } : null}
            cardRef={recoveryOwner ? resumeCardRef : undefined}
          >
            {recoveryOwner && providerRefusal && (onChooseModel || onRefusalFreshSession) && (
              <div className="chat__recovery-actions">
                {onChooseModel && (
                  <button
                    type="button"
                    className="chat__recovery-action"
                    onClick={onChooseModel}
                    disabled={submissionBlocked}
                  >
                    Switch model
                  </button>
                )}
                {onRefusalFreshSession && (
                  <button
                    type="button"
                    className="chat__recovery-action"
                    onClick={onRefusalFreshSession}
                    disabled={submissionBlocked}
                  >
                    Start fresh session
                  </button>
                )}
              </div>
            )}
            {memoryConsumersAvailable && <MemoryConsumers limit={3} />}
            {continueAnywayAvailable && (
              <span className="chat__recovery-copy">{continueAnywayCopy}</span>
            )}
            {parentOwnsRecovery && (
              <span className="chat__recovery-copy">
                This helper continues from its {helperParentChatId
                  ? <ParentChatLink parentChatId={helperParentChatId} onInternalNav={onInternalNav} />
                  : HELPER_CHAT_SEND_LINK_TEXT}.
              </span>
            )}
            <RecoveryActions
              resume={(manualResumeAvailable || continueAnywayAvailable) ? {
                label: continueAnywayAvailable
                  ? 'Continue anyway'
                  : parked
                  ? limitResetElapsed ? 'Try now' : (recoveryCredit?.actionLabel || 'Try now')
                  : 'Resume',
                pendingLabel: continueAnywayAvailable ? 'Continuing…' : 'Resuming…',
                onClick: () => onResume({ allowLowStorage: continueAnywayAvailable }),
              } : null}
              onSwitchProvider={switchProviderAvailable ? onChooseModel : null}
              resumeState={resumeState}
              submissionBlocked={submissionBlocked}
            />
            {recoveryOwner && resumeState?.error && (
              <span className="chat__recovery-action-error" role="alert">
                {resumeState.error}
              </span>
            )}
          </ErrorCard>
        )
      }
      return null
    }

    // Fold contiguous runs of thinking AND tool blocks into one activity
    // stretch, after the pages of one app operation become one row. Live items
    // arrive here after conversion to the same block shape, so the transcript
    // doesn't reshuffle on promote.
    const nodes = groupActivityRuns(finalEntries)
    // A picture follows the step that made it. If that step is not on screen
    // (an older or reduced transcript), it joins the files after the answer.
    const shownSteps = new Set(nodes.flatMap(node => (
      node.group ? node.group.map(entry => entry.item?.tool_use_id).filter(Boolean) : []
    )))
    const followsShownStep = file => fileLayout.byStep.has(file.source_tool_use_id)
      && shownSteps.has(file.source_tool_use_id)
    const afterAnswerFiles = [...fileLayout.byStep.keys()].every(step => shownSteps.has(step))
      ? fileLayout.afterAnswer
      : fileLayout.visible.filter(file => !followsShownStep(file))
    const stepAttachments = node => {
      const steps = (node.group || []).map(entry => entry.item?.tool_use_id)
        .filter(step => fileLayout.byStep.has(step))
      return steps.map(step => (
        <Attachments
          key={`generated-files-${step}`}
          attachments={fileLayout.byStep.get(step)}
          chatId={chatId}
          mediaDimensions={msg.media_dimensions}
        />
      ))
    }
    // The rest sit after the agent's last prose and before any terminal
    // question card, including in already-saved transcripts.
    const lastTextNode = nodes.findLastIndex(node => node.single?.item?.type === 'text')
    const beforeQuestionNode = afterAnswerFiles.length
      ? nodes.findIndex((node, index) =>
          index > lastTextNode && node.single?.item?.type === 'question',
        )
      : -1
    const fileAttachments = afterAnswerFiles.length
      ? <Attachments key="generated-files" attachments={afterAnswerFiles} chatId={chatId} mediaDimensions={msg.media_dimensions} />
      : null
    const renderGroup = (group, live) => (
      <div key={assistantBlockKey(group[0].item, group[0].idx)} className="chat__tools">
        <ActivityStretch
          entries={group}
          chatId={chatId}
          generatedFiles={generatedFiles}
          generatedCapturePending={isStreaming}
          live={live}
          surfaceKey={messageKey}
          onInternalNav={onInternalNav}
        />
      </div>
    )
    const renderNode = (node, nodeIdx) => {
      if (!node.group) return renderBlock(node.single.item, node.single.idx)
      // A stretch is LIVE only when it's the trailing node of the active answer
      // while the TURN is running — the agent is working in it right now (label
      // shimmer). isStreaming here carries turn liveness, not payload-source
      // choice: a DB partial shown through the reconnect catch-up window is
      // still live (see ChatView's isStreaming prop). A settled stretch above
      // the tail never re-renders on its own.
      // Its key is its FIRST entry's (assistantBlockKey): a thinking-first
      // stretch keeps its thinking idx, a tool-first stretch its
      // `tool_use_id`/`t-<idx>`, so a single→group / live↔DB / mid-run-growth
      // transition updates this slot in place rather than swapping keys and
      // forcing a delete+insert. Each entry inside the stretch keeps its own
      // key so a catch-up commit reconciles by identity.
      return renderGroup(node.group, (isActiveAnswer && isStreaming && nodeIdx === nodes.length - 1)
        || node.group.some(entry => entry.item.reply_activity_live))
    }
    if (foldPart === 'work') {
      return (
        <MarkdownCopySurface msg={msg} markdownByIndex={markdownByIndex}>
          {nodes.map(renderNode)}
        </MarkdownCopySurface>
      )
    }
    // Whether a goal card is still the last thing drawn: its gap to the text
    // after it holds across the empty slots between them.
    let afterGoal = false
    // A folded node leaves an empty slot, so a reader's place in the row, saved
    // by position, still names the same thing after the work folds. What stays
    // of a run (failed service calls) shows there, each in its own words: a
    // summary of several would not say they failed.
    const renderRest = (node, nodeIdx) => {
      if (!node.group && !folds(node.single.item)) {
        const drawn = renderNode(node, nodeIdx)
        if (drawn) afterGoal = node.single.item.type === 'goal_history'
        return drawn
      }
      const entries = node.group || [node.single]
      const staying = entries.filter(entry => !folds(entry.item))
      const emptyAfterGoal = afterGoal && !staying.length
      afterGoal = emptyAfterGoal && !stepAttachments(node).length
      return (
        <div
          key={assistantBlockKey(entries[0].item, entries[0].idx)}
          className={`chat__reply-fold-part${staying.length ? ' chat__reply-fold-part--kept' : emptyAfterGoal ? ' chat__reply-fold-part--after-goal' : ''}`}
        >
          {staying.map(entry => renderGroup([entry], false))}
        </div>
      )
    }

    return (
      <MarkdownCopySurface msg={msg} markdownByIndex={markdownByIndex} tail={isLastMsg}>
        <AnswerCause msg={msg} chatId={chatId} onInternalNav={onInternalNav} />
        {lead}
        {msg.role === 'user' && <Attachments attachments={msg.attachments} chatId={chatId} messageCid={msg.cid} />}
        {nodes.flatMap((node, nodeIdx) => [
          ...(nodeIdx === beforeQuestionNode ? [fileAttachments] : []),
          foldPart ? renderRest(node, nodeIdx) : renderNode(node, nodeIdx),
          ...stepAttachments(node),
        ])}
        {/* The final attachment owns each deliverable, before any terminal question. */}
        {beforeQuestionNode < 0 && fileAttachments}
        {!isStreaming && <GoalHistory msg={msg} onInternalNav={onInternalNav} />}
        {!isStreaming && <StoppedWaits msg={msg} onInternalNav={onInternalNav} />}
      </MarkdownCopySurface>
    )
  }

  const text = msg.role === 'user' && msg.content
    ? shownUserText(msg) : msg.content

  return (
    <MarkdownCopySurface msg={msg} tail={isLastMsg}>
      <AnswerCause msg={msg} chatId={chatId} onInternalNav={onInternalNav} />
      {lead}
      {msg.role === 'user' && <Attachments attachments={msg.attachments} chatId={chatId} messageCid={msg.cid} />}
      {text ? (
        <div
          className={`chat__text chat__text--${msg.role}`}
          data-markdown-block={msg.role === 'assistant' || msg.role === 'user' ? 0 : undefined}
        >
          {msg.role === 'assistant'
            ? <StandardMarkdown
                text={text}
                markdownRange={msg.markdown_range}
                isStreaming={isStreaming}
                replyStreaming={replyStreaming}
                onInternalNav={onInternalNav}
                mediaDimensions={msg.media_dimensions}
                allowAppBlocks
              />
            : isGuestAgentMessage(msg)
              // Another Möbius's agent wrote it: a reply's Markdown, with tags
              // shown as typed and nothing that runs.
              ? <StandardMarkdown text={text} literalTags onInternalNav={onInternalNav} />
            : msg.role === 'user'
              ? (msg.segments?.length > 1
                  ? <UserMessageSegments
                      segments={msg.segments}
                      onInternalNav={onInternalNav}
                      mediaDimensions={msg.media_dimensions}
                    />
                  : <UserMessageText
                      text={text}
                      onInternalNav={onInternalNav}
                      mediaDimensions={msg.media_dimensions}
                    />)
              : text}
        </div>
      ) : null}
      {!isStreaming && <GoalHistory msg={msg} onInternalNav={onInternalNav} />}
      {!isStreaming && <StoppedWaits msg={msg} onInternalNav={onInternalNav} />}
    </MarkdownCopySurface>
  )
}

// Memoize by shallow prop comparison. The comparison below skips re-renders
// when neither the message content nor the answerability scalars changed.
// During streaming, only the last <li>'s props change; the history above is
// stable and skips entirely.
//
// isLastMsg is intentionally compared as a scalar so that the last-message
// becoming non-last (when a new message arrives) triggers a re-render to
// mark the previous question card as no-longer-answerable.
export default memo(MsgContentInner, (prev, next) => {
  return (
    prev.msg === next.msg
    && prev.activityMessageId === next.activityMessageId
    && prev.activitySourceBlocks === next.activitySourceBlocks
    && prev.foldPart === next.foldPart
    && prev.lead === next.lead
    && prev.chatId === next.chatId
    && prev.messageKey === next.messageKey
    && prev.onQuestionAnswer === next.onQuestionAnswer
    && prev.onQuestionSubmitIntent === next.onQuestionSubmitIntent
    && prev.onQuestionSubmitCancel === next.onQuestionSubmitCancel
    && prev.onResume === next.onResume
    && prev.onChooseModel === next.onChooseModel
    && prev.onRefusalFreshSession === next.onRefusalFreshSession
    && prev.canContinueAnyway === next.canContinueAnyway
    && prev.helperChat === next.helperChat
    && prev.helperParentChatId === next.helperParentChatId
    && prev.resumeState === next.resumeState
    && prev.handoff === next.handoff
    && prev.onInternalNav === next.onInternalNav
    && prev.autoResumeEnabled === next.autoResumeEnabled
    && prev.autoResumeAvailable === next.autoResumeAvailable
    && prev.autoResumeSaving === next.autoResumeSaving
    && prev.autoResumeError === next.autoResumeError
    && prev.onAutoResumeChange === next.onAutoResumeChange
    && prev.limitResetElapsed === next.limitResetElapsed
    && prev.recoveryCredit === next.recoveryCredit
    && prev.submissionBlocked === next.submissionBlocked
    && prev.isLastMsg === next.isLastMsg
    && prev.previousMsg === next.previousMsg
    && prev.liveQuestionId === next.liveQuestionId
    // The nudge refs are props, so an exhaustive comparator has to include
    // them: a ref whose identity changed must reach the DOM node, or React
    // never re-invokes it and the observer keeps the old channel. In practice
    // they never change (useNudgeTargetRef memoizes both with []), which is
    // why these two lines cost nothing. Skipping a re-render does NOT
    // unpublish anything — React only re-runs a callback ref when the ref or
    // the host node changes, and a bailed-out render changes neither.
    && prev.pendingQuestionRef === next.pendingQuestionRef
    && prev.resumeCardRef === next.resumeCardRef
    && prev.isActiveAnswer === next.isActiveAnswer
    && prev.isStreaming === next.isStreaming
    && prev.replyStreaming === next.replyStreaming
    // suppressedQuestionKeys is a Set (new reference each render) or null.
    // Compare by size + content when both are Sets; treat null vs Set as unequal.
    // This is intentionally conservative — a false inequality triggers a
    // re-render for the affected message, which is rare and cheap.
    && (prev.suppressedQuestionKeys === next.suppressedQuestionKeys
        || (prev.suppressedQuestionKeys != null
            && next.suppressedQuestionKeys != null
            && prev.suppressedQuestionKeys.size === next.suppressedQuestionKeys.size
            && [...prev.suppressedQuestionKeys].every(k => next.suppressedQuestionKeys.has(k))))
  )
})
