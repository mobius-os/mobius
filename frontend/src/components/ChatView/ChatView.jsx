import { trayHelpers } from './goalHelpers.js'
import NewChatLayers from '../AppExtras/NewChatLayers.jsx'
import { LocalAnswersContext } from './localAnswersContext.js'
import { ChatSurfaceHiddenContext } from './chatSurfaceHiddenContext.js'
import { ChatGuestContext } from './chatGuestContext.js'
import { DraftContext } from './draftContext.js'
import { ChatReaderContext } from './chatReaderContext.js'
import OwnerRequestsPanel, { AnsweredBlock, AsideTrace, MessageApprovalRecord, OWNER_REQUESTS_ROW_KEY } from './OwnerRequestsPanel.jsx'
import { useOwnerRequestsHeld } from './ownerRequestsStore.js'
import { acceptedOwnerEnvelope, ownerEnvelope, retainNewerOwnerEnvelope } from '../../lib/ownerProjectionEnvelope.js'
import {
  questionTracePlaces, closedAwaitingRecord, traceRequests, withoutRecorded, isAnswerRecord, isMessageApproval, savedAnswerRecords, withSavedAnswerRecords, isOwnerPendingMessage, OWNER_PIN_RELEASED, ownerPinHolds, ownerPinReducer, ownerBlockAside, ownerBlockPlacement, ownerBlockPresentation, recordedSettlements, ownerRequestsOf, heldPresses, pressOutcomes, withPressesInRecords, recordPlaces, replyHostAt,
  restartPressOutcome, withOwnerBlock, withRecordsInPlace, answersSavedAs, noteLostAnswers,
} from './ownerRequests.js'
import {
  chatCompactingKind,
  compactionNotice,
  setChatCompacting,
  subscribeChatCompaction,
} from './chatCompactionStore.js'
import { questionAnswerPatch } from './questionSubmission.js'
import { usePeerTimeline, PeerTimelineRows } from './PeerTimeline.jsx'
import { PeerTimelineContext } from './peerTimelineContext.js'
import ChatLandingGreeting from './ChatLandingGreeting.jsx'
import { consumeChatChanges, subscribeChatChanges } from '../../lib/chatChangesNavigation.js'
import { INTERACTIVE_TARGET } from '../../lib/interactiveTarget.js'
import {
  lazy,
  startTransition,
  Suspense,
  useState,
  useRef,
  useEffect,
  useLayoutEffect,
  useCallback,
  useMemo,
  useReducer,
  useSyncExternalStore,
} from 'react'
import { flushSync } from 'react-dom'
import { useQueryClient } from '@tanstack/react-query'
import ArrowDown from 'lucide-react/dist/esm/icons/arrow-down.mjs'
import { Chat, Flag, Play } from '@openai/apps-sdk-ui/components/Icon'
import { PaneHostProvider } from '../ui/PaneHost.jsx'
import { api, apiFetch, getAuthHeaders, getAuthSessionCacheKey, getToken, isSharedBrowserAuth, jsonOrThrow, apiUrl, chatPath } from '../../api/client.js'
import { invalidateSharedRuntimeRead, sharedRuntimeRead } from './runtimeReads.js'
import {
  chatMessagesQueryKey,
  chatQueries,
  modelQueries,
  settingsQueries,
} from '../../hooks/queries.js'
import useStreamConnection from './useStreamConnection.js'
import useScrollMode from './useScrollMode.js'
import { PIN_OFFSET } from './chatContract.js'
import usePaginationLifecycle, {
  cancelOlderPageWork,
  historyFollowupDirection,
  historyPageMayStart,
  olderPageIsCurrent,
} from './usePaginationLifecycle.js'
import {
  followStickBand,
  isNearPhysicalBottom,
  newerHistoryShouldLoad,
  olderHistoryRetryDelayMs,
  olderHistoryShouldLoad,
} from './scroll/policy.js'
import {
  activationKeepsOfflineFrame,
  activationRetryDelay,
  opensOfflineLatestFrame,
  chatEntryFrame,
  liveControlsReady,
  answerBeforeActivationError,
} from './chatRuntimeState.js'
import {
  remapSavedReadingAnchor,
  retireSavedReadingPosition,
  savedReadingAnchorHasNestedPart,
  savedReadingAnchorKey,
} from './scroll/readingPositions.js'
import { savedReadingRowMounted } from './scroll/restore.js'
import useVoiceInput from './useVoiceInput.js'
import useOnlineStatus, { useDeliveryReady } from '../../hooks/useOnlineStatus.js'
import useRestartPending from '../../hooks/useRestartPending.js'
import useKeyboardBarrier from '../../hooks/useKeyboardBarrier.js'
import {
  getOnlineSnapshot,
  getDeliveryReadySnapshot,
  getRecoverySnapshot,
  requireDeliveryReady,
  subscribeRecovery,
} from '../../lib/connectivityStore.js'
import {
  inspectOutboxIntent,
  cancelLocalIntent,
  discardRejectedIntent,
  retryRejectedIntent,
  editLocalIntent,
  outboxPrincipalKey,
  retireIntent,
  subscribeOutboxSettlement,
} from './chatOutbox.js'
import useSystemEventStream from '../../hooks/useSystemEventStream.js'
import usePendingQueue from './hooks/usePendingQueue.js'
import useResume from './hooks/useResume.js'
import { previousVisibleMessage } from './recoveryCard.js'
import { sendRecoveryResume } from './helperRecovery.js'
import useBridgePartial from './hooks/useBridgePartial.js'
import useTranscriptState from './hooks/useTranscriptState.js'
import useQueuedEditFiles from './hooks/useQueuedEditFiles.js'
import { createSentAttachmentPreviews, SentAttachmentPreviews } from './sentAttachmentPreviews.js'
import { attachmentKeyName, blocksAttachmentSubmission, chatAttachmentPayload, deferredFileMetadata } from './chatAttachmentPayload.js'
import { uploadStagedFiles } from './chatOutboxTransport.js'
import { isOwnerWorkspace } from '../../lib/workspaceStorage.js'
import useComposerDraftState from './hooks/useComposerDraftState.js'
import useChatRuntimePolicy from './hooks/useChatRuntimePolicy.js'
import useOffscreenNudge, { useNudgeTargetRef } from './hooks/useOffscreenNudge.js'
import useVisibleQuestionSubmit from './hooks/useVisibleQuestionSubmit.js'
import useStillOpening from './hooks/useStillOpening.js'
import { composerAdjacentActionProps } from './composerAdjacentAction.js'
import ChatInputBar from './ChatInputBar.jsx'
import CompactionProgress from './CompactionProgress.jsx'
import useCompactCommands from './hooks/useCompactCommands.js'
import { canContinuePastResourceFloor, canStartRefusalFreshSession, refusalActionSentence } from './ErrorCard.jsx'
import { hasSendablePayload, queueAwaitsOwnerSend } from './composerSubmission.js'
import useSharedFolderUploadGate from './useSharedFolderUploadGate.js'
import useOwnerAnswerFiles from './ownerAnswerFiles.jsx'
import useChatPanels from './hooks/useChatPanels.js'
import useSideQuestion from './hooks/useSideQuestion.js'
import useChatCommands from './hooks/useChatCommands.js'
import ComposerPopover from './ComposerPopover.jsx'
import { composerItem } from '../AppExtras/ComposerExtras.jsx'
import { composerSlot, openExtra } from '../../lib/openedExtras.js'
import LazySurface from '../ErrorBoundary/LazySurface.jsx'
import ChatPanels from './ChatPanels.jsx'
import BrainUsageButton from './BrainUsageButton.jsx'
import ConnectionStatus from './ConnectionStatus.jsx'
import ProgressRail from './ProgressRail.jsx'
import useFootReveal from './hooks/useFootReveal.js'
import { attachShortChatSpring } from './shortChatSpring.js'
import GoalPlanDetails from './GoalPlanDetails.jsx'
import GoalDraftChip from './GoalDraftChip.jsx'
import WaitingChip from './WaitingChip.jsx'
import HelperPanelHost from './HelperPanelHost.jsx'
import { useChatListRowFacts } from '../../hooks/chatListQuery.js'
import { chatPeople, messageAuthorship, OWNER_VIEWER } from './chatPeople.js'
import { embeddedSystemStreamWanted, runtimeReadMergesQueue } from './embeddedSystemStream.js'
import { currentChatAnnouncement, currentProgressGoal, goalAwaitsChanges, goalContinuationHandoff } from './chatHandoffPresentation.js'
import AssistantReply, { ReplyFooter } from './AssistantReply.jsx'
import ArchivedChatNotice from './ArchivedChatNotice.jsx'
import QueuedMessages from './QueuedMessages.jsx'
import { SteerSendingNote, SteerSendingRow } from './SteerSending.jsx'
import MsgContent from './MsgContent.jsx'
import MessageMetaRow from './MessageMetaRow.jsx'
import AgentStartsHere from './AgentStartsHere.jsx'
import BranchOrigin from './BranchOrigin.jsx'
import ActivityLineHeader from './ActivityLineHeader.jsx'
import { messageCopyText } from './messageCopy.js'
import { RevealInChatContext } from './revealInChat.js'
import { formatResetTime, isProviderLimitPause, pauseTiming } from './resetTime.js'
import { isResourcePause, resourcePausePresentation } from './waitingPresentation.js'
import { limitRecoveryCredit } from './limitRecoveryCredit.js'
import {
  resetDeadlineDelay,
  resetDeadlineState,
} from './autoResumePolicy.js'
import {
  EMPTY_CHAT_RUN_SIGNAL,
  advanceChatRunSignal,
  chatRunSignalDelta,
} from '../../lib/chatRunSignal.js'
import {
  isProviderSwitchBlocking,
} from './providerSwitch.js'
import { questionKey, lastQuestionKey } from './questionKey.js'
import {
  questionAnswerHandoffReady,
  questionAnswerHandoffReducer,
} from './questionAnswerHandoff.js'
import { captureLayoutSpace, clientLengthToLayout } from '../../lib/layoutSpace.js'
import { isTouchPrimary } from '../../lib/pointerPrimary.js'
import { noteChatOpening } from '../../lib/chatOpenNotes.js'
import {
  focusComposerElement,
  placeCaretAtTextEnd,
  shouldApplyComposerFocusRequest,
} from './composerFocusPolicy.js'
import { shouldDismissComposerKeyboardOnSubmit } from './composerKeyboardPolicy.js'
import {
  classifyChatHandoff,
  normalizeBackgroundHelpers,
  updateChatRuntimeCache,
} from './chatRuntimeCache.js'
import {
  cacheEntryPhase,
  chatCacheEntryState,
  chatDetailCacheValue,
  acceptReturnToLatestDetail,
  hasUnloadedNewerMessages,
  chatSnapshotMatchesRuntime,
  shouldRefetchTranscriptForRuntime,
  mergeRecentMessagesIntoLoadedWindow,
  messageKey,
  messageMatchesKey,
  optimisticHandoffWindow,
  hasPendingQuestionMessage,
} from '../../lib/chatDetailCache.js'
import {
  chatSearchRevealFor,
  clearChatSearchReveal,
  consumeChatSearchActivation,
  reconcileChatSearchActivation,
  subscribeChatSearchReveal,
  retireMissingChatReveal,
} from '../../lib/chatSearchReveal.js'
import { useChatQuestionActivation, useChatQuestionReveal } from './hooks/useChatQuestionReveal.js'
import {
  highlightSearchTerms,
} from '../../lib/searchTermHighlight.js'
import { REVEAL_FOLDED_EVENT } from './replyFoldContext.js'
import { composerHistoryFromMessages } from './composerHistory.js'
import { createQueuedEditOrder } from './queuedEditOrder.js'
import { createFileDragHandlers } from './dragUpload.js'
import {
  isAmbiguousSendFailure,
  isHelperChatSendFailure,
  isModelSelectionRequiredFailure,
  isPendingQuestionSendFailure,
  queueSendFailureMessage,
  shouldKeepQueuedAfterSendFailure,
} from './sendFailure.js'
import { sendFailureNotice } from './HelperChatSendNotice.jsx'
import { isQuestionStateChangedError } from './sendErrors.js'
import {
  assistantStreamBelongsToActiveMessage,
  assistantStreamCoversMessage,
  chooseActiveAssistantDataKey,
  findTrailingAssistantPartialIndex,
  streamItemsHaveRenderableContent,
  streamItemsToAssistantPayload,
} from './streamPromotion.js'
import {
  commitAssistantPromotion,
  deriveActiveAssistantSelection,
} from './activeAssistantSelection.js'
import { beginFinishedReplyHandoff, reconcileFinishedReplyHandoff } from './finishedReplyHandoff.js'
import { assistantReplyGroups, runningReplyAtTail } from './assistantReplies.js'
import { stretchClipboard } from './messageCopy.js'
import { footerCopyParts, footerCopyPending, footerHasCopy, replyFooters } from './replyFooter.js'
import { useStretchPrefix } from './hooks/useStretchPrefix.js'
import { newerHistoryBatches, newerPageOutcome, olderHistoryBatches } from './olderHistoryBatches.js'
import {
  assistantReplyRoot,
  projectSettledSteerContinuations,
  projectSteerContinuationMessage,
  projectActiveSteerPrefix,
  sealedAssistantBeforeSteer,
} from './steerContinuity.js'
import {
  answerKeepsCurrentTurn,
  canFastForwardQueue,
  coldTranscriptRenderFrames,
  continuationRowsFromPromotedMessage,
  isContinuationMessage,
  isSideQuestionMessage,
  isOwnerUserMessage,
  combineOwnerMessagesForDisplay,
  ownerMessageBatch,
  jumpToLatestShown,
  RUNTIME_SAFETY_POLL_MS,
  runtimeStreamDelivering,
  runtimeSnapshot,
  runtimeSnapshotTransition,
  shouldRepairRuntimeStream,
  settledEntryPhase,
  shouldRetireRestoredQuestionSnapshot,
  shouldAttachRunningStream,
  shouldAdoptRuntimeAssistantOwner,
  shouldRetireStreamForRuntime,
  shouldRecoverSettledRuntime,
  shouldRetireSettledRunMarker,
  shouldRetryStopAfterConfirm,
  runtimeTranscriptReconcile,
  stopConfirmedIdle,
  stopRequestSucceeded,
  supersedeResumedPauseBlocks,
  serverSnapshotBehindLocal,
  shouldFreezeStreamingReturn,
  startedMessagesFromResponse,
  stripInternalUserMessageFields,
  systemEventForChat,
} from './chatRuntimeState.js'
import { cidOf } from './messageIdentity.js'
import {
  cidForSendAttempt,
  mintSendCid,
  sendDraftIdentity,
} from './sendAttemptIdentity.js'
import {
  coordinateFailedSendRecovery,
  settleFailedSendConfirmation,
} from './sendAttemptRecovery.js'
import {
  consumeComposerHandoff,
} from './composerDraft.js'
import {
  composerRoom,
  reconcileComposerTextarea,
  resetComposerTextarea,
} from './composerTextareaSizing.js'
import {
  needsModelSelection,
  newChatInfo,
  selectedChatModel,
} from './modelSelectionPolicy.js'
import { collectChatDiffs } from './chatDiffs.js'
import {
  EMPTY_BUILD_PHASE_RAIL,
  accumulateBuildPhase,
  buildPhaseRailViewModel,
  latestBuildPhaseAnnouncement,
  railAtRunStart,
} from './buildPhaseRail.js'
import {
  canResumeGoal,
  draftGoalObjective,
  goalPresentationFromRuntime,
  normalizeGoalPresentation,
  progressRailViewModel,
} from './goalProgress.js'
import { AppBlockChatContext, createAppBlockChat, useWaitingBlock } from './markdown/appBlockChat.js'
import ChatPictures from './ChatPictures.jsx'
import './ChatView.css'

// Cards above the chat box that only a `/btw` question or a large upload opens.
const SideQuestionCard = lazy(() => import('./SideQuestionCard.jsx'))
const SharedFolderUploadPrompt = lazy(() => import('./SharedFolderUploadPrompt.jsx'))
const SharedChatPeopleLine = lazy(() => import('./SharedChatPeopleLine.jsx'))


const STOP_RETRY_DELAYS_MS = [0, 250, 700, 1200]
// A Stop answers once the runner has left memory, but a runner that was
// working closes its run (and moves the block's site) in its own teardown,
// shortly after: the runtime read then says `running: false` with the run
// still `running`. Stop's confirmation reads again at these intervals until
// the run is closed, and takes the block's new site from that read. Past them
// the stop still counts as done (the server already announced the run's
// end); only the site is not taken, so the block may sit at the previous
// reply until the close reaches this view.
const STOP_CLOSE_READS_MS = [0, 150, 250, 400, 600, 800, 1000, 1500]
// A Stop request that hangs would hold the turn (and the owner's block) as
// running for as long as it hangs.
const STOP_REQUEST_TIMEOUT_MS = 10000
const CHAT_FETCH_TIMEOUT_MS = 15000

const MESSAGE_META_VISIBLE_MS = 5000
// Why a send from a window detached from the latest message did not go.
const LATEST_LOAD_FAILED_MESSAGE = 'The latest messages could not be loaded, so nothing was sent. Try again.'
const LATEST_STILL_LOADING_MESSAGE = 'The latest messages are still loading. Try again in a moment.'
// The floating jump-to-latest control is driven by follow-state plus physical
// tail distance. Reserved reply room remains part of that range, so an upward
// reader escape can reveal the control even while the latest row is visible.
// Using the same band the controller sticks within removes the old dead zone
// where a dropped follow left the reader with neither autoscroll nor a button.

function delay(ms) {
  return new Promise(resolve => setTimeout(resolve, ms))
}

function yieldToMainThread() {
  // scheduler.yield() continuations retain enough priority for React to batch
  // every prefix update into one final commit in Chromium. A fresh timer task
  // gives React a real commit/paint/input boundary without imposing a whole
  // animation-frame delay on every hidden slice.
  return new Promise(resolve => setTimeout(resolve, 0))
}

function appendMessageBatch(prev, rows) {
  const batch = Array.isArray(rows) ? rows.filter(Boolean) : []
  if (batch.length === 0) return prev
  const seenTs = new Set(prev.map(m => m?.ts).filter(v => v != null))
  const nextRows = batch.filter(m => {
    if (m.ts == null) return true
    if (seenTs.has(m.ts)) return false
    seenTs.add(m.ts)
    return true
  })
  return nextRows.length ? [...prev, ...nextRows] : prev
}

function insertMessageBatchByTs(prev, rows) {
  const batch = Array.isArray(rows) ? rows.filter(Boolean) : []
  if (batch.length === 0) return prev
  const seenTs = new Set(prev.map(m => m?.ts).filter(v => v != null))
  const next = [...prev]
  let changed = false
  for (const row of batch) {
    if (row.ts != null) {
      if (seenTs.has(row.ts)) continue
      seenTs.add(row.ts)
      const insertAt = next.findIndex(m => m?.ts != null && m.ts > row.ts)
      if (insertAt >= 0) next.splice(insertAt, 0, row)
      else next.push(row)
    } else {
      next.push(row)
    }
    changed = true
  }
  return changed ? next : prev
}

function replaceOptimisticWithBatch(prev, cid, rows) {
  const base = cid == null
    ? prev
    : prev.filter(m => !(m?.role === 'user' && cidOf(m) === cid))
  return appendMessageBatch(base, rows)
}

function findUserIndexByCid(messages, cid) {
  if (cid == null) return -1
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i]
    if (msg?.role === 'user' && cidOf(msg) === cid) return i
  }
  return -1
}

function tailResumableBlock(messages) {
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].hidden) continue
    const message = messages[i]
    if (message.role !== 'assistant' || !message.blocks?.length) return null
    const tail = message.blocks[message.blocks.length - 1]
    return tail.type === 'error' && tail.resumable ? tail : null
  }
  return null
}

// Stable empty default so callers that pass no built apps (the embedded
// composer) don't hand ChatView a fresh array each render and re-fire its
// list-keyed effects.
const NO_BUILT_APPS = []

export default function ChatView({
  chatId,
  newChatSession = null,
  onNewChatSubmit,
  onNewChatChoice,
  onNewChatRetry,
  // The project whose tab this chat is in, known before the chat exists.
  projectId = null,
  // `/new` and `/clear`: Shell starts the chat (startChatFromCommand) and
  // resolves true once it exists.
  onNewChatCommand = null,
  // A reply's Branch action: Shell opens a new chat continuing this one
  // through that reply (branchChat) and resolves true once it is open.
  onBranchChat = null,
  onStreamEnd,
  onRuntimeSettledIdle = null,
  onFirstMessage,
  onSystemEvent,
  onChatMissing,
  builtApps = NO_BUILT_APPS,
  builtAppsReady = false,
  onOpenApp,
  onInternalNav,
  onOpenProviderSettings,
  onMessageStart,
  onOwnerActivity,
  // True while this chat is filed under Archived; the notice offers Restore.
  archived = false,
  onRestoreArchived,
  showPicker = true,
  embedded = false,
  // An embedded chat whose session may not send (someone else's shared
  // project chat): no composer.
  readOnly = false,
  // An embedded chat's session operations (routes/chat_embed). Its controls
  // follow them: a project member's own chat that they pay for carries
  // `chat:lifecycle` (condense, switch provider) and `chat:usage`.
  embedOperations = null,
  // Who is looking, for a shared chat's author labels (chatPeople.js): the
  // owner here, or a guest's `{ role: 'guest', handle }` in their session.
  viewer = OWNER_VIEWER,
  // An embedded project chat greets like a new Möbius chat (ChatEmbed)
  // rather than opening on an app's bare composer.
  embedGreeting = false,
  guidance = null,
  quickActions = null,
  getContext = null,
  composerRequest = null,
  onComposerRequestHandled = null,
  externalRunSignal = EMPTY_CHAT_RUN_SIGNAL,
  onExternalRunEvent = null,
  // Multi-pane workspace (design §2): when this chat renders inside a tiled
  // pane, Shell passes the pane's projected CONTENT height (pane rect minus the
  // strip). A change means a committed geometry event (divider commit,
  // projection/mode flip, rotation, pane open/close) — forwarded as a signal to
  // the scroll controller's paneResized() below. Null for a single-pane chat (today's
  // behavior — the controller's own ResizeObserver owns resize there).
  paneContentHeight = null,
  readingHandoff = null,
  onReadingHandoffDone,
  // Shell presentation is narrower than runtime activity: overlays and modal
  // navigation can cover a mounted, active chat. App-preview observation uses
  // this explicit surface fact so covered shortcuts do not expire unseen.
  // True when this mounted chat is hidden behind the full-workspace Settings
  // overlay (design §2). Before path-unification the single ChatView UNMOUNTED on
  // Settings, which aborted the mic; now it stays mounted, so we must stop voice
  // capture explicitly or the microphone would keep listening off-screen.
  hidden = false,
  // A chat-to-chat handoff keeps the outgoing hidden runtime as the visual
  // cover until its replacement is ready. It must relinquish runtime work
  // without also blanking the already-rendered transcript.
  keepTranscriptPainted = false,
  // Shell chat-to-chat handoff: fired from a layout effect once this mounted
  // chat has a stable frame to paint. Empty/error chats are already stable;
  // transcript chats wait for useScrollMode's existing hide-then-reveal gate.
  onDisplayReady = null,
  creationApps = undefined,
  onOpenArtifact = null,
}) {
  const queryClient = useQueryClient()
  const provisionalNewChat = !!newChatSession && !newChatSession.materialized
  // A provisional New Chat has no server row until its create commits, so it
  // has no transcript or runtime to read.
  const provisionalNewChatRef = useRef(provisionalNewChat)
  provisionalNewChatRef.current = provisionalNewChat
  const hiddenRef = useRef(hidden)
  hiddenRef.current = hidden
  // A drawer search may target a ChatView that is already mounted. Subscribe
  // to its tiny transient intent store so same-chat searches do not require a
  // route/remount to run the anchor reveal.
  const [, setSearchRevealVersion] = useState(0)
  const searchActivationRef = useRef(null)
  searchActivationRef.current = reconcileChatSearchActivation(
    searchActivationRef.current,
    chatId,
    chatSearchRevealFor(chatId),
  )
  useEffect(() => subscribeChatSearchReveal(chatId, () => {
    const next = reconcileChatSearchActivation(
      searchActivationRef.current,
      chatId,
      chatSearchRevealFor(chatId),
    )
    if (next === searchActivationRef.current) return
    searchActivationRef.current = next
    setSearchRevealVersion(version => version + 1)
  }), [chatId])
  const searchReveal = searchActivationRef.current.reveal
  const searchRevealConsumed = searchActivationRef.current.consumedId === searchReveal?.id
  const searchRevealCleanupRef = useRef(() => {})
  // A reveal that first opened a reply's folded line (see the reveal effect).
  const [foldRevealed, setFoldRevealed] = useState(0)
  const foldRevealedRef = useRef(null)
  useEffect(() => () => searchRevealCleanupRef.current(), [])
  const questionActivation = useChatQuestionActivation({
    chatId, hidden, searchRevealId: searchReveal?.id,
  })
  const decisionQuestionId = questionActivation.reveal?.questionId
  const decisionRevealId = questionActivation.reveal?.id
  const decisionAnchorKey = decisionQuestionId ? `question:${decisionQuestionId}` : null
  const inputRef = useRef(null)
  const handleInternalNav = useCallback((url, composer) => {
    onInternalNav?.(url, composer)
  }, [onInternalNav])
  const internalNav = onInternalNav ? handleInternalNav : undefined
  // A turn can only RUN while online (it spawns a server-side agent), but a
  // send composed offline is still accepted: it is recorded in the durable
  // outbox (chatOutbox) and auto-replays on reconnect. So the composer no
  // longer disables send offline — it notes the message is queued and lets the
  // outbox flush it, rather than dropping the tap into a dead stream.
  const online = useOnlineStatus()
  const deliveryReady = useDeliveryReady()
  const restartPending = useRestartPending()
  // Read the query cache synchronously on mount. If we've viewed this chat
  // before, its complete transcript window builds the hidden restoration DOM
  // immediately. A complete cache that covers the saved reading coordinate may
  // paint while the version handshake runs; every other cache supplies hidden
  // restoration geometry without becoming freshness authority.
  // If the persister hydrated, useState starts populated; if it races with a
  // cold mount, the authoritative activation read self-heals the miss.
  // The persister itself races with mount on cold load; PersistQuery-
  // ClientProvider's `onSuccess` flushes mid-flight render trees, so
  // for already-warm in-memory caches (same session) this is exact;
  // for IndexedDB-restored caches it's best-effort. The initial fetch
  // useEffect below always fires regardless and writes the fresh data
  // back through the versioned activation handoff, so any miss self-heals on
  // the first authoritative detail read.
  const cached = queryClient.getQueryData(chatMessagesQueryKey(chatId))
  const [recoveryRunId, setRecoveryRunId] = useState(cached?.recoveryRunId || null)
  const transcriptCacheKey = useMemo(() => chatMessagesQueryKey(chatId), [chatId])
  const {
    messages,
    messagesRef,
    offset,
    offsetRef,
    hasUnloadedNewer,
    hasUnloadedNewerRef,
    setHasUnloadedNewer,
    applyMessagesToView,
    commitMessages,
  } = useTranscriptState({ cacheKey: transcriptCacheKey, cached, queryClient })
  const finishedReplyHandoffRef = useRef(null)
  const loadingLatestRef = useRef(false)
  // While the window is detached from the latest message (hasUnloadedNewer),
  // tail refreshes and the live stream would splice the newest rows below an
  // older page and move the reader. They are deferred instead, and this marks
  // that the window must reconcile once it reaches the latest message
  // (resumeLatestAfterAttach).
  const latestDeferredRef = useRef(false)
  const messageHistory = useMemo(
    () => composerHistoryFromMessages(messages),
    [messages],
  )
  // A canonical cache is useful restoration geometry, not freshness authority.
  // It may prepare beneath the outgoing cover only when it contains the reader's
  // saved coordinate; an incomplete restoration window stays hidden until the
  // anchor-addressed read repairs or retires that coordinate.
  // Shell owns a mode-flip handoff until this view reports it done: applied,
  // unavailable, or this visit ended first.
  const incomingHandoff = readingHandoff
  const handoffMode = incomingHandoff?.mode
  const handoffAnchorKey = handoffMode?.kind === 'ANCHOR_AT' ? handoffMode.key : null
  const savedCoordinateHasNestedPart = handoffMode
    ? !!handoffMode.part?.length
    : savedReadingAnchorHasNestedPart(chatId)
  const initialSavedAnchorKey = handoffMode ? handoffAnchorKey : savedReadingAnchorKey(chatId)
  const initialActivationAnchorKey = decisionAnchorKey || searchReveal?.anchorKey || initialSavedAnchorKey
  const initialCacheEntryState = chatCacheEntryState(
    cached,
    initialActivationAnchorKey,
    !decisionAnchorKey && !searchReveal && savedCoordinateHasNestedPart,
  )
  const [loading, setLoading] = useState(
    provisionalNewChat ? false : initialCacheEntryState === 'missing',
  )
  const [initialEntryPhase, setInitialEntryPhase] = useState(
    provisionalNewChat
      ? 'ready'
      : cacheEntryPhase(initialCacheEntryState),
  )
  // Cached rows are safe restoration geometry, but their persisted liveness can
  // be stale. A coordinate-validated saved frame still presents at once (see
  // chatEntryFrame); this activation's runtime/detail verdict reconciles
  // beneath it. The accepted trade-off: a chat saved idle may flip to running
  // as that verdict lands, and a chat deleted elsewhere shows briefly before
  // its 404 redirects. Nothing acts on the saved liveness: Send, a reply's
  // Try again, Stop, question answers and Restart
  // offers, and transcript and Goal Resume all wait for the verdict (see
  // liveControlsReady). Stop also stays available on a failed activation.
  // One identity-bound phase owns activation. A retained ChatView can receive
  // another chat before its previous effect runs, so the phase is never read
  // across identities. Provisional chats are locally authoritative from birth;
  // persisted chats move from pending to cold (detail is known, transcript may
  // still be preparing) and finally ready (runtime is known). Error remains a
  // visible, non-sendable state rather than pretending that a cache fallback
  // proved the current runtime.
  const activationIdentity = String(chatId)
  const [activationState, setActivationState] = useState(() => ({
    chatId: activationIdentity,
    phase: provisionalNewChat ? 'ready' : 'pending',
  }))
  const activationPhase = activationState.chatId === activationIdentity
    ? activationState.phase
    : 'pending'
  const activationSettled = provisionalNewChat || activationPhase === 'ready'
  const activationSettledRef = useRef(activationSettled)
  activationSettledRef.current = activationSettled
  const activationPhaseRef = useRef(activationPhase)
  activationPhaseRef.current = activationPhase
  const setActivationPhase = useCallback((phase) => {
    setActivationState({ chatId: activationIdentity, phase })
  }, [activationIdentity])
  // A cold activation has authoritative chat detail but is still preparing its
  // transcript. Expose the one real composer now, quietly, with Send disabled;
  // transcript visibility and row-backed controls remain gated by their
  // existing readiness contracts.
  // A failed activation keeps Send usable as its in-place recovery: the tap
  // retries activation and the draft stays. Nothing sends before it settles.
  const activationFailed = activationPhase === 'error'
  const liveControls = liveControlsReady(activationPhase, activationSettled)
  // The chat this copy caught up on as it returned from hidden (see
  // adoptSavedRuntime). Its turn controls keep their place while the check
  // runs, disabled, instead of turning into the microphone and back.
  const [caughtUpChatId, setCaughtUpChatId] = useState(null)
  const showTurnControls = liveControls.stop
    || (activationPhase === 'pending' && caughtUpChatId === activationIdentity)
  const acceptCachedReadingCoordinate = useCallback(() => {
    // The scroll owner has proved the exact nested part against committed DOM.
    setInitialEntryPhase(current => (
      current === 'cache-validating' ? 'cached' : current
    ))
    setLoading(false)
  }, [])
  const acceptInitialStreamCatchUp = useCallback(() => {
    setInitialEntryPhase(current => (
      current === 'stream-catchup' ? 'ready' : current
    ))
  }, [])
  // On a failed initial /chats/{id} fetch, loadError flips in the catch so
  // the UI can render a retry message. Setting loading false alone would
  // render the empty-state UI ("What's on your mind?") as if the chat had no
  // history, hiding the real problem.
  const [loadError, setLoadError] = useState(false)
  // A chat with nothing to show whose load failed transiently keeps loading
  // while quiet retries run, but it still paints a stable frame saying so:
  // Shell holds the launch cover or the previous chat until this chat is
  // display-ready.
  const [activationRetrying, setActivationRetrying] = useState(false)
  // Bumped by a manual empty-load retry or quiet cached recovery to re-run the load effect in
  // place, instead of a hard window.location.reload (which would nuke the
  // Query cache, scroll positions, drafts, the app-iframe LRU, and the
  // back-stack — and contradicts the project's no-hard-reload principle).
  const [loadNonce, setLoadNonce] = useState(0)
  const activationRecoveryRef = useRef({ chatId: null, attempts: 0, timer: null })
  // The chat whose failed activation opened its cached latest messages in
  // place of a saved reading position the server could not be asked for.
  const offlineLatestFallbackRef = useRef(null)
  // The chat that came back from hidden still showing the reader's row, where
  // its cache cannot: a reply being written has no saved row yet, or another
  // mounted copy reread only the latest page. Its own rows stay until the
  // server's anchored read replaces them.
  const returnedFrameRef = useRef(null)
  const retryActivation = useCallback(() => {
    // Retry at the activation owner: preserve the complete cached transcript,
    // draft/files, scroll/cache, and the same ChatView while re-running only
    // this chat's authoritative activation effect. Retrying now replaces a
    // scheduled quiet retry.
    clearTimeout(activationRecoveryRef.current.timer)
    activationRecoveryRef.current.timer = null
    setActivationPhase('pending')
    setLoadError(false)
    setLoading(true)
    setLoadNonce(nonce => nonce + 1)
  }, [setActivationPhase])
  const [sending, setSending] = useState(() => !!cached?.running)
  // Authoritative transcript reads can replace a locally promoted live answer
  // with its compact settled projection without changing the row count. Bump
  // this alongside that commit so the scroll owner can re-apply the semantic
  // reading mode against the new geometry before paint.
  const [transcriptReconcileSeq, setTranscriptReconcileSeq] = useState(0)
  // Terminal live-to-settled commits bump this sequence. The corresponding
  // layout effect settles an armed prompt pin against the committed DOM.
  const [pinnedSettleSeq, setPinnedSettleSeq] = useState(0)
  // A touch fast-forward dismisses the software keyboard only after the
  // authoritative steer cut has rendered its user row. Closing it at request
  // time resized the chat while that row did not exist yet, so the old tail
  // re-anchored once and the steered row pinned in a second visible movement.
  const steerKeyboardDismissRequestRef = useRef(null)
  const [committedSteerKeyboardDismiss, setCommittedSteerKeyboardDismiss] =
    useState(null)
  // Server-hydrated running marker. `sending` is the local UI flag and
  // `isStreaming` belongs to the SSE hook; both can briefly be false across
  // app/chat remounts or reconnect windows even though the backend still has
  // an active run. Keep the durable server verdict separate so the composer
  // does not fall back to Mic while a turn is still running with queued work.
  const [serverRunning, setServerRunning] = useState(() => !!cached?.running)
  const serverRunningRef = useRef(!!cached?.running)
  // HTTP runtime reads share the database lifecycle stream's monotonic cursor.
  // Keep one accepted snapshot, rather than a second observed-running latch,
  // so a slow older response can never erase a newer run transition.
  const runtimeSnapshotRef = useRef(runtimeSnapshot(cached))
  const inspectRuntimeSnapshot = useCallback((value) => (
    runtimeSnapshotTransition(runtimeSnapshotRef.current, value)
  ), [])
  const commitRuntimeSnapshot = useCallback((transition) => {
    runtimeSnapshotRef.current = transition.next
  }, [])
  useEffect(() => {
    runtimeSnapshotRef.current = runtimeSnapshot(
      queryClient.getQueryData(chatMessagesQueryKey(chatId)),
    )
  }, [chatId, queryClient])
  const setServerRunningLocalState = useCallback((v) => {
    const running = !!v
    serverRunningRef.current = running
    setServerRunning(running)
  }, [])
  const setServerRunningState = useCallback((v) => {
    const running = !!v
    setServerRunningLocalState(running)
    updateChatRuntimeCache(
      queryClient,
      chatMessagesQueryKey(chatId),
      { running },
    )
  }, [chatId, queryClient, setServerRunningLocalState])
  // The server names the only assistant row allowed to own regenerable live
  // stream state. Keep a synchronous ref for terminal/promotion callbacks;
  // React state drives source selection for ordinary renders.
  const [activeAssistantMessageId, setActiveAssistantMessageIdState] = useState(
    () => cached?.activeAssistantMessageId ?? null,
  )
  const activeAssistantMessageIdRef = useRef(
    cached?.activeAssistantMessageId ?? null,
  )
  const setActiveAssistantMessageId = useCallback((value) => {
    const next = typeof value === 'string' && value ? value : null
    activeAssistantMessageIdRef.current = next
    setActiveAssistantMessageIdState(next)
  }, [])
  // Dictation starts below; the draft tells it about every text the box gets.
  const dictationRef = useRef(null)
  const {
    input,
    inputValueRef,
    setComposerInput,
    sendFailure,
    setSendFailure,
    pendingComposerSubmit,
    setPendingComposerSubmit,
    submittedComposerRequestTokenRef,
    failedSendAttemptRef,
    clearFailedAttempt,
    rememberFailedAttempt,
    reconcileFailedAttempt: reconcileFailedSendAttempt,
    pendingFiles,
    clearFiles,
    restoreFiles,
    releaseFiles,
    forgetFiles,
    handleComposerInputChange,
    handleComposerAddFiles,
    handleComposerRemoveFile,
    restoreComposerText,
    restoreDurableDraft,
    setDraftAside,
    takeDraftBack,
  } = useComposerDraftState({ chatId, hidden, inputRef, dictationRef })
  const appendToComposer = useCallback((text) => {
    const current = inputValueRef.current || ''
    handleComposerInputChange(current.trim() ? `${current.trimEnd()}\n${text}` : text)
  }, [handleComposerInputChange, inputValueRef])
  const [queuedInComposer, setQueuedInComposer] = useState(null)
  const composerDraftAside = useMemo(
    () => ({ set: setDraftAside, take: takeDraftBack }),
    [setDraftAside, takeDraftBack],
  )

  const [embeddedRunSignal, setEmbeddedRunSignal] = useState(
    EMPTY_CHAT_RUN_SIGNAL,
  )
  const [fileDropActive, setFileDropActive] = useState(false)
  const fileDragDepthRef = useRef(0)
  // The server's view of the same window, shared by every pane and device.
  const serverCompactingKind = useSyncExternalStore(
    subscribeChatCompaction,
    () => chatCompactingKind(chatId),
  )
  const [embeddedRunActive, setEmbeddedRunActive] = useState(false)
  // A counter is only a render wake-up; deadline elapsed is derived directly
  // from the current card's reset timestamp below, so a newly loaded card can
  // never render using the previous card's boolean state.
  const [, setLimitResetClockTick] = useState(0)
  const armedEmbeddedResetRef = useRef(null)
  // The question_id of the AskUserQuestion the runner is currently parked
  // on. The live SSE event supplies it immediately; the durable runtime marker
  // restores it on reload and names the exact unanswered card that owns the
  // composer barrier.
  const [liveQuestionId, setLiveQuestionId] = useState(() => cached?.pending_question_id ?? null)
  // The chat's open owner requests (`owner_requests`), drawn as one block in
  // the conversation (see ownerBlockPlacement). Detail, runtime, cache and the
  // stream event all replace it whole; unlike pending_question_id it never
  // bars the composer.
  const [ownerRequests, setOwnerRequests] = useState(() => ownerRequestsOf(cached))
  // A shared chat's guest (chatPeople.js `viewer`): they answer the agent's
  // questions, but approvals, secrets, restarts, the Goal and helpers'
  // conversations stay the owner's, so none of their controls are offered.
  const guestViewer = viewer?.role === 'guest'
  // Whether other people write in this chat (the viewer is a guest, or the
  // owner shares it): their waiting messages reach this view only through
  // runtime reads (refreshRuntimeState). Set below once the list is known.
  const sharedQueueRef = useRef(guestViewer)
  const shownOwnerRequests = useMemo(
    () => guestViewer ? ownerRequests.filter(request => request?.kind === 'question') : ownerRequests,
    [guestViewer, ownerRequests],
  )
  // The block's site, served with the requests: the latest reply that no
  // longer runs (finished or parked).
  const [ownerBlockRunId, setOwnerBlockRunId] = useState(() => ownerEnvelope(cached)?.block_run_id ?? null)
  const [ownerClosedSerial, setOwnerClosedSerial] = useState(0)
  // Whether a server projection was applied since this view mounted: only
  // then may drafts restored for requests no longer listed be rescued.
  const [ownerProjectionFresh, setOwnerProjectionFresh] = useState(false)
  // A copy off screen goes stale: once it is hidden, only a projection applied
  // while it is on screen counts. One applied while hidden (an answer's
  // response landing there) still updates its list, but returning to view
  // re-runs the load, whose projection is the one that counts.
  useLayoutEffect(() => { if (hidden) setOwnerProjectionFresh(false) }, [hidden])
  const ownerProjectionRef = useRef(ownerEnvelope(cached))
  // Shown requests an applied projection closed, kept as trace sources until
  // the record the same commit wrote arrives (closedAwaitingRecord): a
  // runtime read or the stream's event can close one before any read brings
  // its record, and its trace must not blink out meanwhile.
  const [ownerClosedAwaitingRecord, setOwnerClosedAwaitingRecord] = useState(() => new Map())
  // Submitted answers the server has saved, drawn where they were given until
  // the transcript has them: one waiting behind a running turn is only in the
  // chat's queue (savedAnswerRecords).
  const [ownerSavedAnswers, setOwnerSavedAnswers] = useState(() => savedAnswerRecords(new Map(), cached))
  // Every server path (detail, runtime, the stream event, the answer, mute
  // and Restart now responses) serves the one versioned envelope, so a
  // request missing from an accepted one is closed: an older or a
  // disagreeing equal version is refused (false). Data with no envelope
  // carries no owner projection.
  // A guest is offered Stop only for a turn guests alone started; every
  // detail and runtime read says so (`guest_may_stop`).
  const [guestMayStop, setGuestMayStop] = useState(() => !!cached?.guest_may_stop)
  const applyOwnerProjection = useCallback(data => {
    if (data && typeof data.guest_may_stop === 'boolean') setGuestMayStop(data.guest_may_stop)
    const envelope = ownerEnvelope(data)
    if (!envelope) return true
    const previous = ownerProjectionRef.current
    const incoming = acceptedOwnerEnvelope(previous, envelope)
    if (!incoming) return false
    ownerProjectionRef.current = incoming
    if (!hiddenRef.current) setOwnerProjectionFresh(true)
    setOwnerClosedAwaitingRecord(kept => closedAwaitingRecord(kept, previous, incoming))
    setOwnerSavedAnswers(kept => savedAnswerRecords(kept, data))
    if (!incoming.hidden && (previous?.requests || []).some(old => !incoming.requests.some(now => now.id === old.id))) {
      setOwnerClosedSerial(value => value + 1)
    }
    setOwnerRequests(incoming.requests)
    setOwnerRequestsHidden(incoming.hidden)
    setOwnerBlockRunId(incoming.block_run_id ?? null)
    return true
  }, [])
  // Whether the owner is in the block (focus, a press or its file chooser),
  // so it is not moved under them: the only tab-local placement state, one
  // machine (ownerPinReducer: released, pinned, grace). Reload releases it;
  // the server's site owns the at-rest place.
  const [ownerPin, dispatchOwnerPin] = useReducer(ownerPinReducer, OWNER_PIN_RELEASED)
  // Grace's one timer, owned by the state that needs it, set for its
  // wall-clock deadline. A hidden page may pause timers (a phone or tablet
  // asleep), so a page shown again checks the deadline itself.
  useEffect(() => {
    if (ownerPin.phase !== 'grace') return undefined
    const timer = setTimeout(() => dispatchOwnerPin({ type: 'expire' }), Math.max(0, ownerPin.until - Date.now()))
    const shown = () => dispatchOwnerPin({ type: 'expire', now: Date.now() })
    document.addEventListener('visibilitychange', shown)
    window.addEventListener('pageshow', shown)
    return () => {
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', shown)
      window.removeEventListener('pageshow', shown)
    }
  }, [ownerPin.phase, ownerPin.until])
  // The committed placement's answer site, which Submit claims while
  // pinned (ownerBlockPlacement). Written after each commit.
  const ownerBlockClaimRef = useRef(null)
  // A source engaging pins the block where it sits unpinned (`at`, the
  // site placement's identity; where it is drawn, unless a pin that no
  // longer counts held it elsewhere), holding the live requests it draws
  // (`ids`); letting go starts the grace, and a withdrawn press releases.
  const handleOwnerBlockEngaged = useCallback((source, active, at, ids, { withdraw = false, quiet = false } = {}) => {
    dispatchOwnerPin(active ? { type: 'engage', source, at, ids, now: Date.now(), quiet }
      : { type: 'disengage', source, now: Date.now(), withdraw })
  }, [])
  const handleOwnerBlockSubmitted = useCallback((focusedUnanswered) => {
    if (!focusedUnanswered) dispatchOwnerPin({ type: 'submitted' })
  }, [])
  const [ownerBlockDraws, setOwnerBlockDraws] = useState(false)
  // True while the list is empty only because a barring card hides it.
  const [ownerRequestsHidden, setOwnerRequestsHidden] = useState(() => Boolean(
    cached?.owner_requests_hidden ?? cached?.pending_question_id))
  // Acceptance and response activity may commit in either order. One explicit
  // reducer owns that handshake so neither boundary can move the card alone.
  const [questionFollowHandoff, dispatchQuestionFollowHandoff] = useReducer(
    questionAnswerHandoffReducer,
    null,
  )
  // The same handshake for an owner-requests answer whose Submit kept a held
  // tail (endEntryHoldForSubmit): that tail follows the reply the answer
  // started once its first content renders, never at the press or acceptance.
  const [ownerAnswerFollowHandoff, dispatchOwnerAnswerFollowHandoff] = useReducer(
    questionAnswerHandoffReducer,
    null,
  )
  // Each handoff keeps only its own answer's key.
  const handleQuestionResponseStart = useCallback((responseQuestionKey) => {
    const event = { type: 'response_activity', questionKey: responseQuestionKey }
    dispatchQuestionFollowHandoff(event)
    dispatchOwnerAnswerFollowHandoff(event)
  }, [])
  // Runtime polling stays small, but a parked question is a transcript-owned
  // control. Keep its necessary detail refresh single-flight per exact owner;
  // the invariant below retries naturally after an honest fetch failure.
  const parkedQuestionHydrationRef = useRef(null)
  const retireSettledStreamRef = useRef(null)
  // The pending-question and resume "tap to jump to it" nudges each track
  // whether their card is scrolled out of the viewport. Both use one shared
  // observer hook (useOffscreenNudge, below); their booleans are computed near
  // hasPendingQuestion / hasPendingResume, alongside the callback refs the
  // cards themselves use to publish the node being observed.
  const panels = useChatPanels(hidden)
  const { show: showPanel } = panels
  // What this chat may do here. Outside an embed: everything its owner may.
  // An embedded session reads its own usage only with `chat:usage`, and
  // condenses (or changes provider) only with `chat:lifecycle`. Its summary,
  // the agent's context, changes and network stay the owner's: they read her
  // system prompt, her other chats and her agents.
  const canReadUsage = !embedded || Boolean(embedOperations?.includes('chat:usage'))
  const canCondense = !embedded || Boolean(embedOperations?.includes('chat:lifecycle'))
  const changesReturnFocusRef = useRef(null)
  // The steered message that last left the queue tray.
  const [traySteerCid, setTraySteerCid] = useState(null)
  const [visibleMessageMetaKey, setVisibleMessageMetaKey] = useState(null)
  const messageMetaTimerRef = useRef(null)
  // Build-milestone rail: phases accumulated from chat-scoped `build_phase`
  // stream events (deduped by ts so catch-up replay rebuilds it), reset ONLY
  // when a new run starts for this chat (see buildPhaseRail.js for why a
  // mid-run reset is replay-incoherent). Rendered as a slim rail in the foot.
  const [buildPhases, setBuildPhases] = useState(EMPTY_BUILD_PHASE_RAIL)
  const [buildPhaseStatus, setBuildPhaseStatus] = useState('')
  const lastAnnouncedPhaseRef = useRef(null)
  // One server-owned Goal snapshot includes its plan and survives reattachment.
  const [goalPresentation, setGoalPresentation] = useState(() => (
    normalizeGoalPresentation(cached?.goal)
  ))
  const goalPresentationRef = useRef(goalPresentation)
  goalPresentationRef.current = goalPresentation
  const goalClearInFlightRef = useRef(false)
  const [goalClearError, setGoalClearError] = useState('')
  const activeGoalObjective = goalPresentation?.objective || ''
  // Armed durable waits — the visible "agent is waiting for X" state. Server
  // truth arrives with every chat detail/runtime read; wait-change events and
  // run lifecycle reconciliation keep an already-mounted view current.
  const [armedWaits, setArmedWaits] = useState(() => cached?.waits || [])
  const [serverHandoff, setServerHandoff] = useState(() => cached?.handoff || null)
  const [backgroundHelpers, setBackgroundHelpers] = useState(() => (
    normalizeBackgroundHelpers(cached?.background_helpers)
  ))
  const handleCancelWait = useCallback(async (waitId) => {
    const result = await apiFetch(`/chat-waits/${waitId}/cancel`, { method: 'POST' })
    // HTTP success may refuse withdrawal while an admitting turn is unresolved.
    // Do not hide an owed follow-up until the durable disposition confirms it.
    setArmedWaits(prev => {
      const next = result.status === 'armed' || result.delivery_pending
        ? prev.map(wait => wait.id === waitId ? result : wait)
        : prev.filter(wait => wait.id !== waitId)
      updateChatRuntimeCache(queryClient, chatMessagesQueryKey(chatId), { waits: next })
      return next
    })
    return result
  }, [chatId, queryClient])
  const setGoalPresentationLocalState = useCallback((goal) => {
    const normalized = normalizeGoalPresentation(goal)
    goalPresentationRef.current = normalized
    setGoalPresentation(normalized)
    return normalized
  }, [])
  const setGoalState = useCallback((goal) => {
    const normalized = setGoalPresentationLocalState(goal)
    updateChatRuntimeCache(
      queryClient,
      chatMessagesQueryKey(chatId),
      {
        goal: normalized,
      },
    )
  }, [chatId, queryClient, setGoalPresentationLocalState])
  useEffect(() => setGoalClearError(''), [goalPresentation?.id])

  useEffect(() => () => {
    if (messageMetaTimerRef.current) clearTimeout(messageMetaTimerRef.current)
  }, [])

  const showMessageMeta = useCallback((event, key) => {
    if (event.defaultPrevented) return
    if (event.target.closest?.(INTERACTIVE_TARGET)) return
    if (window.getSelection?.()?.toString()) return
    if (messageMetaTimerRef.current) clearTimeout(messageMetaTimerRef.current)
    setVisibleMessageMetaKey(key)
    messageMetaTimerRef.current = setTimeout(() => {
      messageMetaTimerRef.current = null
      setVisibleMessageMetaKey(current => current === key ? null : current)
    }, MESSAGE_META_VISIBLE_MS)
  }, [])
  useEffect(() => {
    const runtime = queryClient.getQueryData(chatMessagesQueryKey(chatId))
    setGoalPresentationLocalState(runtime?.goal)
    // A pane can reuse ChatView for a different chat. Reset immediately to the
    // destination cache so the prior chat's wait never flashes during fetch.
    setArmedWaits(Array.isArray(runtime?.waits) ? runtime.waits : [])
    setServerHandoff(runtime?.handoff || null)
    setBackgroundHelpers(normalizeBackgroundHelpers(runtime?.background_helpers))
  }, [chatId, queryClient, setGoalPresentationLocalState])

  // Pending queue (the items shown in the queued-tray above the
  // composer) lives entirely inside usePendingQueue. Every mutation
  // goes through the hook's named ops; reads use pendingQueue.pendingMessages
  // for render and pendingQueue.pendingMessagesRef for closure-safe
  // synchronous access (doSend's queue decision, fetchMessages'
  // cid preservation).
  const pendingQueue = usePendingQueue(cached?.pending_messages || [], {
    chatId, principalKey: outboxPrincipalKey(getToken()),
    initialRevision: cached?.pending_revision,
  })
  const { acknowledgeLocalAnswers, localAnswerIntents } = pendingQueue
  const {
    files: queuedEditFiles, addFiles: addQueuedEditFiles, removeFile: removeQueuedEditFile,
    removedKeysFor: removedQueuedFileKeys, discardEdit: discardQueuedEditFiles,
    settleEdit: settleQueuedEditFiles, markUploaded: markQueuedEditFilesUploaded,
  } = useQueuedEditFiles({
    chatId, queuedMessages: pendingQueue.pendingMessages, deferUnavailable: isOwnerWorkspace(),
  })
  const addChatFiles = useCallback((files) => (
    queuedInComposer?.cid
      ? addQueuedEditFiles(files, queuedInComposer.cid)
      : handleComposerAddFiles(files)
  ), [queuedInComposer, addQueuedEditFiles, handleComposerAddFiles])
  // Big uploads wait here until the owner chooses to share the folder instead.
  const uploadGate = useSharedFolderUploadGate({
    chatId, addFiles: addChatFiles, appendToComposer,
  })
  // The question block's file chooser lives with the chat, not the block: a
  // file chosen while the block moved or was drawn again still lands, on its
  // entry or, when that entry can no longer take it, in the message box.
  const ownerAnswerFiles = useOwnerAnswerFiles({ onUnplaced: files => { void uploadGate.addFiles(files) } })
  useEffect(() => {
    // The POST error and the server's durable transcript can settle in either
    // order. If a later SSE/reconcile render proves this exact cid is already
    // visible, retire the restored draft immediately instead of waiting for a
    // remount or another network read.
    reconcileFailedSendAttempt(messages, pendingQueue.pendingMessages)
  }, [messages, pendingQueue.pendingMessages, reconcileFailedSendAttempt])
  // Every delayed visible user row carries one opaque scroll intent under the
  // same stable cid that owns its queue/transcript identity. A queued
  // continuation temporarily moves its rows + intent into one envelope while
  // the previous assistant turn finishes.
  const queuedContinuationRef = useRef(null)
  const sendIntentByCidRef = useRef(new Map())
  const runtimeReconcileRef = useRef(null)

  // DOM refs
  const scrollRef = useRef(null)
  const spacerRef = useRef(null)
  const lastUserMsgRef = useRef(null)
  // Stable callback ref attached to the last user message <div>. An
  // inline callback (or even an inline ternary returning `lastUserMsgRef`
  // vs `undefined`) creates fresh ref identities every render, which
  // React 19 treats as detach + reattach. During the detach window
  // `lastUserMsgRef.current = null` and any concurrent ResizeObserver
  // tick in useScrollMode (streaming tokens fire a lot of these) computes
  // pinTarget = 0, collapses the spacer, and the browser clamps scrollTop
  // — the chat visibly jumps. Capturing the callback once keeps the
  // attachment stable across re-renders.
  const setLastUserMsgRef = useCallback((node) => {
    lastUserMsgRef.current = node
  }, [])
  // ChatInputBar owns the hidden <input type="file"> but no longer
  // ships a paperclip button. ComposerPopover renders the "+" trigger
  // that opens the Attach-files row; on click it calls this ref's
  // current() to fire the bar's hidden picker. ChatInputBar's layout
  // effect installs the function.
  const attachTriggerRef = useRef(null)
  const slashTriggerRef = useRef(null)
  // ChatInputBar installs `{ open(cid), setAside(cid), back(fromKeyboard) }`
  // here so the queue tray's pencil, × and Stop editing reach the chat box; it
  // reports which queued message the box is editing and whether it is saving,
  // for the row that offers Stop editing.
  const queuedComposerRef = useRef(null)
  // The model/effort picker can accept another choice before the prior save
  // settles. Keep its serialized write tail at ChatView scope so both a closed
  // + popover and an immediate Send still observe the same ordering boundary.
  const settingsSaveTailRef = useRef(Promise.resolve())
  // A send with no explicit model turns into an open-picker request rather
  // than falling through to the provider SDK's invisible default. A monotonic
  // request keeps the popover's open state local while making repeated submit
  // attempts observable even when it was dismissed between them.
  const [modelSelectionRequest, setModelSelectionRequest] = useState(0)
  // Refs for the absolutely-positioned foot. Its ResizeObserver notifies the
  // scroll controller, which owns publishing composer clearance together with
  // every other indirect scroll-geometry write.
  const chatRef = useRef(null)
  const footRef = useRef(null)
  const footHandoffsRef = useRef(null)
  // `--composer-room` — how much of this chat the reader can actually SEE,
  // read by the composer's growth cap (`.chat__input` max-height).
  //
  // This is deliberately NOT part of the pass above. `--composer-h` is scroll
  // geometry: it feeds the list's bottom padding and has to be sequenced with
  // spacer math, so the scroll controller owns when it runs. The room owns
  // nothing of the sort — it describes the pane and the visible viewport, and
  // an empty chat has both. Publishing it from the scroll controller's pass
  // made it inherit that pass's early return for chats that render no scroll
  // node, so on a NEW chat the var was never set at all, the cap fell back to
  // its `100dvh` default, and — because iOS does not shrink `dvh` for the soft
  // keyboard — the composer could still cover the conversation in the exact
  // flow most likely to hit it. It publishes on its own terms now.
  const composerRoomRef = useRef(0)
  const publishComposerRoom = useCallback(() => {
    const chatEl = chatRef.current
    if (!chatEl) return
    const viewportHeight = clientLengthToLayout(
      window.visualViewport?.height || window.innerHeight,
      captureLayoutSpace(chatEl),
    )
    const room = composerRoom({
      paneHeight: chatEl.clientHeight,
      viewportHeight,
    })
    // Write only on a real change: this also runs from a ResizeObserver on
    // `.chat`, and an unconditional style write there is an easy feedback loop.
    if (room <= 0 || room === composerRoomRef.current) return
    composerRoomRef.current = room
    chatEl.style.setProperty('--composer-room', `${room}px`)
  }, [])
  // One explicit Shell-to-composer handoff owns both New-chat focus and drafts
  // supplied by app navigation. Storage restores unmounted chats; applying the
  // same request here is what updates a retained ChatView without sacrificing
  // its transcript, scroll, or stream identity through a forced remount.
  useEffect(() => {
    const token = composerRequest?.token
    if (token == null) return
    const requestChatId = composerRequest?.chatId
    if (requestChatId == null || String(requestChatId) !== String(chatId)) return

    // The saved draft changed outside this composer (an app's answer sheet
    // added text and files): take it whole, as on being shown again, so the
    // files come too and a draft set aside for history stays the draft.
    if (composerRequest.adoptSavedDraft) {
      restoreDurableDraft()
      onComposerRequestHandled?.(token)
      return
    }

    if (typeof composerRequest.draft === 'string'
        && inputValueRef.current !== composerRequest.draft) {
      handleComposerInputChange(composerRequest.draft)
    }

    if (composerRequest.submit === true && typeof composerRequest.draft === 'string') {
      setPendingComposerSubmit({
        token,
        text: composerRequest.draft,
        storedHandoff: true,
      })
      return
    }

    if (!shouldApplyComposerFocusRequest({
      focusRequest: composerRequest,
      chatId,
      // An app's chat never takes focus; a project's is the project's own tab.
      embedded: embedded && !embedGreeting,
    })) {
      onComposerRequestHandled?.(token)
      return
    }

    let cancelled = false
    let raf = 0
    const transfer = (attempt = 0) => {
      if (cancelled) return
      focusComposerElement(inputRef.current)
      if (composerRequest.restoreExistingDraft) {
        const focused = typeof document === 'undefined'
          || document.activeElement === inputRef.current
        // The live landing remains the owner until the destination really has
        // focus. One extra painted-frame attempt covers a just-committed pane
        // becoming interactive without ever clearing or migrating its draft.
        if (!focused && attempt < 1) {
          raf = requestAnimationFrame(() => transfer(attempt + 1))
          return
        }
        if (!focused) return
        // Focus first, then re-read. A key dispatched to the landing in the
        // preceding frame is already in draft:<id> and joins this commit.
        flushSync(() => restoreDurableDraft())
        placeCaretAtTextEnd(inputRef.current)
      }
      onComposerRequestHandled?.(token)
    }
    raf = requestAnimationFrame(() => transfer())
    return () => {
      cancelled = true
      cancelAnimationFrame(raf)
    }
  }, [
    chatId,
    composerRequest,
    embedded,
    embedGreeting,
    handleComposerInputChange,
    inputValueRef,
    onComposerRequestHandled,
    setPendingComposerSubmit,
    restoreDurableDraft,
  ])

  // Lifecycle guards. `hadMessagesRef` reflects the cached length so
  // doSend's "first message" branch doesn't fire spuriously.
  const chatIdStaleRef = useRef(false)
  const hadMessagesRef = useRef((cached?.messages?.length ?? 0) > 0)
  // Terminal promotion latch: false, or the reply it promoted (its durable
  // assistant id, or true when the stream carried none). See
  // promoteStreamToMessages for why it names its reply.
  const promotedRef = useRef(false)
  const activeAssistantDataKeyRef = useRef(null)
  // A sealed row keeps the display identity it first painted under. Hidden
  // cuts grow its reply surface instead of remounting the earlier paragraph.
  // eslint-disable-next-line react-hooks/exhaustive-deps -- Reset the identity cache when this pane changes chat.
  const assistantDisplayKeys = useMemo(() => new Map(), [chatId])
  // Current promotion is owned by the stream's durable assistant id. This
  // sticky mount bridge is the id-less rolling-data fallback: its captured ts
  // may identify the kept DB partial until markBridged() retires the gate.
  const [bridgeMountInputs, setBridgeMountInputs] = useState(() => ({
    runningAtMount: !!cached?.running,
    lastMsgAtMount: cached?.messages?.length
      ? cached.messages[cached.messages.length - 1]
      : null,
  }))
  const bridgeHook = useBridgePartial(bridgeMountInputs)

  // Ref mirror of `sending`. Read by doSend's queue-vs-fresh-send
  // guard (and by fetchMessages). Reading state directly would
  // capture a render-time value in doSend's closure — stale when
  // doSend is invoked from a callback that crosses a render boundary
  // (e.g. a send right after Stop's setSending(false)).
  // The ref is updated every render so it always reflects the latest
  // commit. The peer ref for streaming state lives inside
  // useStreamConnection and is exposed below as `isStreamingRef`.
  const sendingRef = useRef(false)
  sendingRef.current = sending
  // The answer the attached stream says is running, or null with no stream.
  // Called only from callbacks, after useStreamConnection below has run.
  function liveStreamAssistantOwner() {
    return isStreamingRef.current ? latestAssistantMessageIdRef.current : null
  }
  // Identity of the one fresh-send request that has rendered locally but has
  // not settled its POST yet. This is deliberately a transaction ref, not a
  // fourth "running" flag: it never renders UI and is cleared by the exact
  // request that created it. Runtime polling may observe the previous idle
  // snapshot while app context, settings, or the POST is still in flight;
  // that snapshot cannot retire this locally-owned start.
  const localStartRequestRef = useRef(null)
  // The one Resume POST this view has in flight. Its acknowledgement commits
  // the continuation row that replaces the recovery card; a runtime read that
  // lands first would retire the card with no row in its place.
  const resumeRequestRef = useRef(null)
  // Terminal drain events are a wake-up hint for one exact attempt, never a
  // replacement for inspecting the durable outbox. Retain the hint only while
  // its cid + draft identity still name the mounted composer owner.
  const failedSendTerminalRef = useRef(null)
  const failedSendOutboxReconcileSeqRef = useRef(0)
  const failedSendChatIdRef = useRef(String(chatId))
  useLayoutEffect(() => {
    failedSendChatIdRef.current = String(chatId)
    failedSendTerminalRef.current = null
    failedSendOutboxReconcileSeqRef.current += 1
    return () => {
      failedSendOutboxReconcileSeqRef.current += 1
      failedSendTerminalRef.current = null
    }
  }, [chatId])
  // Re-entrancy guard for doSendSilent (answer submissions). sendingRef
  // alone cannot guard doSendSilent because answer sends are deliberately
  // allowed while sendingRef is true (the runner is parked waiting for
  // the answer). A dedicated flag flipped synchronously at entry protects
  // against a fast double-tap submitting the same answer twice.
  const sendSilentInFlightRef = useRef(false)
  // If a POST's acknowledgement is lost, the composer is restored with the
  // same logical message identity. An unchanged retry reuses its cid so the
  // backend can acknowledge the durable row instead of starting a twin turn.
  // Ref mirrors of prop callbacks. doSend / doSendSilent are
  // memoized via useCallback; if these props were listed in the
  // deps array, every parent re-render that passed a fresh function
  // identity would re-create both callbacks (and any consumers'
  // useEffect-on-doSend would re-fire). Keeping them out of deps
  // was an explicit choice (see the comment at doSend's deps
  // array below) — but reading the props directly from the closure
  // captured stale references the moment the parent dropped its
  // useCallback. Refs mirror the latest commit each render, so
  // doSend invokes whatever the parent passed THIS frame even when
  // the callback identity itself is frozen. stopVoice (from
  // useVoiceInput, not a prop) is mirrored below — its hook is
  // declared further down.
  const onMessageStartRef = useRef(onMessageStart)
  onMessageStartRef.current = onMessageStart
  const onOwnerActivityRef = useRef(onOwnerActivity)
  onOwnerActivityRef.current = onOwnerActivity
  const onFirstMessageRef = useRef(onFirstMessage)
  onFirstMessageRef.current = onFirstMessage
  // Accepted by the server, or kept on this device to be sent later: either way
  // this is no longer an untouched new chat.
  const acknowledgeFirstMessageAccepted = useCallback(() => {
    if (hadMessagesRef.current) return false
    hadMessagesRef.current = true
    onFirstMessageRef.current?.()
    return true
  }, [])
  const onStreamEndRef = useRef(onStreamEnd)
  onStreamEndRef.current = onStreamEnd
  const onExternalRunEventRef = useRef(onExternalRunEvent)
  onExternalRunEventRef.current = onExternalRunEvent
  // getContext: optional callback that returns a Promise<object|null> with
  // the current app state snapshot. Called on the fresh-send path only (not
  // the queue path, which is already mid-turn). The result is serialized as a
  // compact <app_state> block appended to the outgoing message content so the
  // backend agent receives it alongside the user's text.
  const getContextRef = useRef(getContext)
  getContextRef.current = getContext

  // Re-entry guard for handleStop: one Stop request at a time.
  const handlingStopRef = useRef(false)
  // A Stop in flight still counts as the turn for the owner's block: its
  // stream ends and the run's end is announced before the run is closed and
  // the block's site moved to the stopped reply (STOP_CLOSE_READS_MS).
  const [stopInFlight, setStopInFlight] = useState(false)

  // Bumped by handleStop (and any future hard-clear of local state)
  // so any in-flight fetchMessages can't resurrect cleared data.
  const fetchGenRef = useRef(0)

  // Every authoritative runtime read owns the same transport decision. This
  // includes chat activation after hidden work finishes: that path can inherit
  // a terminal connection error from the retained hidden pane even though the
  // newly read runtime is already settled.
  const retireUnownedRuntimeStream = useCallback((runtime) => {
    const localStartInFlight =
      localStartRequestRef.current?.chatId === String(chatId)
    if (shouldRetireStreamForRuntime({
      runtimeRunning: runtime.running,
      pendingQuestionId: runtime.pendingQuestionId,
      stopInFlight: handlingStopRef.current,
      localStartInFlight,
    })) {
      retireSettledStreamRef.current?.()
    }
  }, [chatId])

  // Pagination flag — one compact page at a time. Scroll authority remains in
  // useScrollMode, including while this network request is in flight.
  const loadingOlder = useRef(false)
  const olderPageRef = useRef(null)
  const paginationFollowupRafRef = useRef(0)
  const olderHistoryRetryRef = useRef({ timer: 0, attempts: 0 })
  const paginationLifecycleRef = usePaginationLifecycle({
    chatId,
    hidden,
    loadNonce,
    provisionalNewChat,
    searchAnchorKey: decisionAnchorKey || searchReveal?.anchorKey,
    searchRevealId: searchReveal?.id,
    loadingRef: loadingOlder,
    pageRef: olderPageRef,
    followupRafRef: paginationFollowupRafRef,
    retryRef: olderHistoryRetryRef,
  })
  // The same fence for newer pages of a detached window (loadNewerMessages).
  // The two directions never run at once; each owns its own page and retry.
  const loadingNewer = useRef(false)
  const newerPageRef = useRef(null)
  const newerPageFollowupRafRef = useRef(0)
  const newerHistoryRetryRef = useRef({ timer: 0, attempts: 0 })
  const newerPaginationLifecycleRef = usePaginationLifecycle({
    chatId,
    hidden,
    loadNonce,
    provisionalNewChat,
    searchAnchorKey: decisionAnchorKey || searchReveal?.anchorKey,
    searchRevealId: searchReveal?.id,
    loadingRef: loadingNewer,
    pageRef: newerPageRef,
    followupRafRef: newerPageFollowupRafRef,
    retryRef: newerHistoryRetryRef,
  })

  // ── Scroll subsystem ─────────────────────────────────────────────
  //
  // useScrollMode owns the entire scroll state machine: semantic lifecycle
  // transitions, the automatic scroll-write funnel, geometry-based bottom
  // detection, ResizeObserver layout updates, user-gesture ownership, mobile
  // keyboard handling, diagnostics, and hide-then-reveal restore on mount.
  //
  // The hook returns:
  //   • gestureWindowUntilRef — read by handleScroll to gate pagination
  //                             on user-driven scrolls only.
  //   • capture/commit/settle send intent
  //                           — the only boundary for submit geometry,
  //                             stale-gesture cancellation, and delayed pins.
  //   • revealed              — apply to .chat__scroll style for the
  //                             hide-then-reveal scroll restore.
  //
  // See useScrollMode.js + ARCHITECTURE.md "Chat scroll + steer
  // contract" for full design.
  // Promotion may publish the durable assistant row through the query cache
  // before React paints clearStreamItems. Remember the exact currently-painted
  // array at that boundary so selection can retire only that surface, never a
  // later continuation that merely happens to lag latestItemsRef by one render.
  const retiredAssistantItemsRef = useRef(null)
  const {
    gestureWindowUntilRef,
    revealed,
    capturePaginationRequest,
    preparePaginationPrepend,
    restorePaginationPrepend,
    readSendIntent,
    captureSendIntent,
    commitSendIntent,
    cancelQuestionSubmission,
    prepareQuestionSubmission,
    freezeForegroundReturn,
    freezeQuestionSubmission,
    freezeQueuedSubmission,
    holdForResume,
    resumeQuestionSubmissionOnResponse,
    revealConversationTail,
    revealPendingQuestion,
    revealOpenedPart,
    revealAnchor,
    reenterSavedLocation,
    reapplyActiveMode,
    settleSendIntent,
    settleStreamingPin,
    composerEdited,
    paneResized,
    reader,
    pinning,
    following,
    followLatest,
    resumeFollowAfterEntryAnswer,
    endEntryHoldForSubmit,
    followEntryAnswerResponse,
  } = useScrollMode({
    chatId,
    scrollRef,
    spacerRef,
    lastUserMsgRef,
    chatRef,
    footRef,
    messages,
    messagesRef,
    initialEntryPhase,
    onCachedCoordinateReady: acceptCachedReadingCoordinate,
    ownsReadingPosition: !hidden,
    readingHandoff: incomingHandoff,
    onReadingHandoffDone,
    tailDetachedRef: hasUnloadedNewerRef,
  })

  // Answer acceptance and response rendering are separate boundaries. Keep
  // the exact submit anchor after the POST settles; only the first renderable
  // activity for that same question releases a previously-followed card. This
  // layout effect runs after the response DOM commits but before it paints, so
  // FOLLOW begins with content rather than moving through blank tail room.
  useLayoutEffect(() => {
    if (!questionAnswerHandoffReady(questionFollowHandoff)) return
    resumeQuestionSubmissionOnResponse(questionFollowHandoff.submission)
    dispatchQuestionFollowHandoff({
      type: 'released',
      submission: questionFollowHandoff.submission,
    })
  }, [questionFollowHandoff, resumeQuestionSubmissionOnResponse])

  useLayoutEffect(() => {
    if (!questionAnswerHandoffReady(ownerAnswerFollowHandoff)) return
    followEntryAnswerResponse(ownerAnswerFollowHandoff.submission)
    dispatchOwnerAnswerFollowHandoff({
      type: 'released',
      submission: ownerAnswerFollowHandoff.submission,
    })
  }, [ownerAnswerFollowHandoff, followEntryAnswerResponse])

  // Forward committed pane-geometry changes to the scroll controller. A new
  // projected height (divider commit, projection/mode flip, rotation) signals
  // that the committed DOM geometry should re-apply the active mode under the
  // reader gate (design §2). Skipped entirely for single-pane chats
  // (paneContentHeight null) so today's resize behavior is untouched.
  //
  // Must be a layout effect: this is the only automatic scroll write in the
  // controller that would otherwise run after paint. Every other one is
  // pre-paint (syncLayout in a layout effect, the tail follow in a
  // ResizeObserver callback, settleStreamingPin in rAF), and running this one
  // post-paint shows the reader a frame at the old scroll position before the
  // correction lands — visible as a jump when pane geometry changes.
  useLayoutEffect(() => {
    if (paneContentHeight != null) paneResized()
  }, [paneContentHeight, paneResized])

  // A hidden retained owner is not an active runtime. The scroll controller
  // owns the visible -> hidden reading-position handoff; this layer only arms
  // freshness so the surface cannot paint stale history when it returns.
  useLayoutEffect(() => {
    if (!hidden) return
    if (provisionalNewChat) return
    if (keepTranscriptPainted) return
    // Arm the freshness + restoration gate while this surface is still
    // physically hidden. The return below reopens it on the saved window, so
    // the transcript from the previous visible lifetime is never shown as is
    // while a newer readable one is saved.
    setInitialEntryPhase('history')
    setLoading(true)
  }, [hidden, keepTranscriptPainted, provisionalNewChat])

  function rememberSendIntent(cid, intent) {
    if (!cid || !intent) return
    sendIntentByCidRef.current.set(cid, intent)
  }

  function forgetSendIntent({ cid = null, cidList = null } = {}) {
    if (cid) sendIntentByCidRef.current.delete(cid)
    if (Array.isArray(cidList)) {
      for (const value of cidList) sendIntentByCidRef.current.delete(value)
    }
  }

  function takeSendIntent(cid) {
    if (!cid) return null
    const intent = sendIntentByCidRef.current.get(cid) || null
    sendIntentByCidRef.current.delete(cid)
    return intent
  }

  function restoreReplacedSendIntent(cid, replacement, previous) {
    if (!cid || sendIntentByCidRef.current.get(cid) !== replacement) return
    if (previous) sendIntentByCidRef.current.set(cid, previous)
    else sendIntentByCidRef.current.delete(cid)
  }

  function forgetAllSendIntents() {
    sendIntentByCidRef.current.clear()
    queuedContinuationRef.current = null
  }

  // The first-message exception is shared by every direct/promotion/steer
  // path. Stream promotion can render a user row one React commit before
  // messagesRef catches up, so state alone is not authoritative. A row is
  // first only when both the state mirror and rendered transcript are empty.
  function isFirstVisibleUserMessage() {
    const stateHasUser = messagesRef.current.some(isOwnerUserMessage)
    const domHasUser = !!scrollRef.current?.querySelector('.chat__msg--user')
    return !stateHasUser && !domHasUser
  }

  // Every send/steer/promote lands through one semantic controller event. The
  // intent stays opaque here; the controller alone decides whether a later real
  // reader scroll invalidated it.
  function landSentMessage(cid, { intent, fallbackWillPin = false } = {}) {
    commitSendIntent({ cid, intent, fallbackWillPin })
  }

  const reconcileFailedSendOutbox = useCallback(async ({
    visibleMessages = messagesRef.current,
    pendingMessages = pendingQueue.pendingMessagesRef.current,
    authoritative = false,
    terminalOutcome = null,
    expectedAttempt = failedSendAttemptRef.current,
    expectedFetchGeneration = fetchGenRef.current,
  } = {}) => {
    if (!expectedAttempt) return 'none'
    const sequence = failedSendOutboxReconcileSeqRef.current + 1
    failedSendOutboxReconcileSeqRef.current = sequence
    const expectedChatId = String(chatId)
    const reconciliation = await coordinateFailedSendRecovery({
      expectedAttempt,
      expectedChatId,
      expectedGeneration: expectedFetchGeneration,
      expectedInspection: sequence,
      visibleMessages,
      pendingMessages,
      authoritative,
      terminalOutcome,
      inspectIntent: () => inspectOutboxIntent({
        chatId: expectedChatId,
        cid: expectedAttempt.cid,
        principalKey: outboxPrincipalKey(getToken()),
        attempt: expectedAttempt,
      }),
      readCurrent: () => ({
        chatId: failedSendChatIdRef.current,
        chatStale: chatIdStaleRef.current,
        generation: fetchGenRef.current,
        inspection: failedSendOutboxReconcileSeqRef.current,
        attempt: failedSendAttemptRef.current,
        visibleMessages: messagesRef.current,
        pendingMessages: pendingQueue.pendingMessagesRef.current,
        terminal: failedSendTerminalRef.current,
      }),
    })
    if (reconciliation.status === 'none' || reconciliation.status === 'superseded') {
      return reconciliation.status
    }
    return reconcileFailedSendAttempt(
      messagesRef.current,
      pendingQueue.pendingMessagesRef.current,
      {
        expectedAttempt,
        reportQueued: reconciliation.status === 'queued',
        reportMissing: reconciliation.status === 'missing',
        reportUnavailable: reconciliation.status === 'unconfirmed',
      },
    )
  }, [
    chatId,
    failedSendAttemptRef,
    messagesRef,
    pendingQueue.pendingMessagesRef,
    reconcileFailedSendAttempt,
  ])

  // Re-fetch messages from the API. Called when the SSE stream reconnects
  // and gets a 204 (no active broadcast — the chat finished while the
  // user was offline or on poor connectivity). Replaces stale messages
  // with the current DB state.
  const fetchMessages = useCallback(async ({
    force = false,
    terminal204 = false,
    authoritative = false,
    isCurrent,
    onReconciled,
    expectedFailedAttempt,
    failedAttemptTerminalOutcome = null,
  } = {}) => {
    if (sendingRef.current && !force) return
    // Until activation has loaded the transcript, it alone reads history and
    // attaches the live stream (see settleRuntime). Like a superseded read,
    // this is not the ambiguous `null` that callers may attach on.
    if (!activationSettledRef.current) return
    if (provisionalNewChatRef.current) return
    // A latest page cannot merge into a window detached from it without
    // replacing it under the reader. Runtime reads keep liveness current; the
    // transcript reconciles when the window reaches the latest message.
    if (hasUnloadedNewerRef.current) {
      latestDeferredRef.current = true
      return
    }
    const gen = fetchGenRef.current
    try {
      const res = await apiFetch(
        `${chatPath(chatId)}?limit=20&compact=1`,
        { timeoutMs: CHAT_FETCH_TIMEOUT_MS },
      )
      if (!res.ok) throw new Error(`CHAT_FETCH_FAILED_${res.status}`)
      const data = await res.json()
      if (chatIdStaleRef.current || isCurrent?.() === false) return
      // Discard if a Stop (or other clear) bumped gen while we waited.
      if (fetchGenRef.current !== gen) return
      let msgs = data.messages || []
      for (const msg of msgs) {
        if (msg.blocks) {
          for (const blk of msg.blocks) {
            if (blk.type === 'tool' && blk.status === 'running') {
              blk.status = 'done'
            }
          }
        }
      }
      await reconcileFailedSendOutbox({
        visibleMessages: msgs,
        pendingMessages: data.pending_messages || [],
        authoritative: true,
        terminalOutcome: failedAttemptTerminalOutcome,
        expectedAttempt: expectedFailedAttempt === undefined
          ? failedSendAttemptRef.current
          : expectedFailedAttempt,
        expectedFetchGeneration: gen,
      })
      // Outbox reconciliation is asynchronous too. A replaced stream or Stop
      // must not install an older terminal snapshot over its successor.
      if (chatIdStaleRef.current || fetchGenRef.current !== gen
          || isCurrent?.() === false) return
      const runtimeTransition = inspectRuntimeSnapshot(data)
      if (!runtimeTransition.adopt) return null
      commitRuntimeSnapshot(runtimeTransition)
      const preserveLocalTurn =
        !authoritative
        && force
        && (sendingRef.current || isStreamingRef.current || serverRunningRef.current)
      const staleSnapshot =
        !terminal204
        && !preserveLocalTurn
        && serverSnapshotBehindLocal(msgs, messagesRef.current)
      if (preserveLocalTurn) {
        // A new local turn can begin while the mounted copy of the previous
        // assistant row is still a stale partial. Refresh the durable history,
        // but retain any optimistic user/queue rows newer than the server page.
        // Skipping the commit wholesale made the previous completed reply
        // disappear until a full remount.
        const refreshed = mergeRecentMessagesIntoLoadedWindow({
          loadedMessages: messagesRef.current,
          loadedOffset: offsetRef.current,
          recentMessages: msgs,
          recentOffset: data.offset || 0,
          preserveLocalSuffix: true,
        })
        const handoff = reconcileFinishedReplyHandoff(finishedReplyHandoffRef.current, {
          serverMessages: msgs, mergedMessages: refreshed.messages, serverRunId: data.run_id,
        })
        finishedReplyHandoffRef.current = handoff.handoff
        commitMessages(handoff.messages, refreshed.offset, { total: data.total })
        setTranscriptReconcileSeq(seq => seq + 1)
      } else if (!staleSnapshot) {
        const refreshed = mergeRecentMessagesIntoLoadedWindow({
          loadedMessages: messagesRef.current,
          loadedOffset: offsetRef.current,
          recentMessages: msgs,
          recentOffset: data.offset || 0,
        })
        const handoff = reconcileFinishedReplyHandoff(finishedReplyHandoffRef.current, {
          serverMessages: msgs, mergedMessages: refreshed.messages, serverRunId: data.run_id,
        })
        finishedReplyHandoffRef.current = handoff.handoff
        commitMessages(handoff.messages, refreshed.offset, { total: data.total })
        setTranscriptReconcileSeq(seq => seq + 1)
      }
      if (data.running) {
        setSending(true)
      } else if (force && !preserveLocalTurn && !staleSnapshot) {
        setSending(false)
        sendingRef.current = false
      }
      if (data.running || (!preserveLocalTurn && !staleSnapshot)) {
        setServerRunningLocalState(!!data.running)
      }
      const runtimeGoal = goalPresentationFromRuntime(data)
      // A new provider session is created during the first turn, after this
      // ChatView has already mounted. Preserve the authoritative detail
      // metadata alongside the settled transcript so the runtime-policy owner
      // can adopt that session without requiring a page reload. Provider
      // session identity is what unlocks the exact context-usage query.
      const refreshedChatInfo = chatDetailCacheValue(data).chatInfo
      setGoalPresentationLocalState(runtimeGoal)
      setRecoveryRunId(data.recovery_run_id || null)
      if (embedded) setEmbeddedRunActive(!!data.running)
      const adoptAssistantOwner = shouldAdoptRuntimeAssistantOwner({
        runtimeRunning: !!data.running,
        localAuthoritative: preserveLocalTurn,
        authoritativeRefresh: authoritative,
        runtimeOwner: data.active_assistant_message_id,
        liveOwner: liveStreamAssistantOwner(),
        messages: messagesRef.current,
      })
      if (adoptAssistantOwner) {
        setActiveAssistantMessageId(data.active_assistant_message_id || null)
      }
      if (applyOwnerProjection(data)) setLiveQuestionId(data.pending_question_id || null)
      if (Array.isArray(data.waits)) setArmedWaits(data.waits)
      setServerHandoff(data.handoff || null)
      if (!staleSnapshot) setChatCompacting(chatId, data.compacting || null)
      setBackgroundHelpers(normalizeBackgroundHelpers(data.background_helpers))
      updateChatRuntimeCache(queryClient, chatMessagesQueryKey(chatId), {
        running: !!data.running,
        runId: data.run_id || null,
        runStatus: data.run_status || null,
        runtimeRevision: data.runtime_revision,
        recoveryRunId: data.recovery_run_id || null,
        handoff: data.handoff || null,
        goal: runtimeGoal,
        pending_messages: data.pending_messages || [],
        pending_revision: data.pending_revision,
        pending_question_id: data.pending_question_id || null,
        owner_requests: ownerRequestsOf(data),
        owner_block_run_id: data.owner_block_run_id ?? null,
        owner_requests_version: data.owner_requests_version,
        owner_requests_hidden: Boolean(data.pending_question_id),
        ...(adoptAssistantOwner ? {
          activeAssistantMessageId: data.active_assistant_message_id || null,
        } : {}),
        waits: data.waits || [],
        background_helpers: normalizeBackgroundHelpers(data.background_helpers),
        chatInfo: refreshedChatInfo,
      })
      // Reconcile pending queue against authoritative server state.
      // hydrate() already preserves truly optimistic/in-flight local rows
      // whose POST has not committed yet. Server-confirmed rows omitted from
      // pending_messages have been consumed/cancelled/steered and must be
      // dropped even while the agent turn is still running; preserving them
      // creates ghost queue chips that cannot be fast-forwarded.
      if (!preserveLocalTurn) {
        pendingQueue.hydrateFromTranscript(
          data.pending_messages || [], data.messages || [], data.pending_revision,
        )
      } else {
        // The transcript was merged above, so every owner row it proves
        // committed must leave the queue/steer surfaces in this same commit.
        pendingQueue.completeFromTranscript(data.messages || [])
      }
      const runtime = {
        running: !!data.running,
        activeAssistantMessageId: data.active_assistant_message_id || null,
        pendingQuestionId: data.pending_question_id || null,
        pendingLimitResume: isProviderLimitPause(tailResumableBlock(msgs)?.pause),
      }
      // Stream retirement and the authoritative replacement must be one
      // commit, not two paints separated by the detail request.
      onReconciled?.(runtime)
      retireUnownedRuntimeStream(runtime)
      return runtime
    } catch {
      void reconcileFailedSendOutbox({
        authoritative: false,
        terminalOutcome: failedAttemptTerminalOutcome,
        expectedAttempt: expectedFailedAttempt === undefined
          ? failedSendAttemptRef.current
          : expectedFailedAttempt,
        expectedFetchGeneration: gen,
      })
      // Network error — silent, user can retry. Callers that need to attach
      // to a newly announced run must distinguish this ambiguous result from
      // an authoritative idle verdict.
      return null
    }
  }, [
    chatId,
    applyOwnerProjection,
    commitMessages,
    hasUnloadedNewerRef,
    pendingQueue.hydrateFromTranscript,
    pendingQueue.completeFromTranscript,
    embedded,
    queryClient,
    reconcileFailedSendOutbox,
    commitRuntimeSnapshot,
    inspectRuntimeSnapshot,
    retireUnownedRuntimeStream,
    setActiveAssistantMessageId,
    setGoalPresentationLocalState,
  ])

  // A non-owner closure writes a durable unanswered record. Reconcile the
  // transcript when the server's request projection loses an id so that the
  // trace appears in this pane now, not only after reload.
  useEffect(() => {
    if (ownerClosedSerial) void fetchMessages({ force: true })
  }, [ownerClosedSerial, fetchMessages])

  const settleAmbiguousSendConfirmation = useCallback((failedAttempt) => (
    settleFailedSendConfirmation(
      () => fetchMessages({ force: true, expectedFailedAttempt: failedAttempt }),
      options => reconcileFailedSendAttempt(
        messagesRef.current,
        pendingQueue.pendingMessagesRef.current,
        { ...options, expectedAttempt: failedAttempt },
      ),
    )
  ), [
    fetchMessages,
    messagesRef,
    pendingQueue.pendingMessagesRef,
    reconcileFailedSendAttempt,
  ])

  // Active-turn runtime reconciliation. The SSE stream is authoritative for
  // assistant output, but queued-message affordances depend on the durable
  // Chat.running + Chat.pending_messages fields. Mobile backgrounding, an
  // old service-worker client, or a queue POST that acks without canonical
  // pending_message can leave the mounted view showing a stale Stop button
  // until some unrelated local event (like focusing the composer) causes a
  // refresh. While a turn or visible queue exists, poll the small chat state
  // payload and hydrate only runtime fields — do not replace the transcript.
  const refreshRuntimeState = useCallback(async ({ shared = false } = {}) => {
    if (provisionalNewChatRef.current) return null
    // Until activation settles it alone reads this chat, and the result below
    // would be discarded anyway; a focus or recovery nudge during activation
    // must not spend a runtime read the activation already makes redundant.
    if (!activationSettledRef.current) return null
    const gen = fetchGenRef.current
    try {
      const read = () => (
        apiFetch(`${chatPath(chatId)}/runtime`, { timeoutMs: CHAT_FETCH_TIMEOUT_MS })
          .then(res => jsonOrThrow(res, 'Runtime refresh failed'))
      )
      const data = await (shared ? sharedRuntimeRead(chatId, read) : read())
      if (chatIdStaleRef.current) return null
      // A running status alone must not attach a stream over a transcript that
      // never loaded; a resumed reply would then look like the whole chat. An
      // activation retry can begin while this read is in flight.
      if (!activationSettledRef.current) return null
      if (fetchGenRef.current !== gen) return null
      // Runtime-only reads cannot retire recovery before Resume appends its acknowledged row.
      if (resumeRequestRef.current?.chatId === String(chatId)) return null
      const runtimeTransition = inspectRuntimeSnapshot(data)
      if (!runtimeTransition.adopt) return null
      const serverPending = data.pending_messages || []
      const runtime = {
        running: !!data.running,
        activeAssistantMessageId: data.active_assistant_message_id || null,
        pendingQuestionId: data.pending_question_id || null,
      }
      // The SSE stream is the source of truth for "a turn is live" — this poll
      // is only a fallback. While the stream is alive (isStreamingRef) or a Stop
      // is in flight, local optimistic state is authoritative: this background
      // poll must NOT tear down sending nor hydrate/clobber the queue (the poll
      // racing the optimistic queue was the steer + handleStop e2e flake). Only
      // when the stream is genuinely dead (a stale Stop with no real turn) does
      // the server snapshot win. Event-driven over polling — see
      // docs/architecture.md "determinism".
      const localStartInFlight =
        localStartRequestRef.current?.chatId === String(chatId)
      const localAuthoritative =
        handlingStopRef.current || localStartInFlight || isStreamingRef.current
      const adoptAssistantOwner = shouldAdoptRuntimeAssistantOwner({
        runtimeRunning: runtime.running,
        localAuthoritative,
        runtimeOwner: runtime.activeAssistantMessageId,
        liveOwner: liveStreamAssistantOwner(),
        messages: messagesRef.current,
      })
      if (adoptAssistantOwner) {
        setActiveAssistantMessageId(runtime.activeAssistantMessageId)
      }
      if (shouldRecoverSettledRuntime({
        settledRun: runtimeTransition.settled,
        runtimeRunId: data.run_id || null,
        runtimeRunning: !!data.running,
        pendingCount: serverPending.length,
        streamStillActive: isStreamingRef.current,
        stopInFlight: handlingStopRef.current,
        localStartInFlight,
      })) {
        // The backend has durably finalized a run but this browser missed its
        // terminal SSE event. Re-read the transcript before retiring the stale
        // transport so a saved final reply can never remain hidden behind the
        // cached in-flight surface. Commit the terminal revision only through
        // that detail read; failure leaves the running revision current so the
        // next runtime poll retries.
        const settled = await fetchMessages({
          force: true,
          terminal204: true,
          authoritative: true,
        })
        if (settled?.running === false) {
          retireSettledStreamRef.current?.()
        }
        return { ...runtime, transcriptCurrent: settled != null }
      }
      commitRuntimeSnapshot(runtimeTransition)
      setRecoveryRunId(data.recovery_run_id || null)
      // A finalized reply can advance while this client holds an idle warm
      // cache with no stream left to reconcile it. Foreground runtime reads
      // already carry the durable version; when it disproves the cache, use
      // the same authoritative detail path a full reload would use. A window
      // detached from the latest message defers that read until it attaches,
      // so this runtime read alone settles its controls below.
      const transcriptReconcile = runtimeTranscriptReconcile({
        transcriptStale: shouldRefetchTranscriptForRuntime(
          queryClient.getQueryData(chatMessagesQueryKey(chatId)),
          data,
          localAuthoritative,
        ),
        detached: hasUnloadedNewerRef.current,
      })
      if (transcriptReconcile === 'refetch') {
        const refreshed = await fetchMessages({ force: true, authoritative: true })
        return { ...runtime, transcriptCurrent: refreshed != null }
      }
      if (transcriptReconcile === 'defer') latestDeferredRef.current = true
      if (data.running) {
        setSending(true)
      } else if (serverPending.length === 0 && !localAuthoritative) {
        // Stream is dead and the server is idle+empty: clear the stale Stop.
        setSending(false)
        sendingRef.current = false
        // Same retirement rule as activation: a settled runtime with no
        // queue, owner input, or local turn owner retires the drawer marker.
        if (shouldRetireSettledRunMarker({
          pendingQuestionId: runtime.pendingQuestionId,
        })) onRuntimeSettledIdle?.()
      }
      // Apply local UI state directly, then publish the complete runtime
      // snapshot once. The side-effecting field setters are for independent
      // optimistic transitions; using them here made one poll emit up to three
      // persisted-cache updates for a single server response.
      setServerRunningLocalState(!!data.running)
      const runtimeGoal = goalPresentationFromRuntime(data)
      setGoalPresentationLocalState(runtimeGoal)
      const pendingQuestionId = runtime.pendingQuestionId
      if (applyOwnerProjection(data)) setLiveQuestionId(pendingQuestionId)
      if (Array.isArray(data.waits)) setArmedWaits(data.waits)
      setServerHandoff(data.handoff || null)
      setChatCompacting(chatId, data.compacting || null)
      setBackgroundHelpers(normalizeBackgroundHelpers(data.background_helpers))
      updateChatRuntimeCache(queryClient, chatMessagesQueryKey(chatId), {
        running: !!data.running,
        runId: data.run_id || null,
        runStatus: data.run_status || null,
        runtimeRevision: data.runtime_revision,
        recoveryRunId: data.recovery_run_id || null,
        handoff: data.handoff || null,
        goal: runtimeGoal,
        pending_messages: serverPending,
        pending_revision: data.pending_revision,
        pending_question_id: pendingQuestionId,
        owner_requests: ownerRequestsOf(data),
        owner_block_run_id: data.owner_block_run_id ?? null,
        owner_requests_version: data.owner_requests_version,
        owner_requests_hidden: Boolean(data.pending_question_id),
        ...(adoptAssistantOwner ? {
          activeAssistantMessageId: runtime.activeAssistantMessageId,
        } : {}),
        waits: data.waits || [],
        background_helpers: normalizeBackgroundHelpers(data.background_helpers),
      })
      // Don't let the fallback poll add/clobber the queue while a turn is live
      // (localAuthoritative, above) — the optimistic queue + confirmQueued
      // own it during a turn; hydrate only when the stream is dead, or in a
      // shared chat (embeddedSystemStream.js runtimeReadMergesQueue).
      if (runtimeReadMergesQueue({
        localAuthoritative,
        sharedChat: sharedQueueRef.current,
        stopInFlight: handlingStopRef.current,
      })) {
        pendingQueue.hydrate(serverPending, { revision: data.pending_revision })
      }
      // A question closes SSE replay by design: nothing can arrive before the
      // owner answers. If this view missed that event, read the compact detail
      // page that owns the card rather than inventing a runtime-only card.
      const hydrationKey = pendingQuestionId ? `${chatId}:${pendingQuestionId}` : null
      if (
        hydrationKey
        && !hasPendingQuestionMessage(
          messagesRef.current,
          pendingQuestionId,
        )
        && parkedQuestionHydrationRef.current !== hydrationKey
      ) {
        parkedQuestionHydrationRef.current = hydrationKey
        fetchMessages({ force: true }).finally(() => {
          if (parkedQuestionHydrationRef.current === hydrationKey) {
            parkedQuestionHydrationRef.current = null
          }
        })
      }
      // Reaching here idle and without a local owner means the retained
      // page matched its transcript version and lifecycle cards (otherwise it
      // was re-read above).
      return {
        ...runtime,
        transcriptCurrent: transcriptReconcile === 'current'
          && !data.running && !localAuthoritative,
      }
    } catch { /* background reconciliation is best-effort */ }
    return null
  }, [
    chatId,
    applyOwnerProjection,
    commitRuntimeSnapshot,
    fetchMessages,
    hasUnloadedNewerRef,
    inspectRuntimeSnapshot,
    messagesRef,
    onRuntimeSettledIdle,
    pendingQueue.hydrate,
    queryClient,
    setActiveAssistantMessageId,
    setGoalPresentationLocalState,
  ])

  // Every runtime reader in this view shares one read-and-apply per
  // generation; an old view's completion must not release a successor read.
  // Background refreshes (`shared`) also share the network read across views
  // of the same chat (runtimeReads.js). A caller that just wrote (a steer, a
  // run signal) reads fresh and never joins a shared read that may predate
  // its write.
  const reconcileRuntimeState = useCallback(({ shared = false } = {}) => {
    const generation = fetchGenRef.current
    const current = runtimeReconcileRef.current
    if (
      current?.chatId === chatId
      && current.generation === generation
      && (shared || !current.shared)
    ) {
      return current.promise
    }
    const owner = { chatId, generation, shared }
    owner.promise = refreshRuntimeState({ shared }).finally(() => {
      if (runtimeReconcileRef.current === owner) runtimeReconcileRef.current = null
    })
    runtimeReconcileRef.current = owner
    return owner.promise
  }, [chatId, refreshRuntimeState])

  const handleCompactionStored = useCallback(
    () => fetchMessages({ force: true }),
    [fetchMessages],
  )

  // Provider selection and automatic-resume persistence form one per-chat
  // policy owner. Transcript refresh remains an injected settled outcome.
  const {
    autoResumeEnabled,
    autoResumeError,
    autoResumeErrorSource,
    autoResumeSaving,
    chatInfo,
    clearAutoResumeError,
    handleAutoResumeChange,
    handleAutoResumeSettingsChange,
    mergeChatInfo,
    providerSwitchState,
    providerSwitching,
    setChatInfo,
  } = useChatRuntimePolicy({
    chatId,
    cached,
    hidden,
    onProviderSwitchSettled: handleCompactionStored,
    request: apiFetch,
  })

  // The ordinary menu's visibility doesn't grant permission to save a choice.
  // An embed that hides the menu may still need to reconfirm an app model.
  const canRecoverModel = embedded
    ? !readOnly && embedOperations?.includes('chat:settings') && embedOperations.includes('models:read')
      && (showPicker || chatInfo?.provider?.startsWith('app-'))
    : showPicker

  const requestModelRecovery = useCallback(err => {
    if (!canRecoverModel || !isModelSelectionRequiredFailure(err)) return false
    // Standalone embeds don't receive the shell's model-change event. A
    // refusal can be the first sign the cached catalogue is out of date.
    void modelQueries.registry.invalidate(queryClient)
    setModelSelectionRequest(request => request + 1)
    return true
  }, [canRecoverModel, queryClient])

  useLayoutEffect(() => {
    if (!newChatSession?.materialized || !newChatSession.chatInfo) return
    setChatInfo(newChatSession.chatInfo)
  }, [newChatSession?.chatInfo, newChatSession?.materialized, setChatInfo])

  // Until its row exists, a New Chat shows the agent it will be created with.
  const modelPrefs = modelQueries.prefs.useQuery({ enabled: provisionalNewChat }).data
  const agentInfo = chatInfo
    ?? (newChatSession ? newChatInfo(modelPrefs?.selected_agent, newChatSession.choice) : null)

  // Still true once the row exists, so an empty chat's context keeps reading 0.
  const neverStarted = provisionalNewChat
    || (!!chatInfo && !chatInfo.has_assistant_turns && messages.length === 0)

  // The running turn's latest context reading. The pane is keyed by chat, so
  // it never outlives this chat's stream.
  const [liveContext, setLiveContext] = useState(null)
  const {
    streamItems,
    latestItemsRef,
    streamAssistantMessageId,
    latestAssistantMessageIdRef,
    streamTurnOwnerRef,
    isStreaming,
    isStreamingRef,
    connectionError,
    catchUpCommitSeq,
    sendMessage: streamSend,
    connectToStream: connectLiveStream,
    retry,
    disconnect,
    clearStreamItems,
    retireStoppedStreamSnapshot,
    retireStaleStreamFrame,
    patchQuestionAnswers,
    attachStartedTurn,
    lastReadAtRef: streamLastReadAtRef,
  } = useStreamConnection(chatId, {
    // A hidden retained owner keeps its stream state but no transport.
    transportActive: !hidden,
    onOwnerSendAccepted: () => { void modelQueries.prefs.invalidate(queryClient) },
    onCatchUpSettled: acceptInitialStreamCatchUp,
    onConnectionLost: () => {
      // Browser transport ownership is uncertain here: the backend turn may
      // still be parked on a question or producing output. Preserve the
      // last-good assistant payload without retiring any run-owned state;
      // onNeedsRefresh below is the authority for whether the run truly ended.
      promoteStreamToMessages({ keepTurnOpen: true })
    },
    onStreamEnd: ({ continues, promotedMessage, runEndedTs } = {}) => {
      dispatchQuestionFollowHandoff({ type: 'stream_ended' })
      dispatchOwnerAnswerFollowHandoff({ type: 'stream_ended' })
      if (embedded && continues === false) setEmbeddedRunActive(false)
      const continuation = continues ? queuedContinuationRef.current : null
      queuedContinuationRef.current = null
      const localPromoted = continuation?.rows || null
      const continuationPinIntent = continuation?.intent || null
      const promotedRows = continues
        ? continuationRowsFromPromotedMessage(promotedMessage, localPromoted)
        : []
      // Read this before the rows become visible. Continuation markers are not
      // owner messages, but an ordinary first queued send is.
      const contIsFirstUser = promotedRows.length > 0
        ? isFirstVisibleUserMessage()
        : false
      const pinCid = promotedRows.length > 0 ? cidOf(promotedRows[0]) : null
      // The completed assistant and the rows starting its continuation form
      // one transcript boundary. A restored assistant may be bridged in place
      // above a newer local row, so committing the following rows separately
      // at the list tail makes a restart marker flash below that newer row.
      promoteStreamToMessages({
        followingMessages: promotedRows,
        authoritativeCut: true,
        runEndedTs,
      })
      if (continues) {
        // The next physical run has been created but its assistant identity is
        // established by the successor stream/runtime snapshot. Do not let the
        // completed run's owner reject that fresh surface in the handoff gap.
        setActiveAssistantMessageId(null)
        // Backend auto-promoted queued follow-ups into the next turn. Newer
        // backend code persists the visible rows separately while sending
        // combined text to the provider; older code returned one combined row.
        // The local queue was already trimmed when the
        // queued_turn_starting event arrived, so a message queued after
        // that event cannot be accidentally folded into this turn here.
        if (promotedRows.length > 0) {
          // A queued continuation is still a user send becoming the active
          // turn, so it follows the same send rule (see shouldPinSend):
          // pin only when first-or-at-physical-tail. Read the first-user check
          // before the boundary commit. When not pinning, leave the reader where
          // the previous turn left them — the continuation just appears
          // below without moving the scroll.
          promotedRef.current = false
          landSentMessage(pinCid, {
            intent: continuationPinIntent,
            // A missing delayed intent (for example after remount) degrades to
            // hold; the first-visible-message exception is the only fallback.
            fallbackWillPin: contIsFirstUser,
          })
        } else {
          // Server's promoted ts isn't in our local queue (cancel raced
          // with promote). Refetch authoritative state.
          promotedRef.current = false
          fetchMessages({ force: true })
        }
        setSending(true)
        setServerRunningState(true)
      } else {
        setActiveAssistantMessageId(null)
        setSending(false)
        sendingRef.current = false
        setServerRunningState(false)
        // A physical stream ending is not proof that the Goal is complete:
        // restart and other parks use this same transport boundary. Keep the
        // last verdict until the durable runtime supplies its actual outcome.
        const endingGoal = goalPresentationRef.current
        // Goal status and pending rows both belong to durable server truth at
        // this boundary, so either condition earns one terminal reconcile.
        // A Stop reads the held queue and the Goal itself once the run is
        // confirmed idle (it pauses the Goal); a refetch now could overwrite
        // the partial it is about to promote, and would show the stopped run
        // still open, bringing the turn, and Stop, back until the run closes.
        if (!handlingStopRef.current
          && (endingGoal || pendingQueue.pendingMessagesRef.current.length > 0)) {
          fetchMessages({ force: true, authoritative: true })
        }
        setPinnedSettleSeq(seq => seq + 1)
      }
      onStreamEnd?.({ continues })
    },
    onSystemEvent: event => {
      // A build_phase is chat-local: it only feeds this chat's milestone rail,
      // so accumulate it here (deduped by ts) instead of forwarding it to the
      // Shell, which has no handler for it.
      if (event?.type === 'build_phase') {
        setBuildPhases(prev => accumulateBuildPhase(prev, event))
        return
      }
      onSystemEvent?.(systemEventForChat(event, chatId))
    },
    onNeedsRefresh: fetchMessages,
    onQueuedTurnStarting: ({ ts, message } = {}) => {
      // Queue promotion, not enqueue, is when an owner row's actual model is
      // known and the backend updates recency. A non-owner head just causes a
      // harmless fresh read.
      void modelQueries.prefs.invalidate(queryClient)
      setActiveAssistantMessageId(null)
      // A queued message is being promoted into its OWN run — the rail's
      // run-start boundary for queue drains. useStreamConnection fires this
      // callback during catch-up replay too, in event order, so a reconnect
      // that replays the old run's log applies this reset at the same
      // position the live stream did (old-run phases, then reset) and the
      // rail always lands on the run being displayed.
      setBuildPhases(railAtRunStart())
      const consumedCids = message?._consumed_cids
      const serverRows = Array.isArray(message?._messages)
        ? message._messages.map(stripInternalUserMessageFields).filter(Boolean)
        : null
      const promotedAt = { revision: message?._pending_revision }
      const localPromoted = Array.isArray(consumedCids)
        ? pendingQueue.promoteManyByCid(consumedCids, promotedAt)
        : pendingQueue.promoteAll(undefined, promotedAt)
      const continuationRows = serverRows?.length ? serverRows : localPromoted
      // The pin intent was stamped at submit under the queued row's cid; the
      // backend echoes those cids back as _consumed_cids (or the promoted row
      // carries the head cid). Look it up by the head cid.
      const pinCid = cidOf(
        (serverRows && serverRows[0])
        || localPromoted
        || (Array.isArray(consumedCids) ? { cid: consumedCids[0] } : null),
      )
      queuedContinuationRef.current = {
        rows: continuationRows,
        intent: takeSendIntent(pinCid),
      }
      forgetSendIntent({ cidList: consumedCids })
    },
    onLiveQuestion: setLiveQuestionId,
    onOwnerRequests: (requests, hidden, blockRunId, version) => {
      if (applyOwnerProjection({ requests, hidden, block_run_id: blockRunId, requests_version: version })) {
        updateChatRuntimeCache(queryClient, chatMessagesQueryKey(chatId), {
          owner_requests: requests, owner_block_run_id: blockRunId, owner_requests_version: version,
          owner_requests_hidden: hidden,
        })
      }
    },
    onQuestionResponseStart: handleQuestionResponseStart,
    onContextUsage: setLiveContext,
    onSteeredIntoTurn: ({
      messages: steeredBatch,
      assistantMessageId,
      nextAssistantMessageId,
      sealedItems,
      pendingRevision,
    }) => {
      // The steer's transcript split has COMMITTED (fired for both providers,
      // including when Stop is pressed with a queued message): the backend has
      // sealed the assistant text streamed up to the split, persisted the user
      // message after it, and reset for the continuation. Mirror that exact
      // shape locally in one transcript commit: seal the current assistant
      // segment directly before the steered row, then let future text deltas
      // build a fresh streaming assistant block. Separate commits can briefly
      // paint the row ahead of the paragraph that was already visible.
      //
      // The split is owned by the live provider handle through the sink, so
      // this event always arrives AFTER the last block belonging to the sealed
      // segment. That ordering is what makes promoting the live
      // stream here correct; it is not a guess about where the server cut.
      //
      // It still follows the one visible-row scroll rule. Queue promotion and
      // explicit fast-forward keep the original submit snapshot until a real
      // reader scroll replaces it; tray/footer reflow alone is not intent.
      // Whether it pins or holds, the row gets the same permanent bottom
      // reservation as a normal send.
      //
      // Every row is durable, with its own timestamp and stable cid.
      const steeredMessages = steeredBatch.map(m => ({
        ...m,
        role: 'user',
        content: m.content || '',
        steered: true,
      }))
      // Internal carriers still seal the stream, but are not owner sends and
      // must not acquire a visible-row pin or advance drawer activity.
      const visibleSteeredMessage = steeredMessages.find(m => !m.hidden)
      const pinCid = cidOf(visibleSteeredMessage)
      const pinIntent = takeSendIntent(pinCid)
      promoteStreamToMessages({
        keepTurnOpen: true,
        items: sealedItems,
        assistantMessageId,
        followingMessages: steeredMessages,
        authoritativeCut: true,
      })
      // The sealed segment was promoted under the previous owner above. The
      // sink rotates synchronously at this cut, so adopt its successor before
      // the hook re-bases streamItems onto the new segment after this callback.
      setActiveAssistantMessageId(nextAssistantMessageId)
      const steeredIsFirstUser = isFirstVisibleUserMessage()
      // Arm the scroll mode BEFORE rendering the steered row. EventSource
      // callbacks are outside React's synthetic event layer, and query-cache
      // listeners can observe the transcript update immediately; setting the
      // mode first prevents a one-frame "row appears low, then snaps up" steer.
      if (visibleSteeredMessage) {
        landSentMessage(pinCid, {
          intent: pinIntent,
          // Never infer a delayed pin from the reader's later position.
          fallbackWillPin: steeredIsFirstUser,
        })
      }
      const keyboardDismissRequest = steerKeyboardDismissRequestRef.current
      if (keyboardDismissRequest
          && keyboardDismissRequest.chatId === String(chatId)
          && keyboardDismissRequest.cid === pinCid) {
        steerKeyboardDismissRequestRef.current = null
        // This state update batches with the transcript commit below. The
        // layout effect waits for the exact row, after useScrollMode has
        // applied its pin/hold, before allowing keyboard geometry to change.
        setCommittedSteerKeyboardDismiss(keyboardDismissRequest)
      }
      // The rows have now genuinely left `chat.pending_messages`, so retire the
      // tray entries the deferred-cut window kept durably queued but hidden.
      // The cut is the one place that owns the hand-off for both providers.
      pendingQueue.completeByCid(steeredMessages.map(cidOf), { revision: pendingRevision })
      forgetSendIntent({ cidList: steeredMessages.map(cidOf) })
      // This event is the backend's authoritative transcript commit. Refresh
      // the shell's chat list here so a deferred steer advances drawer recency
      // at the cut, rather than waiting for the entire agent turn to finish.
      if (visibleSteeredMessage) onOwnerActivityRef.current?.()
    },
    onSteerDeliveryFailed: ({ consumePendingCids } = {}) => {
      const cids = Array.isArray(consumePendingCids)
        ? consumePendingCids
        : []
      if (cids.includes(steerKeyboardDismissRequestRef.current?.cid)) {
        steerKeyboardDismissRequestRef.current = null
      }
      pendingQueue.releaseSteerReservation(cids)
      forgetSendIntent({ cidList: cids })
      // A direct Cmd/Ctrl+Enter steer has no local tray row. The same
      // authoritative refresh restores it from the durable reserve; existing
      // fast-forward rows simply become actionable again.
      fetchMessages({ force: true })
    },
  })

  retireSettledStreamRef.current = () => {
    disconnect({ clearStreaming: true })
    clearStreamItems()
  }

  // Every live-stream attach in this view goes through here. The stream
  // extends the latest assistant row, which a detached window does not hold,
  // so attaching waits until the window reaches the latest message.
  const connectToStream = useCallback((resetState = false) => {
    if (hasUnloadedNewerRef.current) {
      latestDeferredRef.current = true
      return Promise.resolve()
    }
    return connectLiveStream(resetState)
  }, [connectLiveStream, hasUnloadedNewerRef])

  // useScrollMode's layout effect is registered before this one. At a steer
  // cut it therefore commits the new row's PIN_USER_MSG/ANCHOR_AT position
  // first; only then may a still-focused, otherwise-unchanged touch composer
  // close its keyboard. A draft edit or focus move during a deferred provider
  // cut is newer owner intent and must not be interrupted by the old tap.
  useLayoutEffect(() => {
    const request = committedSteerKeyboardDismiss
    if (!request) return
    if (request.chatId !== String(chatId)) {
      setCommittedSteerKeyboardDismiss(null)
      return
    }
    const scrollEl = scrollRef.current
    const escapedCid = typeof CSS !== 'undefined' && CSS.escape
      ? CSS.escape(request.cid)
      : request.cid
    const committedRow = scrollEl?.querySelector(
      `.chat__msg--user[data-cid="${escapedCid}"]`,
    )
    if (!committedRow) return

    setCommittedSteerKeyboardDismiss(null)
    const inputEl = inputRef.current
    if (document.activeElement === inputEl
        && inputValueRef.current === request.draft) {
      inputEl.blur()
    }
  }, [chatId, committedSteerKeyboardDismiss, inputValueRef])
  // The composer clears before this boundary, so a slow picker save delays
  // transport without swallowing text entered after Send.
  const settingsSaved = useCallback(async () => {
    await settingsSaveTailRef.current
    if (chatIdStaleRef.current) {
      throw new Error('This chat is no longer open.')
    }
  }, [])
  const sendAfterSettingsSaved = useCallback(async (text, attachments, options) => {
    await settingsSaved()
    return streamSend(text, attachments, options)
  }, [settingsSaved, streamSend])

  useEffect(() => {
    if (retiredAssistantItemsRef.current !== streamItems) {
      retiredAssistantItemsRef.current = null
    }
  }, [streamItems])

  // System run activity is a structured sequence, not a running boolean: it
  // preserves coalesced start+finish events. Reconciliation is single-flight
  // and drains the latest sequence without effect cleanup cancelling an older
  // GET. Only an authoritative/announced start attaches; a Stop-invalidated
  // `undefined` fetch result never can.
  const effectiveRunSignal = embedded ? embeddedRunSignal : externalRunSignal
  const externalSignalRef = useRef(effectiveRunSignal)
  externalSignalRef.current = effectiveRunSignal
  const processedExternalSignalRef = useRef(effectiveRunSignal)
  const externalReconcileInFlightRef = useRef(false)
  const externalClaimedRunRef = useRef(false)
  // A run's end signal drained while a Stop was in flight: the Stop read only
  // the runtime for it, so handleStop reads the saved transcript once it has
  // given up ownership and the run is seen closed (settleRunEndedDuringStop).
  const runEndedDuringStopRef = useRef(false)
  const reconcileExternalActivity = useCallback(async () => {
    // A retained surface from the other workspace world is layout state, not a
    // second chat runtime. Its visible twin owns fetch/stream reconciliation.
    // Until activation has loaded the transcript, it alone reads history and
    // attaches the stream, so signals stay unprocessed and are drained once it
    // settles: a start its snapshot missed must still attach.
    const signalPending = () => (
      !hiddenRef.current
      && activationSettledRef.current
      && processedExternalSignalRef.current.seq < externalSignalRef.current.seq
    )
    if (externalReconcileInFlightRef.current) return
    externalReconcileInFlightRef.current = true
    try {
      while (signalPending()) {
        const previous = processedExternalSignalRef.current
        const target = externalSignalRef.current
        processedExternalSignalRef.current = target
        const delta = chatRunSignalDelta(previous, target)
        // A Stop in flight ends this turn itself (handleStop). Until it
        // settles, a detail read would still show the stopped run open (its
        // runner closes it later) and bring the turn, and Stop, back.
        if (handlingStopRef.current) {
          if (delta.finished) runEndedDuringStopRef.current = true
          await reconcileRuntimeState()
          continue
        }
        const locallyActive = (
          sendingRef.current
          || isStreamingRef.current
          || localStartRequestRef.current?.chatId === String(chatId)
        ) && !externalClaimedRunRef.current
        if (!delta.started && !delta.finished) {
          // Retire reads begun before this committed invalidation.
          fetchGenRef.current += 1
          invalidateSharedRuntimeRead(chatId)
          // Read fresh rather than joining a poll that predates the change.
          const runtime = await refreshRuntimeState()
          // Idle lifecycle changes also add finished records to the transcript.
          // Skip the detail page only when the runtime read proved the retained
          // transcript current: every reconnect raises this signal per visible chat.
          if (!runtime?.transcriptCurrent && !sendingRef.current && !isStreamingRef.current) {
            await fetchMessages({ force: true, authoritative: true })
          }
          continue
        }
        if (locallyActive) {
          // A hidden retained pane can miss the terminal stream event while
          // Shell still records the run finish. Re-enter the runtime owner
          // here: it protects an unacknowledged fresh send, but an idle server
          // verdict after a revisioned run transition refreshes the final
          // transcript and retires the stale stream. The old non-authoritative
          // detail read deliberately preserved local activity, so the pane
          // could return with its shimmer and Stop control stuck on.
          await reconcileRuntimeState()
          continue
        }

        if (delta.started && !delta.finished) {
          externalClaimedRunRef.current = true
          sendingRef.current = true
          setSending(true)
          setServerRunningState(true)
        } else if (delta.finished) {
          externalClaimedRunRef.current = false
          sendingRef.current = false
          setSending(false)
          setServerRunningState(false)
        }

        const snapshot = await fetchMessages({
          force: true,
          authoritative: true,
        })
        if (externalSignalRef.current.seq !== target.seq) continue
        // A detached window defers the detail read (no snapshot), but the
        // signal alone still settles a finish for the embedding app. Without
        // that read a finish cannot be told from a usage-limit pause, so it
        // reports chat_run_finished either way.
        const running = snapshot === undefined && hasUnloadedNewerRef.current
          ? (delta.finished ? false : undefined)
          : snapshot?.running
        if (running === false) {
          externalClaimedRunRef.current = false
          if (embedded) setEmbeddedRunActive(false)
          if (!snapshot?.pendingLimitResume) {
            onExternalRunEventRef.current?.('chat_run_finished')
          }
        } else if (running === true && embedded) {
          setEmbeddedRunActive(true)
        }
        if (
          shouldAttachRunningStream({
            running: running === true || (snapshot === null && delta.started),
            pendingQuestionId: snapshot?.pendingQuestionId,
          })
          && !delta.finished
          && !isStreamingRef.current
        ) {
          void connectToStream(true)
        }
      }
    } finally {
      externalReconcileInFlightRef.current = false
      if (signalPending()) queueMicrotask(reconcileExternalActivity)
    }
  }, [
    chatId,
    connectToStream,
    embedded,
    fetchMessages,
    hasUnloadedNewerRef,
    isStreamingRef,
    reconcileRuntimeState,
    refreshRuntimeState,
  ])
  useEffect(() => {
    if (hidden || provisionalNewChat) return
    reconcileExternalActivity()
  }, [
    activationSettled,
    effectiveRunSignal.seq,
    hidden,
    provisionalNewChat,
    reconcileExternalActivity,
  ])

  const ensureRuntimeStreamConnected = useCallback((runtime) => {
    if (!shouldRepairRuntimeStream({
      ...runtime,
      isStreaming: isStreamingRef.current,
      connectionError,
    })) return
    // The stream hook owns pending and live attachment, including retries.
    // Runtime callers request attachment without owning its lifetime.
    void connectToStream(true)
  }, [connectToStream, connectionError, isStreamingRef])

  // The same chat can stay mounted twice, one copy per workspace world, and a
  // hidden copy is not updated. Everything a copy shows besides its transcript
  // is therefore as old as its last visit when it returns; this takes it from
  // the cache the painted copy keeps current. The activation read still follows
  // and stays the authority: nothing acts on this until it settles.
  const adoptSavedRuntime = (saved) => {
    const transition = inspectRuntimeSnapshot(saved)
    if (!transition.adopt) return
    commitRuntimeSnapshot(transition)
    setCaughtUpChatId(activationIdentity)
    const running = !!saved.running
    setServerRunningLocalState(running)
    setActiveAssistantMessageId(saved.activeAssistantMessageId)
    setRecoveryRunId(saved.recoveryRunId || null)
    setGoalPresentationLocalState(saved.goal)
    setArmedWaits(saved.waits || [])
    setServerHandoff(saved.handoff || null)
    setBackgroundHelpers(normalizeBackgroundHelpers(saved.background_helpers))
    // The saved copy may predate an answer this one saw saved, so its rows never
    // prove one gone (savedAnswerRecords); only a server read does.
    if (applyOwnerProjection({ ...saved, messages: null })) setLiveQuestionId(saved.pending_question_id || null)
    // Only a server read counts as fresh (see ownerProjectionFresh).
    setOwnerProjectionFresh(false)
    pendingQueue.hydrateFromTranscript(
      saved.pending_messages, saved.messages, saved.pending_revision,
    )
    if (running) {
      setSending(true)
      return
    }
    setSending(false)
    sendingRef.current = false
    // The turn this copy last showed ended while it was hidden. Its reply is in
    // the saved transcript now, so the live frame must not be drawn beside it. A
    // copy that keeps its own rows lacks that reply, so it keeps whatever frame
    // it has until the read.
    if (returnedFrameRef.current != null) return
    retireUnownedRuntimeStream({ running, pendingQuestionId: saved.pending_question_id })
  }
  const adoptSavedRuntimeRef = useRef(adoptSavedRuntime)
  adoptSavedRuntimeRef.current = adoptSavedRuntime

  // The painted copy keeps the cache current except for what only its stream
  // and its own sends told it. It adds that as it leaves: a layout cleanup, so
  // it lands before the arriving copy's layout effect below reads the cache.
  const { confirmedQueue } = pendingQueue
  useLayoutEffect(() => {
    if (hidden || provisionalNewChat) return undefined
    return () => {
      // A copy that never settled learned nothing the cache lacks.
      if (!hiddenRef.current || !activationSettledRef.current) return
      const queryKey = chatMessagesQueryKey(chatId)
      const cached = queryClient.getQueryData(queryKey)
      // Another pane's copy may have read the server since this one did.
      const cacheIsNewer = runtimeSnapshot(cached)?.revision > runtimeSnapshotRef.current?.revision
      updateChatRuntimeCache(queryClient, queryKey, {
        ...(!cacheIsNewer && {
          running: sendingRef.current || isStreamingRef.current || serverRunningRef.current,
          activeAssistantMessageId: activeAssistantMessageIdRef.current,
        }),
        ...confirmedQueue(cached?.pending_revision),
      })
    }
  }, [chatId, confirmedQueue, hidden, isStreamingRef, provisionalNewChat, queryClient])

  const wasHiddenRef = useRef(hidden)
  useLayoutEffect(() => {
    const becameVisible = wasHiddenRef.current && !hidden
    wasHiddenRef.current = hidden
    if (!becameVisible) return
    // Composer drafts are chat-scoped across workspace worlds. A hidden retained
    // owner does not receive input events, so reconcile from the durable draft at
    // the visibility boundary before its first painted frame.
    restoreDurableDraft()
    // Hiding closed the entry gate, and the activation effect below reopens it
    // only after a paint: a blank frame on every return. Open it here with the
    // same saved window that effect chooses. An unreadable one stays closed.
    returnedFrameRef.current = null
    if (provisionalNewChat) return
    const saved = queryClient.getQueryData(chatMessagesQueryKey(chatId))
    let entryState = chatCacheEntryState(
      saved,
      initialActivationAnchorKey,
      !decisionAnchorKey && !searchReveal && savedCoordinateHasNestedPart,
    )
    if (entryState === 'missing' && !decisionAnchorKey && !searchReveal && !handoffMode
        && savedReadingRowMounted(chatId, scrollRef.current)) {
      entryState = chatCacheEntryState(saved)
      if (entryState !== 'missing') returnedFrameRef.current = String(chatId)
    }
    if (saved) adoptSavedRuntimeRef.current(saved)
    // The activation effect below checks it, but only after this commit.
    setActivationPhase('pending')
    if (entryState === 'missing') return
    if (returnedFrameRef.current == null) {
      applyMessagesToView(saved.messages, Number.isInteger(saved.offset) ? saved.offset : 0)
      setHasUnloadedNewer(hasUnloadedNewerMessages(saved))
    }
    setLoading(false)
    setInitialEntryPhase(cacheEntryPhase(entryState))
  }, [
    applyMessagesToView,
    chatId,
    decisionAnchorKey,
    handoffMode,
    hidden,
    initialActivationAnchorKey,
    provisionalNewChat,
    queryClient,
    restoreDurableDraft,
    savedCoordinateHasNestedPart,
    searchReveal,
    setActivationPhase,
    setHasUnloadedNewer,
  ])

  const {
    listening,
    listeningRef,
    stopVoice,
    toggleVoice,
    acceptEdit,
  } = useVoiceInput({
    onTranscript: handleComposerInputChange,
    inputRef,
  })

  dictationRef.current = acceptEdit

  // Ref mirror of stopVoice (peer of onMessageStartRef /
  // onFirstMessageRef above). useVoiceInput may not memoize its
  // return, so doSend's closure would capture a stale function
  // ref if we read stopVoice directly without including it in
  // deps. Mirror via ref to stay closure-safe without churning
  // doSend's identity.
  const stopVoiceRef = useRef(stopVoice)
  stopVoiceRef.current = stopVoice

  // Abort voice capture the moment this chat is hidden behind Settings, matching
  // the pre-unification unmount behavior — the mic must never stay hot off-screen.
  useEffect(() => {
    if (hidden && listeningRef.current) stopVoiceRef.current?.()
  }, [hidden, listeningRef])

  // Snapshot stream into a permanent message. Idempotent — both
  // handleStop and onStreamEnd may call this.
  //
  // The durable assistant id replaces exactly its owned row wherever it sits;
  // a new id appends. Id-less rolling data can still use the guarded mount-ts
  // bridge so returning mid-stream does not duplicate the kept DB partial.
  function promoteStreamToMessages({
    keepTurnOpen = false,
    followingMessages = [],
    items: explicitItems = null,
    assistantMessageId: explicitAssistantMessageId = undefined,
    authoritativeCut = false,
    runEndedTs = null,
  } = {}) {
    const following = Array.isArray(followingMessages)
      ? followingMessages.filter(Boolean)
      : []
    const items = Array.isArray(explicitItems)
      ? explicitItems
      : latestItemsRef.current
    const assistantMessageId = explicitAssistantMessageId === undefined
      ? latestAssistantMessageIdRef.current
      : explicitAssistantMessageId
    // The latch keeps Stop and done from promoting one reply twice. Only this
    // tab's own start paths clear it, so a turn this tab merely observes
    // (another tab or device, a helper result, a timer) arrives with the
    // previous reply's latch still set. A different durable id proves that is
    // a new reply: swallowing its terminal promotion retired the painted reply
    // with nothing in its place until the next detail read.
    const latch = promotedRef.current
    const latchedOtherReply = typeof latch === 'string' && !!assistantMessageId
      && latch !== assistantMessageId
    if (latch && !latchedOtherReply && !keepTurnOpen && following.length === 0) return
    if (items.length === 0 && following.length === 0) return
    if (!authoritativeCut && !assistantStreamBelongsToActiveMessage(
      assistantMessageId,
      activeAssistantMessageIdRef.current,
    )) {
      // A restart can leave an old sessionStorage snapshot alive after the
      // server has moved to another assistant. Regenerable stream state may be
      // discarded, but continuation rows delivered with this boundary are
      // durable and still belong at their timestamp-defined positions.
      if (following.length > 0) {
        commitMessages(prev => insertMessageBatchByTs(prev, following))
      }
      clearStreamItems?.()
      promotedRef.current = keepTurnOpen ? false : (assistantMessageId || true)
      return
    }
    // A steer can cut over before the assistant emitted any real output — the
    // only buffered item is an empty/whitespace token. Sealing it would leave a
    // stray empty assistant bubble before the steered user row (the card-166
    // orphaned fragment). Drop the empty pre-steer segment: keep the turn open
    // (the live items already cleared below) so the post-steer continuation
    // becomes the turn's first assistant message, in the right place. A single
    // REAL token ("I ") is renderable and still seals — we only skip when there
    // is nothing worth keeping.
    if (keepTurnOpen && !streamItemsHaveRenderableContent(items)) {
      // Even an empty assistant segment has a real owner-message boundary.
      // Commit that row here, not in a second render after stream retirement.
      if (following.length > 0) {
        commitMessages(prev => insertMessageBatchByTs(prev, following))
      }
      clearStreamItems?.()
      return
    }
    promotedRef.current = assistantMessageId || true

    // Supply the historical bridge candidate as a fallback only. The promotion
    // helper uses assistantMessageId first and refuses this ts if a different
    // explicit id or a later visible turn proves it stale.
    const bridgeIdx = bridgeHook.findBridgeIndex(messagesRef.current)
    const trailingIdx = bridgeIdx >= 0 ? -1 : findTrailingAssistantPartialIndex(messagesRef.current)
    const bridgeTs = bridgeIdx >= 0
      ? messagesRef.current[bridgeIdx]?.ts
      : (trailingIdx >= 0 && assistantStreamCoversMessage(messagesRef.current[trailingIdx], items)
          ? messagesRef.current[trailingIdx]?.ts
          : null)
    bridgeHook.markBridged()
    // Promotion ends this active row. A queued/steered continuation must seed
    // its own anchor instead of inheriting a bridged DB key.
    activeAssistantDataKeyRef.current = null
    // commitMessages publishes through the query cache synchronously. Mark the
    // exact painted array before that publish so a render in the narrow
    // publish→clear gap cannot show both the durable row and its retired live
    // surface. This deliberately records streamItems (painted state), not
    // latestItemsRef (which may already contain a newer buffered frame).
    commitAssistantPromotion({
      retiredItemsRef: retiredAssistantItemsRef,
      paintedItems: streamItems,
      promotedItems: items,
      assistantMessageId,
      bridgeTs,
      runEndedTs,
      followingMessages: following,
      commitMessages,
    })
    if (!keepTurnOpen && runEndedTs != null && assistantMessageId) {
      finishedReplyHandoffRef.current = beginFinishedReplyHandoff(
        assistantMessageId, messagesRef.current, runtimeSnapshotRef.current?.runId,
      )
    }
    // force=true sets the view even for an unchanged list. In the BRIDGE merge path
    // the new (catch-up) blocks may be structurally identical to the
    // kept DB-partial blocks (backend's throttled save was recent +
    // catch-up replayed the same events). Without force, setMessages
    // is skipped, local state lags the cache, and the UI keeps
    // rendering the stale version — the partial only "appears" on
    // remount via the cache. Force is correct here because promote
    // is a state-machine commit, not a redundant background refetch.

    // Wipe the live streamItems now that they live in `messages`. The
    // conditional live `<li>` (rendered at the bottom of the list
    // when `sending && streamItems.length > 0`) would otherwise
    // double-render the just-promoted assistant message during the
    // ~150ms gap between this promote and the next reconnect that
    // would otherwise clear streamItems — the user sees a duplicate
    // flash on every queued-continuation turn.
    clearStreamItems?.()
    if (keepTurnOpen) {
      // Steering is a semantic boundary INSIDE the still-running turn. The
      // pre-steer assistant segment has just been sealed, but the post-steer
      // continuation must still be promotable on the eventual `done` event.
      promotedRef.current = false
    }
  }

  // Text changes through input, restores, voice, send cleanup, and
  // authoritative foreground reconciliation. Reconcile after every committed
  // value — including the empty value — so no programmatic clear can retain a
  // previous multi-line inline height. Hidden retained panes have no useful
  // scrollHeight; they reconcile when `hidden` flips back to false.
  useLayoutEffect(() => {
    const el = inputRef.current
    if (el && !hidden) reconcileComposerTextarea(el, input)
  }, [chatId, hidden, input])

  // Composer room depends on the pane and visual viewport, not footer
  // geometry. The scroll controller observes the actual footer and scroll
  // viewport so transcript clearance and anchoring share one owner.
  useEffect(() => {
    const reconcileForegroundGeometry = () => {
      // Chromium can restore form/layout state independently when a document
      // returns from background or the back-forward cache. Reconcile the
      // textarea before publishing the restored room.
      reconcileComposerTextarea(inputRef.current, inputValueRef.current)
      publishComposerRoom()
    }
    const onVisible = () => {
      if (document.visibilityState === 'visible') reconcileForegroundGeometry()
    }

    publishComposerRoom()
    // A workspace split can resize this pane while the window stands still.
    const paneRo = typeof ResizeObserver !== 'undefined'
      ? new ResizeObserver(publishComposerRoom)
      : null
    if (chatRef.current) paneRo?.observe(chatRef.current)
    window.addEventListener('resize', publishComposerRoom)
    window.addEventListener('pageshow', reconcileForegroundGeometry)
    window.visualViewport?.addEventListener('resize', publishComposerRoom)
    document.addEventListener('visibilitychange', onVisible)

    return () => {
      paneRo?.disconnect()
      window.removeEventListener('resize', publishComposerRoom)
      window.removeEventListener('pageshow', reconcileForegroundGeometry)
      window.visualViewport?.removeEventListener('resize', publishComposerRoom)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [publishComposerRoom])

  useEffect(() => {
    const latest = buildPhases[buildPhases.length - 1]
    if (!latest) {
      lastAnnouncedPhaseRef.current = null
      setBuildPhaseStatus('')
      return
    }
    // Announce a phase once, keyed on its ts — an aria-live re-fire on every
    // rail change (e.g. an unrelated re-render) would re-read the same phrase.
    if (lastAnnouncedPhaseRef.current === latest.ts) return
    lastAnnouncedPhaseRef.current = latest.ts
    setBuildPhaseStatus(latestBuildPhaseAnnouncement(buildPhases))
  }, [buildPhases])

  // Fetch messages and connect to an in-progress stream if the agent is running.
  useEffect(() => {
    // A hidden retained pane is not an active runtime. Returning to visibility
    // changes this dependency and re-runs the version + stream handshake
    // without losing the pane's DOM identity.
    if (hidden || provisionalNewChat) return
    const recovery = activationRecoveryRef.current
    if (recovery.chatId !== String(activationIdentity)) {
      if (recovery.timer) clearTimeout(recovery.timer)
      activationRecoveryRef.current = {
        chatId: String(activationIdentity), attempts: 0, timer: null,
      }
      offlineLatestFallbackRef.current = null
    }
    setActivationPhase('pending')
    let cancelled = false
    const initialLoadController = new AbortController()
    const queryKey = chatMessagesQueryKey(chatId)
    const activationCache = queryClient.getQueryData(queryKey)
    // Policy state lives in the retained ChatView. Rebind it synchronously to
    // this chat's cache (or ordinary absence) before any early surface can
    // paint, so a failed cold read cannot expose the previous chat's provider.
    setChatInfo(activationCache?.chatInfo ?? null)
    const savedAnchorKey = handoffMode ? handoffAnchorKey : savedReadingAnchorKey(chatId)
    const searchAnchorKey = decisionAnchorKey || searchReveal?.anchorKey || null
    // A search selection is a deliberate one-shot navigation, so it wins over
    // the stored reader coordinate for this activation. It never remaps or
    // retires that saved position.
    const activationAnchorKey = searchAnchorKey || savedAnchorKey
    const searchActivation = !!searchAnchorKey
    const anchorMatchIn = (snapshot) => {
      if (!activationAnchorKey || !Array.isArray(snapshot?.messages)) return null
      const baseOffset = Number.isInteger(snapshot.offset) ? snapshot.offset : 0
      const localIndex = snapshot.messages.findIndex((message, index) => (
        messageMatchesKey(message, baseOffset + index, activationAnchorKey)
      ))
      if (localIndex < 0) return null
      const messageIndex = baseOffset + localIndex
      return {
        canonicalKey: messageKey(snapshot.messages[localIndex], messageIndex),
        localIndex,
      }
    }
    const remapAnchorMatch = (match) => {
      if (!searchActivation && !handoffMode && match?.canonicalKey && match.canonicalKey !== savedAnchorKey) {
        remapSavedReadingAnchor(chatId, savedAnchorKey, match.canonicalKey)
      }
    }
    const activationAnchorMatch = anchorMatchIn(activationCache)
    const cacheCoversSavedAnchor = !activationAnchorKey || !!activationAnchorMatch
    const activationCacheEntryState = chatCacheEntryState(
      activationCache,
      activationAnchorKey,
      !searchActivation && savedCoordinateHasNestedPart,
    )
    // Only a classifier-approved complete window may satisfy the lightweight
    // runtime reuse or offline fallback. `validating` still needs the scroll
    // owner to prove its nested anchor; `missing` is never a transcript.
    const activationCacheReusable = (
      activationCacheEntryState === 'paintable'
      || activationCacheEntryState === 'stream-catchup'
    )
    const activationLatestCacheState = chatCacheEntryState(activationCache)
    // A retry after an unreachable server keeps the readable offline frame
    // the failed activation opened; its settled entry phase stays as it is. So
    // does a view returning from hidden with the reader's row still in place.
    const returnedFrameShown = returnedFrameRef.current === String(activationIdentity)
    const keepsOfflineFrame = activationKeepsOfflineFrame({
      offlineFrameShown: returnedFrameShown
        || offlineLatestFallbackRef.current === String(activationIdentity),
      searchActivation,
      cacheState: activationCacheEntryState,
      latestCacheState: activationLatestCacheState,
    })
    // What this activation shows while it reads. Runtime reuse and the
    // fallback below keep the stricter classifier state.
    const keepsReturnedRows = keepsOfflineFrame && returnedFrameShown
    const activationShownCacheState = keepsOfflineFrame
      ? activationLatestCacheState
      : activationCacheEntryState
    remapAnchorMatch(activationAnchorMatch)
    // The entry gate below opens on this cache, so the view must show this
    // cache. A fresh mount was seeded from it; a retained copy returning from
    // hidden (Standard after a Builder switch) still holds its own older rows,
    // and restoring against them dropped a just-sent message's saved place
    // onto the old tail. Same list: no render.
    if (activationShownCacheState !== 'missing' && !keepsReturnedRows
        && Array.isArray(activationCache?.messages)) {
      applyMessagesToView(
        activationCache.messages,
        Number.isInteger(activationCache.offset) ? activationCache.offset : 0,
      )
      // Whether newer rows are unloaded belongs to the same window: restore
      // reads it (no latest-turn reservation while detached).
      setHasUnloadedNewer(hasUnloadedNewerMessages(activationCache))
    }
    chatIdStaleRef.current = false
    setLoadError(false)
    setLoading(activationShownCacheState === 'missing')
    const activationEntryPhase = cacheEntryPhase(activationCacheEntryState)
    setInitialEntryPhase(current => (
      // Mount-time layout validation can finish before this passive activation
      // effect runs. Do not re-close a cache gate the scroll owner just proved.
      keepsOfflineFrame || (activationEntryPhase === 'cache-validating' && current === 'cached')
        ? current
        : activationEntryPhase
    ))
    const gen = fetchGenRef.current
    const activationFailedAttempt = failedSendAttemptRef.current
    const requestJson = async (path, label) => {
      const response = await apiFetch(path, {
        timeoutMs: CHAT_FETCH_TIMEOUT_MS,
        signal: initialLoadController.signal,
      })
      if (response.status === 404) throw new Error('CHAT_NOT_FOUND')
      if (!response.ok) throw new Error(`${label}_${response.status}`)
      return response.json()
    }

    const settleSupersededActivation = () => {
      // A fresh send or Stop has advanced the local generation and now owns
      // the mounted transcript. The stale activation must not apply its
      // server snapshot, but it still owns the entry gate it opened above.
      // Retire that gate so the newer local owner can become paintable.
      setInitialEntryPhase('ready')
      setLoading(false)
      setActivationRetrying(false)
      setActivationPhase('ready')
    }

    const settleRuntime = (runtime, visibleMessages, authoritativeMessages) => {
      const transition = inspectRuntimeSnapshot(runtime)
      if (!transition.adopt) {
        throw new Error('CHAT_RUNTIME_OUT_OF_ORDER')
      }
      commitRuntimeSnapshot(transition)
      returnedFrameRef.current = null
      if (offlineLatestFallbackRef.current === String(activationIdentity)) {
        // The server answered: restore the saved position the offline frame
        // could not show, as an ordinary entry would. A search or decision
        // reveal owns this navigation to its own row, so it clears the offline
        // episode without yanking the reader back to the saved position.
        offlineLatestFallbackRef.current = null
        if (!searchActivation) reenterSavedLocation()
      }
      activationRecoveryRef.current.attempts = 0
      const running = !!runtime.running
      setRecoveryRunId(runtime.recovery_run_id || null)
      const attachesToStream = shouldAttachRunningStream({
        running,
        pendingQuestionId: runtime.pending_question_id,
      })
      setServerRunningLocalState(running)
      setActiveAssistantMessageId(
        runtime.active_assistant_message_id || null,
      )
      setGoalPresentationLocalState(goalPresentationFromRuntime(runtime))
      hadMessagesRef.current = visibleMessages.length > 0
      if (applyOwnerProjection(runtime)) setLiveQuestionId(runtime.pending_question_id || null)
      setArmedWaits(Array.isArray(runtime.waits) ? runtime.waits : [])
      setServerHandoff(runtime.handoff || null)
      setBackgroundHelpers(normalizeBackgroundHelpers(runtime.background_helpers))
      setBridgeMountInputs({
        // A detached window's last row is not the live tail, so it can never
        // be the mount-time partial this legacy bridge would extend.
        runningAtMount: running && !hasUnloadedNewerRef.current,
        lastMsgAtMount: visibleMessages.length > 0
          ? visibleMessages[visibleMessages.length - 1]
          : null,
      })
      // Runtime truth is enough to present the canonical transcript and its
      // stable in-progress assistant surface. Subscribe-time replay reconciles
      // into that same row after presentation instead of holding the outgoing
      // chat—and its stale reading cues—through the transport catch-up.
      setInitialEntryPhase(settledEntryPhase({
        attachesToStream,
        detached: hasUnloadedNewerRef.current,
      }))
      setLoading(false)
      setActivationRetrying(false)
      setActivationPhase('ready')
      // Activation can follow an offline/restart replay whose delivery receipt
      // was missed while this pane was hidden. The validated detail/cache
      // transcript, not just an empty runtime queue, owns that cid's handoff.
      pendingQueue.hydrateFromTranscript(
        runtime.pending_messages || [], authoritativeMessages, runtime.pending_revision,
      )
      retireUnownedRuntimeStream({
        running,
        pendingQuestionId: runtime.pending_question_id,
      })
      if (running) {
        setSending(true)
        if (attachesToStream) {
          connectToStream(false)
        }
      } else {
        setSending(false)
        sendingRef.current = false
        // A settled activation retires the Shell streaming marker this view
        // (or a previous mount) published for a run whose finish event was
        // missed. The list must never stay purple behind settled runtime.
        if (shouldRetireSettledRunMarker({
          runtimeRunning: running,
          pendingCount: (runtime.pending_messages || []).length,
          pendingQuestionId: runtime.pending_question_id,
          streamStillActive: isStreamingRef.current,
          stopInFlight: handlingStopRef.current,
          localStartInFlight: (
            localStartRequestRef.current?.chatId === String(chatId)
          ),
        })) onRuntimeSettledIdle?.()
      }
    }

    const loadActivation = async () => {
      let runtime = null
      let detailCache = null
      let reused = false
      let anchorRetired = false

      if (activationCacheReusable && typeof activationCache?.updated_at === 'string') {
        runtime = await requestJson(
          `${chatPath(chatId)}/runtime`,
          'CHAT_RUNTIME_FAILED',
        )
        // A terminal background refresh can win while this tiny runtime read is
        // in flight. Re-read the cache before accepting reuse so an older
        // captured object can never overwrite the fresher publication.
        const latestCache = queryClient.getQueryData(queryKey)
        const latestAnchorMatch = anchorMatchIn(latestCache)
        const latestCoversSavedAnchor = !activationAnchorKey || !!latestAnchorMatch
        const latestCacheEntryState = chatCacheEntryState(
          latestCache,
          activationAnchorKey,
          !searchActivation && savedCoordinateHasNestedPart,
        )
        remapAnchorMatch(latestAnchorMatch)
        if (
          latestCoversSavedAnchor
          && latestCacheEntryState === activationCacheEntryState
          && chatSnapshotMatchesRuntime(latestCache, runtime)
        ) {
          detailCache = latestCache
          reused = true
        }
      }
      if (!reused) {
        const anchorParam = activationAnchorKey
          ? `&anchor=${encodeURIComponent(activationAnchorKey)}`
          : ''
        runtime = await requestJson(
          `${chatPath(chatId)}?limit=20&compact=1${anchorParam}`,
          'CHAT_LOAD_FAILED',
        )
        const runtimeAnchorMatch = anchorMatchIn(runtime)
        if (!cancelled && fetchGenRef.current === gen
            && !searchActivation && handoffAnchorKey && !runtimeAnchorMatch) {
          // A transient handoff can't be restored from this authoritative
          // window. Release it without retiring the durable reading position.
          onReadingHandoffDone?.(incomingHandoff)
        }
        if (activationAnchorKey && runtime.requested_anchor_found === true) {
          if (!runtimeAnchorMatch) {
            throw new Error('CHAT_READING_ANCHOR_NOT_FOUND')
          }
          remapAnchorMatch(runtimeAnchorMatch)
        } else if (activationAnchorKey && runtime.requested_anchor_found === false) {
          // Only the authoritative false + absent-row combination proves that
          // the durable coordinate is gone. A contradictory response is a
          // protocol error; retiring on it would destroy a valid location.
          if (runtimeAnchorMatch) {
            throw new Error('CHAT_READING_ANCHOR_NOT_FOUND')
          }
          if (!searchActivation) {
            if (!handoffMode) retireSavedReadingPosition(chatId)
            anchorRetired = true
          } else {
            retireMissingChatReveal(chatId, {
              decisionRevealId: decisionAnchorKey ? decisionRevealId : null,
              searchRevealId: searchReveal?.id,
            })
          }
        } else {
          // Rolling servers may omit the coverage bit. A row that is present
          // can still be canonicalized safely; absence without the bit cannot.
          remapAnchorMatch(runtimeAnchorMatch)
        }
        detailCache = chatDetailCacheValue(runtime)
      }

      if (cancelled) return
      if (fetchGenRef.current !== gen) {
        settleSupersededActivation()
        return
      }
      const msgs = detailCache.messages
      const detached = hasUnloadedNewerMessages(detailCache)
      setHasUnloadedNewer(detached)
      // A detached window ends before the latest rows, where a delivered send
      // would be: it cannot prove one missing. Attaching checks again.
      await reconcileFailedSendOutbox({
        visibleMessages: msgs,
        pendingMessages: runtime.pending_messages || [],
        authoritative: !detached,
        expectedAttempt: activationFailedAttempt,
        expectedFetchGeneration: gen,
      })
      if (cancelled || fetchGenRef.current !== gen) return

      if (reused) {
        // One narrow cache publication updates queue/liveness only. Reconcile
        // the mounted hidden owner from the newest version-matched cache object
        // before readiness so a concurrent terminal refresh wins this race.
        const runtimeGoal = goalPresentationFromRuntime(runtime)
        updateChatRuntimeCache(queryClient, queryKey, {
          running: !!runtime.running,
          runId: runtime.run_id || null,
          runStatus: runtime.run_status || null,
          runtimeRevision: runtime.runtime_revision,
          recoveryRunId: runtime.recovery_run_id || null,
          handoff: runtime.handoff || null,
          activeAssistantMessageId:
            runtime.active_assistant_message_id || null,
          goal: runtimeGoal,
          pending_messages: runtime.pending_messages || [],
          pending_revision: runtime.pending_revision,
          pending_question_id: runtime.pending_question_id || null,
          owner_requests: ownerRequestsOf(runtime),
          owner_block_run_id: runtime.owner_block_run_id ?? null,
          owner_requests_version: runtime.owner_requests_version,
          owner_requests_hidden: Boolean(runtime.pending_question_id),
          waits: runtime.waits || [],
          background_helpers: normalizeBackgroundHelpers(
            runtime.background_helpers,
          ),
        })
        applyMessagesToView(msgs, detailCache.offset)
        settleRuntime(runtime, msgs, msgs)
        return
      }

      // Snapshot provider/model settings before checking for optimistic local
      // rows. Runtime config belongs to this server response even when the
      // mounted transcript is temporarily ahead of it.
      setChatInfo(detailCache.chatInfo)
      // A cold transcript can take several paint frames to prepare. Once the
      // authoritative detail/runtime response has arrived, expose the local
      // draft surface rather than holding the outgoing chat throughout that
      // work. Sending and row-backed controls stay gated by
      // `activationSettled`, so this early surface cannot act on stale data.
      if (activationCacheEntryState === 'missing' && !activationAnchorKey) {
        setActivationPhase('cold')
      }
      if (!anchorRetired && serverSnapshotBehindLocal(msgs, messagesRef.current)) {
        // The mounted window stays: its optimistic rows sit at the real tail.
        setHasUnloadedNewer(false)
        const runtimeGoal = goalPresentationFromRuntime(runtime)
        queryClient.setQueryData(queryKey, existing => {
          const handoffWindow = optimisticHandoffWindow(
            existing,
            messagesRef.current,
            offsetRef.current,
          )
          return retainNewerOwnerEnvelope(existing, {
            ...detailCache,
            // The local suffix is not proven by this server version. Preserve
            // the latest cache/mounted owner for the optimistic handoff but
            // make the next activation take the authoritative detail path.
            updated_at: null,
            goal: runtimeGoal,
            ...handoffWindow,
          })
        })
        settleRuntime(runtime, messagesRef.current, msgs)
        return
      }

      // Keep an already-loaded older prefix while replacing its overlapping
      // recent page. Publish the complete detail snapshot once, then update the
      // mounted view without a second query-cache notification.
      const refreshed = anchorRetired
        ? {
            messages: msgs,
            offset: detailCache.offset,
          }
        : mergeRecentMessagesIntoLoadedWindow({
            loadedMessages: messagesRef.current,
            loadedOffset: offsetRef.current,
            recentMessages: msgs,
            recentOffset: runtime.offset || 0,
          })
      const runtimeGoal = goalPresentationFromRuntime(runtime)
      queryClient.setQueryData(queryKey, existing => retainNewerOwnerEnvelope(existing, {
        ...detailCache,
        goal: runtimeGoal,
        messages: refreshed.messages,
        offset: refreshed.offset,
      }))

      // A freshly created chat has no transcript work to prepare. Settle this
      // tiny activation immediately so the canonical composer finishes its
      // allocation state without competing with unrelated continuous updates.
      // Populated returns keep the interruptible paths below because they can
      // own real reflow.
      if (refreshed.messages.length === 0) {
        applyMessagesToView([], refreshed.offset)
        settleRuntime(runtime, [], msgs)
        return
      }

      // A return with a complete local window is a warm restoration even when
      // the version changed while away. Apply the authoritative replacement and
      // readiness in the SAME React batch (the transition callback runs
      // synchronously); the cold prefix scheduler must never turn a warm return
      // into a delayed all-at-once burst.
      //
      // SWITCH-PERF: defer this apply the same way the cold path below does.
      // startTransition marks only the render non-urgent, so the heavy transcript
      // reflow lands OFF the discrete switch tap instead of blocking it (the
      // ~90ms on-device reflow). This keeps switching responsive at the layer that
      // owns the transcript, without deferring the shell's nav dispatch — which
      // raced chat bootstrap/materialization and double-created starter chats.
      // Nested-coordinate validation does not make a complete mounted window
      // cold. Slicing its replacement would destroy retained expanded details
      // and clamp the reader through each prefix. Runtime reuse/fallback still
      // requires the stronger activationCacheReusable proof above.
      if (activationShownCacheState !== 'missing' && !anchorRetired) {
        startTransition(() => {
          applyMessagesToView(refreshed.messages, refreshed.offset)
          settleRuntime(runtime, refreshed.messages, msgs)
        })
        return
      }

      const renderFrames = coldTranscriptRenderFrames(refreshed.messages)
      if (renderFrames.length === 1) {
        // An ordinary cold transcript stays one interruptible commit. Readiness
        // remains in the SAME transition, so the shell cannot reveal a partial
        // transcript; cached activations above remain immediate.
        startTransition(() => {
          applyMessagesToView(refreshed.messages, refreshed.offset)
          settleRuntime(runtime, refreshed.messages, msgs)
        })
        return
      }

      // A single agentic turn can contain hundreds of interleaved worklog,
      // activity, and report blocks. React cannot interrupt one DOM commit, so
      // prepare that hidden destination in prefix-complete frame-sized slices.
      // Each await yields a real paint opportunity to the outgoing chat and
      // drawer. Every commit also pays a fixed cost (the whole view renders),
      // so while commits stay under ~48ms each one skips twice as many planned
      // frames as the last. Only the final authoritative frame settles
      // loading/readiness, preserving the existing hide-then-reveal contract.
      setInitialEntryPhase('preparing')
      const lastFrame = renderFrames.length - 1
      let stride = 1
      for (let frameIndex = 0; ; frameIndex = Math.min(lastFrame, frameIndex + stride)) {
        await yieldToMainThread()
        if (cancelled) return
        if (fetchGenRef.current !== gen) {
          settleSupersededActivation()
          return
        }
        // React may batch state updates across async task yields and discard
        // every intermediate prefix. Commit each hidden slice explicitly; the
        // flush is scoped to this cold, off-screen preparation path only.
        const commitStartedAt = performance.now()
        flushSync(() => applyMessagesToView(
          renderFrames[frameIndex], refreshed.offset,
        ))
        if (frameIndex === lastFrame) break
        if (performance.now() - commitStartedAt < 48) stride *= 2
      }
      settleRuntime(runtime, refreshed.messages, msgs)
    }

    loadActivation()
      .catch((err) => {
        if (cancelled) return
        if (fetchGenRef.current !== gen) {
          settleSupersededActivation()
          return
        }
        // Offline degradation may use a complete cached restoration window,
        // but never a truncated one that cannot resolve the saved address
        // while the server could answer. When it cannot be reached at all (a
        // restart), the cached latest messages open read-only instead; the
        // saved reading position is kept, unresolved, and restored after the
        // next successful read. A search or decision reveal still waits.
        const latestCacheReadableOffline = opensOfflineLatestFrame({
          error: err, searchActivation, latestCacheState: activationLatestCacheState,
        })
        const cacheIsSafeFallback = (
          (activationCacheReusable && cacheCoversSavedAnchor) || latestCacheReadableOffline
        )
          && err?.message !== 'CHAT_READING_ANCHOR_NOT_FOUND'
          && err?.message !== 'CHAT_NOT_FOUND'
        if (incomingHandoff && !cacheCoversSavedAnchor) onReadingHandoffDone?.(incomingHandoff)
        if (cacheIsSafeFallback) {
          if (!(activationCacheReusable && cacheCoversSavedAnchor)) {
            offlineLatestFallbackRef.current = String(activationIdentity)
          }
          if (!keepsReturnedRows) applyMessagesToView(activationCache.messages, activationCache.offset)
        } else {
          // The mounted state was seeded from cache before validation. Clear an
          // incomplete or server-rejected window before making the error state
          // paintable; otherwise those old rows would leak through this branch.
          applyMessagesToView([], 0)
          // Nothing is shown, so a live stream from before (a retry keeps the
          // transport wanting to reconnect) must not reappear on its own.
          disconnect({ clearStreaming: true })
        }
        const retry = activationRetryDelay(
          err, activationRecoveryRef.current.attempts, CHAT_FETCH_TIMEOUT_MS,
        )
        setInitialEntryPhase('ready')
        // An empty chat keeps loading while a quiet retry is scheduled.
        setLoadError(!cacheIsSafeFallback && retry == null)
        setLoading(!cacheIsSafeFallback && retry != null)
        setActivationRetrying(!cacheIsSafeFallback && retry != null)
        // A cache fallback preserves readable history, but the failed runtime
        // read did not prove that this chat may accept a new turn.
        setActivationPhase('error')
        // The recovery edge retries a visible failed activation at once. A
        // failure before delivery is confirmed (the startup window) must make
        // the next ready verdict such an edge rather than wait for quiet retries.
        requireDeliveryReady()
        if (retry != null) {
          activationRecoveryRef.current.attempts += 1
          activationRecoveryRef.current.timer = setTimeout(retryActivation, retry)
        }
        void reconcileFailedSendOutbox({
          visibleMessages: cacheIsSafeFallback
            ? activationCache.messages
            : [],
          pendingMessages: pendingQueue.pendingMessagesRef.current,
          authoritative: false,
          expectedAttempt: activationFailedAttempt,
          expectedFetchGeneration: gen,
        })
        // A confirmed 404 means this chat is gone (deleted out-of-band, or an
        // off-list chat the restore probe had memoized as existing). Tell the
        // shell so it demotes to a live chat instead of stranding the user on a
        // dead chat's error screen. Network/other failures stay retryable.
        if (err && err.message === 'CHAT_NOT_FOUND') onChatMissing?.(chatId)
      })

    return () => {
      try {
        // (Scroll mode persistence has moved to useScrollMode's own
        // cleanup — runs on chatId change, before this effect's
        // cleanup, so modeRef is captured for the chat we're leaving.)
      } catch {}
      cancelled = true
      if (activationRecoveryRef.current.timer) {
        clearTimeout(activationRecoveryRef.current.timer)
        activationRecoveryRef.current.timer = null
      }
      initialLoadController.abort()
      chatIdStaleRef.current = true
      disconnect()
    }
  }, [
    chatId,
    applyOwnerProjection,
    activationIdentity,
    hidden,
    loadNonce,
    provisionalNewChat,
    searchReveal?.anchorKey,
    searchReveal?.id,
    decisionAnchorKey,
    decisionRevealId,
    commitRuntimeSnapshot,
    inspectRuntimeSnapshot,
    onRuntimeSettledIdle,
    pendingQueue.hydrateFromTranscript,
    reconcileFailedSendOutbox,
    retireUnownedRuntimeStream,
    reenterSavedLocation,
    retryActivation,
    setActiveAssistantMessageId,
    setGoalPresentationLocalState,
    setChatInfo,
    setActivationPhase,
    // The mode handoff is read at activation only. Releasing it must not
    // start a second load, so its values stay out of this list.
  ])


  // Paginate older messages. Once the response arrives, capture the reader's
  // exact visible message (including a nested content part), prepend the rows,
  // and restore that coordinate in the same task before paint. Capturing at
  // request start would be stale whenever touch momentum continues in flight.
  function cancelOlderPage() {
    cancelOlderPageWork({
      pageRef: olderPageRef,
      loadingRef: loadingOlder,
      followupRafRef: paginationFollowupRafRef,
      retryRef: olderHistoryRetryRef,
    })
  }

  function loadOlderMessages({ readerDriven = false } = {}) {
    const el = scrollRef.current
    const before = offsetRef.current
    // A pending quiet retry owns the next attempt, so a failing page cannot
    // turn scroll or resize events into a request storm.
    if (olderHistoryRetryRef.current.timer) return
    if (!el || loading || before <= 0 || !historyPageMayStart({
      loadingOlder: loadingOlder.current,
      loadingNewer: loadingNewer.current,
      loadingLatest: loadingLatestRef.current,
    })) return
    loadingOlder.current = true
    const page = { frame: 0, cancelled: false, committed: false }
    olderPageRef.current = page
    const paginationLifecycle = paginationLifecycleRef.current
    const requestIsCurrent = () => olderPageIsCurrent({
      page, pageRef: olderPageRef,
      lifecycle: paginationLifecycle,
      lifecycleRef: paginationLifecycleRef,
      chatStale: chatIdStaleRef.current,
    })
    // A page's rows belong directly above the window they were asked for. A
    // refresh (or a reopened chat's own read) can replace that window while
    // the answer is on its way, or between two batches; the rest of the page
    // would then repeat rows the new window already holds. Drop it and ask
    // again from where the window starts now.
    let windowStart = before
    const windowMoved = () => {
      if (offsetRef.current === windowStart) return false
      olderPageRef.current = null
      loadingOlder.current = false
      loadHistoryFollowup('older', { readerDriven })
      return true
    }
    const paginationRequest = capturePaginationRequest()
    // We deliberately do NOT save the pre-pagination mode to restore later.
    // The user paginated — their intent is now to read older content.
    // If the previous mode was FOLLOW_BOTTOM and we restored it,
    // the next layout event (e.g., a streaming token) would yank
    // them to the bottom, undoing the pagination. Pagination leaves
    // them at the new anchor; the next gesture (or send) writes a
    // fresh mode.
    const failPage = error => {
      if (!requestIsCurrent()) return
      olderPageRef.current = null
      loadingOlder.current = false
      if (page.committed) {
        console.error('Older history render stopped after a partial page', error)
      } else {
        // No retry control: ask again quietly, with backoff, while the reader
        // still waits at the top for this page.
        const retry = olderHistoryRetryRef.current
        retry.timer = setTimeout(() => {
          retry.timer = 0
          const scrollEl = scrollRef.current
          if (paginationLifecycleRef.current === paginationLifecycle
              && !chatIdStaleRef.current
              && scrollEl
              && olderHistoryShouldLoad(scrollEl, { userDriven: true })) {
            loadOlderMessages({ readerDriven })
          }
        }, olderHistoryRetryDelayMs(retry.attempts))
        retry.attempts += 1
      }
      loadHistoryFollowup('older', { failed: true, readerDriven })
    }
    apiFetch(
      `${chatPath(chatId)}?limit=20&before=${before}&compact=1`,
      { timeoutMs: CHAT_FETCH_TIMEOUT_MS },
    )
      .then(r => jsonOrThrow(r, 'Earlier messages failed to load'))
      .then(data => {
        if (!requestIsCurrent()) return
        olderHistoryRetryRef.current.attempts = 0
        if (windowMoved()) return
        const older = data.messages || []
        for (const msg of older) {
          if (msg.blocks) {
            for (const blk of msg.blocks) {
              if (blk.type === 'tool' && blk.status === 'running') {
                blk.status = 'done'
              }
            }
          }
        }
        const nextOffset = data.offset || 0
        const batches = olderHistoryBatches(older, messagesRef.current, nextOffset)
        let batchIndex = 0
        const finishPage = () => {
          // Keep the guard through the scroll event caused by the last exact
          // compensation, then allow the existing bounded page follow-up.
          paginationFollowupRafRef.current = requestAnimationFrame(() => {
            paginationFollowupRafRef.current = 0
            if (!requestIsCurrent()) return
            olderPageRef.current = null
            loadingOlder.current = false
            // An unchanged cursor would only fetch this page again.
            loadHistoryFollowup('older', {
              readerDriven,
              olderMore: nextOffset < before,
            })
          })
        }
        if (!batches.length) {
          // An empty successful page still advances the authoritative window
          // offset (often to zero). No DOM was inserted, so no anchor repair
          // is needed, but leaving the old offset would re-request this page.
          commitMessages(prev => prev, nextOffset)
          finishPage()
          return
        }
        const renderNext = () => {
          if (!requestIsCurrent() || windowMoved()) return
          const batch = batches[batchIndex++]
          if (!batch) { finishPage(); return }
          // Capture NOW, for each batch: momentum can move between paints.
          // Preserve the exact nested reading anchor in the same pre-paint
          // transaction as each prepend, never a stale request-start position.
          const anchor = preparePaginationPrepend(paginationRequest)
          flushSync(() => {
            commitMessages(prev => [...batch.rows, ...prev], batch.offset)
            windowStart = batch.offset
            page.committed = true
          })
          restorePaginationPrepend(anchor)
          if (batchIndex === batches.length) { finishPage(); return }
          // One frame is allowed to paint before the next synchronous batch.
          page.frame = requestAnimationFrame(() => {
            page.frame = requestAnimationFrame(() => {
              page.frame = 0
              try { renderNext() } catch (error) { failPage(error) }
            })
          })
        }
        renderNext()
      })
      .catch(failPage)
  }

  // The two directions never load at once, so a page the opposite edge asked
  // for while one was in flight was skipped; request whatever
  // historyFollowupDirection says is due once that page lets go of the guard.
  // `olderMore` is false after a page that brought nothing older.
  function loadHistoryFollowup(released, {
    failed = false,
    readerDriven = false,
    olderMore = true,
  } = {}) {
    const scrollEl = scrollRef.current
    if (!scrollEl) return
    const next = historyFollowupDirection({
      released,
      failed,
      olderDue: olderMore && offsetRef.current > 0
        && olderHistoryShouldLoad(scrollEl, { userDriven: readerDriven }),
      newerDue: hasUnloadedNewerRef.current
        && newerHistoryShouldLoad(scrollEl, { userDriven: readerDriven }),
    })
    if (next === 'older') loadOlderMessages({ readerDriven })
    else if (next === 'newer') loadNewerMessages({ readerDriven })
  }

  // Jump-to-latest visibility (contract R5a): a pure geometry READ — it never
  // writes scrollTop, so it lives outside the scroll controller's ownership
  // gates. Recomputed from every scroll event and from the transcript
  // ResizeObserver below: a stream growing beneath a held ANCHOR_AT emits no
  // scroll event, but it does resize the list. The guarded setState keeps
  // recomputes render-free until the boolean actually flips.
  const [awayFromLatest, setAwayFromLatest] = useState(false)
  const updateJumpToLatest = useCallback(() => {
    const el = scrollRef.current
    const away = !!el && !isNearPhysicalBottom(el, followStickBand())
    setAwayFromLatest(prev => (prev === away ? prev : away))
  }, [])

  function handleScroll() {
    updateJumpToLatest()
    const el = scrollRef.current
    if (!el || loadingOlder.current || loading) return
    // Programmatic scrolls can land near the top, so the shared gesture window
    // still owns intent. Prefetch before the loaded-page boundary can become a
    // visible interruption instead of waiting for the absolute top.
    const userDriven = performance.now() < gestureWindowUntilRef.current
    if (offset > 0 && olderHistoryShouldLoad(el, { userDriven })) {
      loadOlderMessages({ readerDriven: userDriven })
    }
    if (hasUnloadedNewerRef.current && newerHistoryShouldLoad(el, { userDriven })) {
      loadNewerMessages({ readerDriven: userDriven })
    }
  }

  // Page a window detached from the latest message (a bounded reopen at a
  // saved reading spot) toward that message with the `after` cursor. Rows are
  // appended below the reader, so unlike older pages no viewport compensation
  // is needed: the reader's ANCHOR_AT holds (useScrollMode never follows the
  // bottom of a detached window). The page that reaches `total` turns the
  // window into the ordinary attached one and resumes deferred live work.
  function loadNewerMessages({ readerDriven = false } = {}) {
    const el = scrollRef.current
    // A pending quiet retry owns the next attempt (see loadOlderMessages).
    if (newerHistoryRetryRef.current.timer) return
    // Activation marks the window detached just before it mounts the
    // window; only its settled rows may name the forward cursor.
    if (!el || !hasUnloadedNewerRef.current || !activationSettledRef.current
        || loading || !historyPageMayStart({
          loadingOlder: loadingOlder.current,
          loadingNewer: loadingNewer.current,
          loadingLatest: loadingLatestRef.current,
        })) return
    const after = offsetRef.current + messagesRef.current.length
    loadingNewer.current = true
    const page = { frame: 0, cancelled: false, committed: false }
    newerPageRef.current = page
    const paginationLifecycle = newerPaginationLifecycleRef.current
    const requestIsCurrent = () => olderPageIsCurrent({
      page, pageRef: newerPageRef,
      lifecycle: paginationLifecycle,
      lifecycleRef: newerPaginationLifecycleRef,
      chatStale: chatIdStaleRef.current,
    })
    const releasePage = () => {
      newerPageRef.current = null
      loadingNewer.current = false
    }
    const failPage = error => {
      if (!requestIsCurrent()) return
      releasePage()
      // Later pages read their cursor from the committed window, so a partial
      // page can never be duplicated; the next scroll continues from it.
      if (page.committed) {
        console.error('Newer history render stopped after a partial page', error)
      } else {
        const retry = newerHistoryRetryRef.current
        retry.timer = setTimeout(() => {
          retry.timer = 0
          const scrollEl = scrollRef.current
          if (newerPaginationLifecycleRef.current === paginationLifecycle
              && !chatIdStaleRef.current
              && scrollEl
              && newerHistoryShouldLoad(scrollEl, { userDriven: true })) {
            loadNewerMessages({ readerDriven })
          }
        }, olderHistoryRetryDelayMs(retry.attempts))
        retry.attempts += 1
      }
      loadHistoryFollowup('newer', { failed: true, readerDriven })
    }
    apiFetch(
      `${chatPath(chatId)}?limit=20&after=${after}&compact=1`,
      { timeoutMs: CHAT_FETCH_TIMEOUT_MS },
    )
      .then(r => jsonOrThrow(r, 'Later messages failed to load'))
      .then(data => {
        if (!requestIsCurrent()) return
        newerHistoryRetryRef.current.attempts = 0
        const outcome = newerPageOutcome({
          after,
          detached: hasUnloadedNewerRef.current,
          windowEnd: offsetRef.current + messagesRef.current.length,
          pageOffset: data.offset,
        })
        if (outcome !== 'extend') {
          releasePage()
          if (outcome === 'rewritten') void followLatestIncludingUnloaded()
          return
        }
        const newer = data.messages || []
        for (const msg of newer) {
          if (msg.blocks) {
            for (const blk of msg.blocks) {
              if (blk.type === 'tool' && blk.status === 'running') {
                blk.status = 'done'
              }
            }
          }
        }
        const batches = newerHistoryBatches(newer, messagesRef.current, offsetRef.current)
        const finishPage = () => {
          if (!hasUnloadedNewerRef.current) {
            // The window now reaches the latest message: it is as complete a
            // restoration window as an attached activation would publish.
            queryClient.setQueryData(chatMessagesQueryKey(chatId), existing => (
              existing ? { ...existing, total: data.total, restorationWindowComplete: true } : existing
            ))
            void resumeLatestAfterAttach({
              running: !!data.running,
              pendingQuestionId: data.pending_question_id || null,
            })
          }
          newerPageFollowupRafRef.current = requestAnimationFrame(() => {
            newerPageFollowupRafRef.current = 0
            if (!requestIsCurrent()) return
            releasePage()
            loadHistoryFollowup('newer', { readerDriven })
          })
        }
        if (!batches.length) {
          // An empty page proves the cursor already reaches the latest row.
          commitMessages(prev => prev, undefined, { total: data.total })
          finishPage()
          return
        }
        let batchIndex = 0
        let windowEnd = after
        const renderNext = () => {
          if (!requestIsCurrent()) return
          // As above: only onto the window this page was asked for.
          if (offsetRef.current + messagesRef.current.length !== windowEnd) {
            releasePage()
            loadHistoryFollowup('newer', { readerDriven })
            return
          }
          const batch = batches[batchIndex++]
          windowEnd += batch.rows.length
          const lastBatch = batchIndex === batches.length
          // Only the final batch carries `total`: the window stays detached,
          // with tail work deferred, until every row of this page is mounted.
          flushSync(() => {
            commitMessages(
              prev => [...prev, ...batch.rows],
              undefined,
              lastBatch ? { total: data.total } : undefined,
            )
            page.committed = true
          })
          if (lastBatch) { finishPage(); return }
          page.frame = requestAnimationFrame(() => {
            page.frame = requestAnimationFrame(() => {
              page.frame = 0
              try { renderNext() } catch (error) { failPage(error) }
            })
          })
        }
        renderNext()
      })
      .catch(failPage)
  }

  // Resume what a detached window deferred once it reaches the latest
  // message: one ordinary authoritative refresh when a tail refresh was
  // skipped, then the live stream for a running turn. `runtime` comes from
  // the response that attached the window.
  const resumeLatestAfterAttach = useCallback(async ({
    running,
    pendingQuestionId,
    refreshed = false,
  }) => {
    if (hasUnloadedNewerRef.current) return
    const deferred = latestDeferredRef.current
    latestDeferredRef.current = false
    let runtime = { running, pendingQuestionId }
    if (deferred && !refreshed) {
      const snapshot = await fetchMessages({ force: true, authoritative: true })
      // Undefined: a Stop, send or chat switch superseded this refresh and
      // now owns the stream decision.
      if (snapshot === undefined) return
      if (snapshot) runtime = snapshot
    } else {
      // The refresh above checks a restored failed send itself; otherwise the
      // window that now reaches the latest message is the first that can.
      void reconcileFailedSendOutbox({ authoritative: true })
    }
    if (shouldAttachRunningStream(runtime) && !isStreamingRef.current) {
      void connectToStream(true)
    }
  }, [connectToStream, fetchMessages, hasUnloadedNewerRef, isStreamingRef, reconcileFailedSendOutbox])

  // Jump to latest. A detached window installs the latest page in place of
  // itself (the reader asked to be there) and then behaves as attached.
  // Resolves true once the view shows the latest message.
  const followLatestIncludingUnloaded = useCallback(async () => {
    if (!hasUnloadedNewerRef.current) {
      followLatest()
      return true
    }
    if (loadingLatestRef.current) return false
    loadingLatestRef.current = true
    // The latest page supersedes any page still on its way in either
    // direction: an older page's rows belong above the window it replaces.
    cancelOlderPageWork({
      pageRef: newerPageRef,
      loadingRef: loadingNewer,
      followupRafRef: newerPageFollowupRafRef,
      retryRef: newerHistoryRetryRef,
    })
    cancelOlderPageWork({
      pageRef: olderPageRef,
      loadingRef: loadingOlder,
      followupRafRef: paginationFollowupRafRef,
      retryRef: olderHistoryRetryRef,
    })
    const generation = fetchGenRef.current
    try {
      const response = await apiFetch(`${chatPath(chatId)}?limit=20&compact=1`, {
        timeoutMs: CHAT_FETCH_TIMEOUT_MS,
      })
      if (!response.ok) return false
      const latest = chatDetailCacheValue(await response.json())
      if (chatIdStaleRef.current || fetchGenRef.current !== generation
          || !latest.restorationWindowComplete) return false
      if (hasUnloadedNewerRef.current) {
        const accepted = acceptReturnToLatestDetail(queryClient, chatMessagesQueryKey(chatId), latest)
        flushSync(() => {
          if (applyOwnerProjection(accepted)) setLiveQuestionId(accepted.pending_question_id || null)
          applyMessagesToView(latest.messages, latest.offset)
          setHasUnloadedNewer(false)
        })
        void resumeLatestAfterAttach({
          running: latest.running,
          pendingQuestionId: latest.pending_question_id,
          refreshed: true,
        })
      }
      followLatest()
      return true
    } catch {
      // Keep the control available for retry; never label the old window latest.
      return false
    } finally {
      loadingLatestRef.current = false
    }
  }, [
    followLatest, chatId, queryClient, applyMessagesToView, applyOwnerProjection,
    setHasUnloadedNewer, hasUnloadedNewerRef, resumeLatestAfterAttach,
  ])

  // Anything that starts a turn installs the latest message first, so its rows
  // and stream land at the real tail. Resolves null once attached, otherwise
  // the reason nothing should be sent.
  const installLatestBeforeSend = useCallback(async () => {
    if (!hasUnloadedNewerRef.current) return null
    const alreadyLoading = loadingLatestRef.current
    if (await followLatestIncludingUnloaded()) return null
    return alreadyLoading ? LATEST_STILL_LOADING_MESSAGE : LATEST_LOAD_FAILED_MESSAGE
  }, [hasUnloadedNewerRef, followLatestIncludingUnloaded])


  // `opts.pin` allows the shared submit-time rule to pin the message. Normal
  // user sends opt in, but still pin only when first-or-at-physical-tail.
  // Pass `pin: false` from synthetic-send paths where pinning would be
  // surprising.
  // Modified-Enter is a single durable direct-steer request. Claim it
  // synchronously so repeated keydowns cannot submit a duplicate before the
  // request settles.
  const submitSteerInFlightRef = useRef(false)
  // Queue POSTs are optimistic: the tray row exists before the backend has
  // confirmed it. The primary Steer control is visible immediately, and one
  // early tap waits on these exact requests rather than becoming an inert
  // click or briefly showing Stop.
  const queuedSendRequestsRef = useRef(new Map())
  // Edits of a queued row run in order, and cancelling or sending that row now
  // waits for them: a late edit response would otherwise put a just-cancelled
  // row back in the tray or let Send now send the replaced text. Steer all
  // and Stop read the whole queue only after every row's chain settles.
  const [queuedEditOrder] = useState(createQueuedEditOrder)

  // A queued send or the held queue began a NEW run: take the rows the server
  // consumed out of the tray, show the started rows and own the turn's live
  // state. A run start resets the build rail, and the turn is not the bridge
  // turn from mount, so its first promote appends a fresh assistant.
  function adoptStartedQueueTurn(result, fallbackRow = null) {
    const consumed = result.message?._consumed_cids
    if (Array.isArray(consumed)) {
      pendingQueue.promoteManyByCid(consumed, { revision: result.message._pending_revision })
    }
    const rows = startedMessagesFromResponse(result) || (fallbackRow ? [fallbackRow] : null)
    if (rows) commitMessages(prev => appendMessageBatch(prev, rows))
    onMessageStartRef.current?.()
    promotedRef.current = false
    setBuildPhases(railAtRunStart())
    setSending(true)
    sendingRef.current = true
    setServerRunningState(true)
    forgetSendIntent({ cidList: consumed })
    bridgeHook.markBridged()
  }

  // Sent images keep their composer previews, keyed by message cid, so the
  // transcript draws them at once instead of an empty tile until the media
  // token and the uploaded bytes arrive. One handoff per chat and sign-in.
  const previewAuthority = getAuthSessionCacheKey()
  // eslint-disable-next-line react-hooks/exhaustive-deps -- a fresh handoff per chat and sign-in.
  const sentAttachmentPreviews = useMemo(() => createSentAttachmentPreviews(), [chatId, previewAuthority])
  useEffect(() => sentAttachmentPreviews.clear, [sentAttachmentPreviews])

  const stagedSendRef = useRef(false)
  const doSend = useCallback(async (text, opts = {}) => {
    if (isProviderSwitchBlocking(chatId)) return false
    // Every submit path funnels through doSend, including shell-owned
    // composer requests. An early composer reveal is intentionally
    // editable, but no turn may start until this exact chat's runtime snapshot
    // has settled.
    if (!activationSettledRef.current) return false

    // Callers can pre-supply attachments (e.g. a history resend). When
    // provided, they replace the pendingFiles-derived list.
    // Resolve and validate the payload before ANY submit-time side effect:
    // a stale callback or failed-file-only draft must not close the keyboard,
    // claim scroll ownership, or freeze queue geometry when nothing will send.
    const usesComposerFiles = !Array.isArray(opts.attachments)
    const composerFileSnapshot = usesComposerFiles ? [...pendingFiles] : []
    const payload = chatAttachmentPayload(composerFileSnapshot)
    const attachments = usesComposerFiles ? payload.attachments : opts.attachments
    const stagedFiles = payload.files
    const stagesFiles = stagedFiles.length > 0
    const boxAtSubmit = inputValueRef.current
    if (usesComposerFiles && (blocksAttachmentSubmission(composerFileSnapshot) || stagedSendRef.current)) return false
    if (!hasSendablePayload(text, attachments) && !stagesFiles) return false
    if (stagesFiles && opts.directSteer === true) {
      setSendFailure('This attachment is still on this device. Use Send to queue it for upload.')
      return false
    }
    // A send continues the latest turn. From a window detached from the
    // latest message, first install that message (as jump-to-latest does) so
    // the new row lands at the real tail and the ordinary pin rule applies.
    // A failed or concurrent load sends nothing, keeps the draft and says why.
    const latestFailure = await installLatestBeforeSend()
    if (latestFailure) {
      if (opts.composer !== false) setSendFailure(latestFailure)
      return false
    }

    const pin = opts.pin !== false  // default true
    // `composer: false` sends a message that is not the composer's draft (an
    // app card's ask): the owner's draft, files, keyboard, voice input and
    // failed-send recovery are left alone, and `opts.cid` may carry the
    // caller's own identity for a repeated attempt.
    const fromComposer = opts.composer !== false
    setSendFailure(null)

    // Stop voice recognition so a late onresult doesn't refill input
    // after we clear it.
    if (fromComposer && listeningRef.current) stopVoiceRef.current?.()

    // Resolve the ONE direct/queued/steered pin rule BEFORE blurring the
    // textarea. Physical-tail geometry is authoritative; mode can lag a
    // gesture/layout by a frame. Mobile blur can resize/clamp the viewport, so
    // capture the complete decision before it.
    const isFirstUserMsgAtSubmit = isFirstVisibleUserMessage()
    const sendPinIntent = captureSendIntent({
      canPin: pin,
      isFirstUserMsg: isFirstUserMsgAtSubmit,
    })
    cancelOlderPage()
    // captureSendIntent atomically snapshots current geometry and supersedes
    // the older gesture that positioned it. Any input begun after this point
    // opens fresh reader ownership and still wins normally.

    const queuesBehindLocalAnswer = localAnswerIntents.some(record => (
      record.body?.question_id === liveQuestionId
    ))
    const deliveryDeferred = stagesFiles || !getDeliveryReadySnapshot() || queuesBehindLocalAnswer
    const queuesBehindActiveTurn = !!(
      deliveryDeferred
      || sendingRef.current
      || isStreamingRef.current
      || serverRunningRef.current
      || pendingQueue.pendingMessagesRef.current.length > 0
    )
    const directSteer = opts.directSteer === true && queuesBehindActiveTurn && !deliveryDeferred
    if (queuesBehindActiveTurn && !directSteer) {
      // Queueing changes the footer immediately (new chip, cleared composer)
      // but adds no transcript row yet. Freeze the exact visible message
      // before that layout change. The captured submit intent above is kept
      // for the later promotion/steer, while the current in-flight answer
      // stays where the reader left it now.
      freezeQueuedSubmission()
    }

    // Ordinary Send leaves the composer focused for the next message.
    // Only an explicit steer dismisses the touch keyboard.
    if (fromComposer && shouldDismissComposerKeyboardOnSubmit({
      isTouchPrimary: isTouchPrimary(),
      directSteer,
    })) {
      inputRef.current?.blur()
    }

    function clearComposerFilesForSend() {
      if (!usesComposerFiles) return
      // Hide the chips immediately for normal send UX, but do NOT revoke image
      // object URLs until the POST is accepted. A transient network failure must
      // restore the full composer state (text + staged files), not just text.
      clearFiles({ revoke: false })
    }
    function releaseComposerFilesAfterAccepted() {
      if (usesComposerFiles) releaseFiles(sentAttachmentPreviews.accept(cid, composerFileSnapshot))
    }
    function clearComposerFailedAttempt() {
      if (fromComposer) clearFailedAttempt()
    }
    function restoreComposerAfterFailedSend() {
      if (!fromComposer) return
      restoreComposerText(text, { preserveFailedAttempt: true })
      if (usesComposerFiles) {
        sentAttachmentPreviews.reject(cid)
        restoreFiles(composerFileSnapshot)
      }
    }
    function clearComposerForSend() {
      if (!fromComposer) return
      setComposerInput('')
      clearComposerFilesForSend()
      // Drop the multi-line `data-composer-tall` attribute so send/mic
      // re-center vertically. Without this, the pill stays in flex-end
      // alignment after a send-from-tall and the freshly empty textarea
      // renders pinned to the bottom until the user types again. Shared
      // textarea sizing re-evaluates this on each committed value, but the
      // synchronous reset keeps the send transition correct before React
      // commits the empty value.
      if (inputRef.current) resetComposerTextarea(inputRef.current)
    }
    // A failed send's recovery belongs to the composer's draft; a send from
    // elsewhere only re-reads the transcript, which shows it if it arrived.
    function keepFailedDraft(failedAttempt, error) {
      if (!fromComposer) return
      // A helper's chat refused this send (nothing is saved on a refusal), so
      // there is no delivery to reconcile. Any attempt still remembered (an earlier
      // lost send of this draft) is settled too, or a later transcript read
      // would replace the refusal with "send it again".
      if (isHelperChatSendFailure(error)) clearFailedAttempt()
      else rememberFailedAttempt(failedAttempt)
      restoreComposerAfterFailedSend()
    }
    function settleAmbiguousFailure(failedAttempt) {
      if (fromComposer) void settleAmbiguousSendConfirmation(failedAttempt)
      else void fetchMessages({ force: true, authoritative: true })
    }

    function revealPendingQuestion() {
      // The 409 is authoritative proof that the durable question barrier owns
      // this chat. Refresh that transcript surface after rollback so a stale
      // client reveals the card instead of inviting another impossible send.
      void fetchMessages({ force: true, authoritative: true })
    }

    // Mint the message's stable identity ONCE, before the queue-vs-fresh
    // branch, so both paths carry the same `cid` from optimistic render
    // through the wire and into persistence. If a prior POST failed after the
    // server may have accepted it, an unchanged restored draft reuses that cid
    // and lets the backend's durable identity gate answer the ambiguity.
    const draftIdentity = sendDraftIdentity(chatId, text, attachments)
    const cid = !fromComposer && typeof opts.cid === 'string' && opts.cid
      ? opts.cid
      : cidForSendAttempt({
        failedAttempt: fromComposer ? failedSendAttemptRef.current : null,
        draftIdentity,
        mintCid: mintSendCid,
      })

    // Lend the uploaded images' previews to the sent message. A deferred batch
    // still belongs to the draft until the outbox takes its bytes, and later
    // uploads can rename its files, so it uses the persisted path instead.
    if (fromComposer && usesComposerFiles && !stagesFiles && !chatIdStaleRef.current
        && getAuthSessionCacheKey() === previewAuthority) {
      sentAttachmentPreviews.stage(cid, composerFileSnapshot)
    }

    // ACTIVE-TURN PATH: every send gets one optimistic pending row immediately.
    // Ordinary sends present it in the queue; a direct steer reserves it in the
    // same hook operation and presents it inline after the active assistant.
    // The backend still owns the durable reserve until provider acknowledgement,
    // but provider latency can no longer make owner-authored text disappear.
    //
    // Read from refs (not React state) so doSend stays closure-safe.
    // A send right after Stop runs AFTER setSending(false) — the
    // captured `sending` state would still
    // be `true` in this render's closure, sending the message to the
    // queue path instead of the fresh-send path. Refs reflect the
    // latest commit and dodge that.
    if (queuesBehindActiveTurn) {
      const queuedMsg = { role: 'user', content: text, ts: Date.now(), cid, queued: true }
      if (attachments.length > 0 || stagesFiles) {
        queuedMsg.attachments = [...attachments, ...deferredFileMetadata(stagedFiles)]
      }
      // The shared send decision was captured AT SEND TIME, before blur or the
      // POST. If this queued send is promoted into the active turn (the backend
      // returns started, either as `queued+started` or the `started` race),
      // it becomes a new visible user message and must follow the same pin
      // rule as a fresh send. The at-bottom / following decision and the
      // first-user check must reflect the moment of sending — reading them
      // AFTER `await streamSend(...)` lets a scroll during the POST flip the
      // decision. The opaque controller intent detects such a scroll and yields
      // to it (a user-driven scroll after send is the newer intent).
      const queuedPinIntent = sendPinIntent
      rememberSendIntent(cid, queuedPinIntent)
      pendingQueue.add(queuedMsg, { inFlight: true })
      if (directSteer) {
        // Arm the pin before the reserved row's first render so steering has
        // the same immediate visual acknowledgement as a fresh send. The
        // authoritative cut may re-apply this intent later, but a newer reader
        // gesture still wins through the scroll controller's generation gate.
        landSentMessage(cid, { intent: queuedPinIntent })
        // Same task as the add, so React commits the row already reserved:
        // its first presentation is the inline steering surface, never the tray.
        pendingQueue.reserveForSteer([cid])
      }
      // Unlike an uploaded reference, these bytes have no server copy yet.
      // Keep the draft until IndexedDB confirms it owns the whole message.
      if (stagesFiles) stagedSendRef.current = true
      else clearComposerForSend()
      let queueRequest = null
      try {
        queueRequest = sendAfterSettingsSaved(
          text,
          attachments.length > 0 ? attachments : undefined,
          directSteer
            ? { directSteer: true, cid }
            : { queueOnly: true, cid, deferDelivery: queuesBehindLocalAnswer, stagedFiles },
        )
        if (!directSteer) queuedSendRequestsRef.current.set(cid, queueRequest)
        const result = await queueRequest
        if (result?.status === 'locally_queued' || result?.status === 'locally_settled') {
          if (stagesFiles) {
            if (inputValueRef.current === boxAtSubmit) setComposerInput('')
            forgetFiles(new Set(composerFileSnapshot.map(chip => chip.id)))
          }
          acknowledgeFirstMessageAccepted()
          pendingQueue.clearInFlight(cid)
          if (result.status === 'locally_settled') void fetchMessages({ force: true, authoritative: true })
          if (!stagesFiles) releaseComposerFilesAfterAccepted()
          clearComposerFailedAttempt()
          return true
        }
        clearComposerFailedAttempt()
        releaseComposerFilesAfterAccepted()
        // The active-turn decision can be stale while the first POST is still
        // settling. Any successfully accepted queue result still proves this
        // formerly empty chat now owns a message; share the idempotent first-
        // message boundary before duplicate/queued early returns.
        acknowledgeFirstMessageAccepted()
        if (result?.status === 'duplicate') {
          // A stale local queue decision can race an already-durable retry.
          // Remove only this send's optimistic tray row; an unrelated live
          // turn may still be streaming and must remain attached.
          pendingQueue.cancelByCid(queuedMsg.cid)
          forgetSendIntent({ cid: queuedMsg.cid })
          const durableRows = startedMessagesFromResponse(result)
          if (durableRows) {
            commitMessages(prev => appendMessageBatch(prev, durableRows))
          }
          const continues = result.running === true
          if (!continues) {
            setSending(false)
            sendingRef.current = false
            setServerRunningState(false)
            onStreamEndRef.current?.({ continues: false })
          }
          fetchMessages({ force: true, authoritative: true })
          // The server already had this message: nothing new was posted.
          return 'duplicate'
        }
        if (result?.status === 'queued') {
          const canonicalPending = result.pending_message || null
          if (directSteer) {
            // Admission lost a closed-turn/provider race. The same row remains
            // durable, so move its presentation back to the actionable queue.
            pendingQueue.releaseSteerReservation([cid])
          }
          // Update the DISPLAY ts + canonical content on the cid-matched row.
          // Identity (cid) never changes, so there is no swap — just a confirm.
          const ackTs = canonicalPending?.ts ?? result.ts
          pendingQueue.confirmQueued(cid, {
            ts: ackTs ?? queuedMsg.ts,
            position: result.position,
            serverMsg: canonicalPending,
            revision: result.pending_revision,
          })
          if (!canonicalPending) {
            // Older backends acknowledge only {ts, position}. Hydrate
            // immediately so the queued row uses the server's canonical text
            // before the user taps fast-forward; otherwise upload/context
            // augmentation can make force-steer reject until a remount.
            fetchMessages({ force: true })
          }
          if (result.started) {
            // started=true means this send began a NEW run (stale-pending
            // self-heal) rather than queueing behind one. A plain enqueue
            // (started falsy) must NOT touch the in-flight build's rail.
            adoptStartedQueueTurn(result)
            // The queued send was promoted straight into the active turn, so
            // it's a new visible user message and follows the send rule just
            // like a fresh send. The pin targets the stable cid (the started
            // row carries the same cid the client minted).
            landSentMessage(cid, { intent: queuedPinIntent })
            forgetSendIntent({ cid })
          }
        }
        // Mid-turn steer: the backend delivered the send into the live provider
        // turn. The row stays queued until the authoritative cut.
        if (result?.status === 'steered') {
          if (directSteer) {
            // The row is already visible on the inline steering surface. Keep
            // its durable reserve and cid-keyed intent until the authoritative
            // cut moves that same row into transcript history; response and
            // SSE delivery can arrive in either order.
          } else {
            // The transcript split waits for provider acknowledgement, so the
            // row is STILL queued server-side and its tray entry stays.
            // Resolve THIS send's own row: confirm it by cid against the
            // server's echoed entry (which carries the durable ts fast-forward
            // needs), at the echoed list's revision so an older list cannot
            // drop it. Confirming one cid is a no-op once the cut has retired
            // it, so the response and the cut can land in either order.
            const serverRow = Array.isArray(result.pending_messages)
              ? result.pending_messages.find(m => cidOf(m) === queuedMsg.cid)
              : null
            pendingQueue.confirmQueued(queuedMsg.cid, {
              ts: serverRow?.ts ?? queuedMsg.ts,
              position: serverRow?.position,
              serverMsg: serverRow,
              revision: result.pending_revision,
            })
            // Its cid-keyed intent remains beside the durable queued row until
            // the cut consumes both, regardless of response/event order.
          }
        }
        if (result?.status === 'queued' || result?.status === 'steered') {
          // The server has accepted deliberate owner activity. In particular,
          // queueing behind an active turn does not emit a new-run event, so
          // the drawer must refresh from this commit boundary instead of
          // remaining stale until the current run ends.
          onOwnerActivityRef.current?.()
        }
        // Race: server said "started" though we expected queued.
        if (result?.status === 'started') {
          // Same run-start semantics as the branch above: this send became
          // the first message of a NEW run. Strip the queue-envelope fields
          // but KEEP cid — the visible user row needs it as its stable
          // data-cid pin target when the server echoes no started rows.
          const { queued: _q, position: _p, ...msg } = queuedMsg
          adoptStartedQueueTurn(result, msg)
          pendingQueue.cancelByCid(cid)
          // A message that raced into a started turn is still a new send
          // becoming the active turn, so it pins only when first-or-at-
          // physical-tail. The decision was captured at send time.
          landSentMessage(cid, { intent: queuedPinIntent })
          forgetSendIntent({ cid })
        }
        // Invariant: every observable queue-path status must resolve
        // the optimistic entry's in-flight flag. queued/steered/started
        // each clear it above, unconditionally, via confirmQueued or
        // cancelByCid, so no response shape can leave the mark set. Any
        // other status — e.g. streamSend's `not_steered` — leaves the
        // entry as an ordinary queued row, so clear the flag here or it
        // leaks forever and a later hydrate would wrongly preserve it.
        if (
          !directSteer
          && result?.status !== 'queued'
          && result?.status !== 'steered'
          && result?.status !== 'started'
        ) {
          pendingQueue.clearInFlight(queuedMsg.cid)
        }
      } catch (err) {
        const pendingQuestionBlocked = isPendingQuestionSendFailure(err)
        const keepQueued = !directSteer && shouldKeepQueuedAfterSendFailure(err)
        let failedAttempt = null
        // A durable outbox intent is now the owner of this row. Do not put a
        // second copy back in the composer: the shell drain will replay this
        // exact cid after the restart/reconnect. The in-flight mark only
        // protects the original POST race; it must be cleared once that POST
        // has failed so an authoritative hydrate can reconcile the cid.
        if (keepQueued) {
          acknowledgeFirstMessageAccepted()
          pendingQueue.clearInFlight(queuedMsg.cid)
          releaseComposerFilesAfterAccepted()
          clearComposerFailedAttempt()
        } else {
          // Authoritative rejection: roll back optimistic state and restore
          // the user's editable draft.
          pendingQueue.cancelByCid(queuedMsg.cid)
          forgetSendIntent({ cid: queuedMsg.cid })
          failedAttempt = {
            cid,
            draftIdentity,
            text,
            transportContent: text,
            attachments: composerFileSnapshot,
          }
          if (!stagesFiles) keepFailedDraft(failedAttempt, err)
        }
        const banner = requestModelRecovery(err) ? null : sendFailureNotice(err, {
          online: getOnlineSnapshot(), onInternalNav: internalNav,
        })
        setSendFailure(banner)
        if (!stagesFiles && !keepQueued && isAmbiguousSendFailure(err)) settleAmbiguousFailure(failedAttempt)
        if (pendingQuestionBlocked) revealPendingQuestion()
        return false
      } finally {
        if (stagesFiles) stagedSendRef.current = false
        if (!directSteer
            && queuedSendRequestsRef.current.get(cid) === queueRequest) {
          queuedSendRequestsRef.current.delete(cid)
        }
      }
      return true
    }

    // FRESH SEND PATH: no active turn, no queue.
    const localStartRequest = { chatId: String(chatId), cid }
    localStartRequestRef.current = localStartRequest
    fetchGenRef.current += 1
    onMessageStartRef.current?.()
    promotedRef.current = false
    // A fresh send starts a NEW run — the rail's only reset seam besides
    // queued_turn_starting. Resetting on ENQUEUE instead (the queue path
    // above) wiped the in-flight build's rail, which the next catch-up
    // replay then silently repopulated (see buildPhaseRail.js).
    setBuildPhases(railAtRunStart())

    // Direct sends use the same submit-time decision as queued/steered sends.
    // A legitimate pin changes FOLLOW_BOTTOM to PIN_USER_MSG, so reply growth
    // stays below the prompt until the user manually scrolls to the bottom.
    // The send-time pin intent, carried across the async POST so a user scroll
    // that lands during it can still win. The pinned row's identity is the
    // minted `cid`, which the optimistic row and the confirmed server row
    // share — so the pin never needs to be retargeted across a ts swap.
    const freshPinIntent = sendPinIntent

    const userMsg = { role: 'user', content: text, ts: Date.now(), cid, optimistic: true }
    if (attachments.length > 0) userMsg.attachments = attachments
    commitMessages(prev => [...prev, userMsg])
    clearComposerForSend()
    setSending(true)
    // Pin per the R2 send rule via the funnel: it arms the reservation spacer
    // on every send and, when not pinning, retires any stale PIN to the
    // reader's anchor so their viewport stays fixed. The row carries its final
    // cid from mint, so the pin lands on the first apply.
    landSentMessage(cid, { intent: freshPinIntent })
    // Fresh turn — not a bridge from a mounted DB partial.
    bridgeHook.markBridged()

    // Append <app_state> context block if the embed provided a getContext
    // callback. The displayed message (`userMsg`) stays clean; only the
    // content sent to the backend carries the structured block.
    let sendText = text
    if (getContextRef.current) {
      try {
        const ctx = await getContextRef.current()
        if (ctx && typeof ctx === 'object') {
          // Serialize as a compact inline XML block. Keep it small — this
          // goes inline into the user's message, not a separate system block.
          const parts = Object.entries(ctx)
            .filter(([, v]) => v != null && String(v).trim() !== '')
            .map(([k, v]) => `  <${k}>${String(v).replace(/</g, '&lt;')}</${k}>`)
          if (parts.length > 0) {
            sendText = `${text}\n\n<app_state>\n${parts.join('\n')}\n</app_state>`
          }
        }
      } catch (e) {
        // Context fetch failed — send the original text unchanged.
      }
    }

    try {
      const result = await sendAfterSettingsSaved(
        sendText,
        attachments.length > 0 ? attachments : undefined,
        // The minted cid rides the POST so the durable row carries the same
        // identity the optimistic row (and its pin) already use — without it
        // the server row derives legacy-<ts> and the strict data-cid pin
        // selector goes blind after the ack re-render.
        { cid },
      )
      if (result?.status === 'locally_queued' || result?.status === 'locally_settled') {
        // Readiness can change while a pending settings write settles. That
        // deferred receipt is not permission to keep an optimistic run alive.
        acknowledgeFirstMessageAccepted()
        commitMessages(prev => prev.filter(message => !(message.role === 'user' && cidOf(message) === cid && message.optimistic)))
        if (result.status === 'locally_queued') {
          pendingQueue.add({ ...userMsg, optimistic: false, queued: true, localOnly: true }, { inFlight: false })
        } else {
          forgetSendIntent({ cid })
          void fetchMessages({ force: true, authoritative: true })
        }
        setSending(false)
        sendingRef.current = false
        setServerRunningState(false)
        releaseComposerFilesAfterAccepted()
        clearComposerFailedAttempt()
        return true
      }
      clearComposerFailedAttempt()
      releaseComposerFilesAfterAccepted()
      // A resolved fresh-send transport is authoritative acceptance even when
      // it reports an idempotent duplicate or a queued row. Claim the first
      // message before either status can return so Shell retires this New Chat
      // intent exactly once; rejected/failed sends still take the catch path.
      acknowledgeFirstMessageAccepted()
      if (result?.status === 'duplicate') {
        const durableRows = startedMessagesFromResponse(result)
        if (durableRows) {
          commitMessages(prev => replaceOptimisticWithBatch(prev, cid, durableRows))
        } else {
          commitMessages(prev => prev.filter(
            m => !(m?.role === 'user' && cidOf(m) === cid && m.optimistic),
          ))
        }
        const continues = result.running === true
        setSending(continues)
        sendingRef.current = continues
        setServerRunningState(continues)
        if (!continues) onStreamEndRef.current?.({ continues: false })
        fetchMessages({ force: true, authoritative: true })
        return 'duplicate'
      }
      if (result?.status === 'queued') {
        const canonicalPending = result.pending_message || null
        commitMessages(prev => {
          const next = [...prev]
          const idx = findUserIndexByCid(next, cid)
          if (idx >= 0) next.splice(idx, 1)
          return next
        })
        // The queued row keeps the MINTED cid — its identity does not change
        // because the server was told to queue a fresh send. It is already
        // server-confirmed (the POST acked), so it is NOT in flight.
        pendingQueue.add({
          ...(canonicalPending || userMsg),
          ts: canonicalPending?.ts ?? result.ts ?? userMsg.ts,
          cid,
          queued: true,
          serverTs: !!canonicalPending || typeof result.ts === 'number',
          position: result.position,
        }, { inFlight: false })
        if (!canonicalPending) {
          // Same compatibility path as the queue-only branch: reconcile the
          // visible queued tray with the server's exact pending row before
          // fast-forward can compare against stale local text.
          fetchMessages({ force: true })
        }
        if (result.started) {
          if (Array.isArray(result.message?._consumed_cids)) {
            pendingQueue.promoteManyByCid(result.message._consumed_cids, {
              revision: result.message._pending_revision,
            })
          }
          // The pin already landed at submit for this same cid.
          const startedMessages = startedMessagesFromResponse(result)
          if (startedMessages) {
            commitMessages(prev => appendMessageBatch(prev, startedMessages))
          }
          return true
        }
        if (!result.started) {
          settleSendIntent({
            intent: freshPinIntent,
            retireFollow: pin,
            event: 'send:not-started-hold',
          })
          setSending(false)
          setServerRunningState(false)
        }
        return true
      }
      const startedMessages = startedMessagesFromResponse(result)
      if (startedMessages) {
        // The started row carries the same cid the client minted, and the pin
        // already landed on that cid at submit. Do not commit the send again:
        // by now a no-scroll tail swipe or the filled-reservation handoff may
        // own the mode, and a second commit would resurrect the replaced pin.
        commitMessages(prev => {
          return replaceOptimisticWithBatch(prev, cid, startedMessages)
        })
      }
      return true
    } catch (err) {
      const pendingQuestionBlocked = isPendingQuestionSendFailure(err)
      if (!pendingQuestionBlocked) {
        setSending(false)
        sendingRef.current = false
        setServerRunningState(false)
      }
      const keepQueued = shouldKeepQueuedAfterSendFailure(err)
      let failedAttempt = null
      if (keepQueued) {
        // The optimistic transcript row becomes the durable-outbox tray row.
        // Keep its cid so the drain's confirmed server row reconciles rather
        // than rendering a second owner message.
        acknowledgeFirstMessageAccepted()
        commitMessages(prev => prev.filter(
          message => !(message?.role === 'user' && cidOf(message) === cid && message.optimistic),
        ))
        const { optimistic: _optimistic, ...queuedUserMsg } = userMsg
        pendingQueue.add({ ...queuedUserMsg, queued: true }, { inFlight: false })
        releaseComposerFilesAfterAccepted()
        clearComposerFailedAttempt()
      } else {
        failedAttempt = {
          cid,
          draftIdentity,
          text,
          transportContent: sendText,
          attachments: composerFileSnapshot,
        }
        keepFailedDraft(failedAttempt, err)
        // Ambiguity recovery already verified reachability and safely replayed
        // this exact cid once. If even that acknowledgement was lost, keep the
        // same cid with the restored draft so a manual retry can only reconcile
        // the existing server row, never create a duplicate turn.
        commitMessages(prev => {
          const next = [...prev]
          const idx = findUserIndexByCid(next, cid)
          if (idx >= 0) next.splice(idx, 1)
          return next
        })
      }
      const banner = requestModelRecovery(err) ? null : sendFailureNotice(err, {
        online: getOnlineSnapshot(), onInternalNav: internalNav,
      })
      setSendFailure(banner)
      if (!keepQueued && isAmbiguousSendFailure(err)) settleAmbiguousFailure(failedAttempt)
      if (pendingQuestionBlocked) {
        revealPendingQuestion()
      } else {
        onStreamEndRef.current?.({ continues: false })
      }
      return false
    } finally {
      // A newer retry/chat transition must not be cleared by an older request
      // settling late. Object identity makes this an exact transaction handoff.
      if (localStartRequestRef.current === localStartRequest) {
        localStartRequestRef.current = null
      }
    }
    // doSend doesn't need `sending` / `isStreaming` in deps anymore —
    // the guard reads sendingRef/isStreamingRef, and refs are stable.
    // Same for the prop callbacks (onMessageStart, onFirstMessage,
    // stopVoice): doSend reads them via the ref mirrors declared near
    // the top of the component, so they don't need to be in deps and
    // doSend doesn't re-allocate when the parent passes fresh
    // identities. Dropping all of these from deps avoids needlessly
    // re-creating doSend on every stream tick (and avoids the
    // stale-closure trap for callers crossing a render boundary).
  }, [
    chatId,
    requestModelRecovery,
    sendAfterSettingsSaved,
    localAnswerIntents,
    liveQuestionId,
    pendingFiles,
    commitMessages,
    fetchMessages,
    settleAmbiguousSendConfirmation,
    clearFiles,
    restoreFiles,
    releaseFiles,
    sentAttachmentPreviews,
    previewAuthority,
    forgetFiles,
    inputValueRef,
    acknowledgeFirstMessageAccepted,
    internalNav,
    installLatestBeforeSend,
  ])

  useEffect(() => {
    if (hidden || provisionalNewChat) return
    const request = pendingComposerSubmit
    if (!request || submittedComposerRequestTokenRef.current === request.token) return
    // Do not consume durable intent until doSend can accept it. A restored
    // chat can have cached content while its activation is still pending.
    if (loading || loadError || !activationSettled || providerSwitching) return
    const text = request.text.trim()
    if (!text) {
      setPendingComposerSubmit(null)
      if (!request.storedHandoff) onComposerRequestHandled?.(request.token)
      return
    }
    submittedComposerRequestTokenRef.current = request.token
    setPendingComposerSubmit(null)
    if (request.storedHandoff) {
      // Consume before sending so a failed/reloaded attempt becomes a visible
      // recoverable draft, never an automatic retry loop.
      if (!consumeComposerHandoff(chatId, request.text, { autoSend: true })) {
        // A remounted draft and a retained-composer request can name the
        // same intent with different UI tokens. Only its durable claimant
        // may send; acknowledging the other request must not duplicate it.
        onComposerRequestHandled?.(request.token)
        return
      }
    }
    doSend(text)
    // A stored handoff can also be an explicit Shell request from the still-
    // visible New Chat landing. Acknowledge every request token after the send
    // starts: storage-only tokens simply do not match Shell's current request,
    // while a matching token releases the landing and clears its ownership.
    onComposerRequestHandled?.(request.token)
  }, [
    pendingComposerSubmit,
    provisionalNewChat,
    activationSettled,
    providerSwitching,
    loading,
    loadError,
    doSend,
    chatId,
    hidden,
    onComposerRequestHandled,
  ])

  // A project's new chat keeps the message sent before the chat existed until
  // this takes it, under the same conditions as a request above.
  const takeNewChatMessage = newChatSession?.materialized ? newChatSession.takeMessage : null
  useEffect(() => {
    if (!takeNewChatMessage || hidden || loading || loadError || !activationSettled || providerSwitching) return
    const text = takeNewChatMessage()?.trim()
    if (text) doSend(text)
  }, [takeNewChatMessage, hidden, loading, loadError, activationSettled, providerSwitching, doSend])

  // Sends the answer without a visible user message bubble.
  // Sends the answer to an AskUserQuestion as a hidden user message.
  // Answers ride along in the SAME POST as the hidden message. The backend
  // either resolves the live parked future or, after a process restart,
  // records the answer and starts a recovered hidden continuation. The
  // previous flow had a separate
  // POST /question-answers that could race with the GET on a mid-
  // stream remount, causing answers to disappear on first return
  // and reappear on the second.
  const doSendSilent = useCallback(async (
    text,
    resolvedAnswers,
    questionId,
    questionSubmissionContext = null,
  ) => {
    const cancelPreparedQuestion = () => {
      const prepared = questionSubmissionContext?.preparedSubmission
      if (prepared) cancelQuestionSubmission(prepared)
    }
    // A saved frame shows its open card before runtime truth confirms it is
    // still open. Refuse the tap on the card itself (choices stay) so the
    // owner answers again once the chat is ready.
    if (!activationSettledRef.current) {
      cancelPreparedQuestion()
      throw answerBeforeActivationError()
    }
    // Synchronous re-entrancy guard: flip BEFORE any other logic so a
    // second concurrent call (fast double-tap) bails immediately. This
    // is separate from sendingRef because answer submissions are
    // deliberately allowed while sendingRef is true (the runner is
    // parked waiting for the answer), but we still need to prevent the
    // same answer from being submitted twice concurrently.
    if (sendSilentInFlightRef.current) {
      cancelPreparedQuestion()
      return false
    }
    sendSilentInFlightRef.current = true
    if (!text.trim()) {
      sendSilentInFlightRef.current = false
      cancelPreparedQuestion()
      return false
    }
    // Answer submissions (resolvedAnswers truthy) are allowed mid-turn:
    // the runner is paused on the AskUserQuestion future and is waiting
    // for exactly this POST. BOTH gates must relax — `sending` is set
    // by the originating user prompt and stays true through the whole
    // turn, `isStreaming` is true while the SSE stream is open. Without
    // both relaxations, Submit on a question card silently no-ops even
    // though the agent is parked indefinitely for the answer. QuestionCard's
    // own `submitted` state guards against double-clicks on the same card.
    if ((sendingRef.current || isStreamingRef.current) && !resolvedAnswers) {
      sendSilentInFlightRef.current = false
      cancelPreparedQuestion()
      return false
    }
    // A question-card answer resumes the SAME assistant row. Freeze the
    // currently visible message and its exact viewport offset synchronously,
    // before QuestionCard's pending state commits or the POST can resume live
    // output. Acceptance alone keeps this hold: the scroll owner may restore
    // prior follow only when the first post-answer activity actually renders.
    const questionSubmission = resolvedAnswers
      ? freezeQuestionSubmission(questionSubmissionContext)
      : null
    if (resolvedAnswers) cancelOlderPage()
    const responseQuestionKey = resolvedAnswers
      ? (questionId
          ? `question_id:${questionId}`
          : lastQuestionKey(latestItemsRef.current))
      : null
    if (resolvedAnswers) {
      dispatchQuestionFollowHandoff({
        type: 'submitted',
        submission: questionSubmission,
        questionKey: responseQuestionKey,
      })
    }
    // Block a simultaneous composer send synchronously, but do not paint the
    // whole chat as a new active turn until the answer POST commits. On a
    // parked/durable question that premature parent transition swaps the
    // history row into the active-assistant surface, remounting QuestionCard
    // while it awaits the request and discarding its local retry error.
    const wasSending = sendingRef.current
    const wasServerRunning = serverRunningRef.current
    sendingRef.current = true
    if (!questionSubmissionContext?.closeOnlySelection) promotedRef.current = false
    // Keep the answer's cid and hidden row available to the failure path. A
    // restart can lose the POST acknowledgement after the outbox write; that
    // queued row reconciles by cid when the shell drain delivers the answer.
    const silentCid = (typeof crypto !== 'undefined' && crypto.randomUUID)
      ? crypto.randomUUID()
      : `cid-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`
    // Hidden answer is a continuation, NOT a new visible send. The user may be
    // reading somewhere else, so it never creates a PIN. The transient
    // question hold preserves that exact position; an accepted in-process
    // answer may release it back to a FOLLOW_BOTTOM that already existed.
    try {
      // Mint a cid for symmetry so the persisted hidden row carries a stable
      // identity for reload dedup. It is inert here — a hidden answer send
      // renders no visible user bubble and never pins.
      const response = await streamSend(text, questionSubmissionContext?.attachments, {
        hidden: true,
        cid: silentCid,
        answers: resolvedAnswers,
        question_id: questionId,
        selected_options: questionSubmissionContext?.selected_options,
      })
      if (response?.status === 'locally_queued' || response?.status === 'locally_settled') {
        if (response.status === 'locally_settled') void fetchMessages({ force: true, authoritative: true })
        sendingRef.current = wasSending
        setSending(wasSending)
        setServerRunningState(wasServerRunning)
        dispatchQuestionFollowHandoff({ type: 'cancelled', submission: questionSubmission })
        return response
      }
      // The transport boundary above is the commit point. Only now advertise
      // the resumed/recovered turn to the shell; successful answer settlement
      // patches the card below in the same React batch, so a source handoff
      // cannot expose an unanswered replacement card.
      const noAnswerTurn = response?.answer_turn === 'none'
      if (noAnswerTurn) {
        // Settling a card does not start a turn or invalidate its current row.
        // The publisher may still be finishing; use the server's real verdict
        // without inventing a continuation or attaching a stream for the answer.
        sendingRef.current = response.running === true
        setSending(response.running === true)
        setServerRunningState(response.running === true)
      } else {
        onMessageStartRef.current?.()
        setSending(true)
        setServerRunningState(true)
      }
      // The 202 means the answer write committed. Settle the durable and live
      // card sources only now; an optimistic pre-request answer made transient
      // failures look final and erased the retryable per-tab question draft.
      const keepsCurrentTurn = noAnswerTurn || answerKeepsCurrentTurn(response)
      const recoveredRows = keepsCurrentTurn
        ? []
        : (startedMessagesFromResponse(response) || [])
      if (resolvedAnswers) {
        commitMessages(prev => {
          const updated = [...prev]
          const lastIdx = updated.length - 1
          if (lastIdx >= 0 && updated[lastIdx].role === 'assistant') {
            const msg = { ...updated[lastIdx] }
            msg.blocks = (msg.blocks || []).map(b => {
              if (b.type !== 'question') return b
              if (questionId && b.question_id !== questionId) return b
              return { ...b, ...questionAnswerPatch(response.answers || resolvedAnswers, { ...response, attachments: questionSubmissionContext?.attachments }) }
            })
            updated[lastIdx] = msg
          }
          // Recovery commits a hidden continuation before its reply starts.
          // Mirror the backend's canonical rows so the live reply mounts at
          // the same transcript position its durable row will occupy.
          return appendMessageBatch(updated, recoveredRows)
        })
        // A mid-turn question may still live in streamItems rather than the
        // durable message list. Keep both render sources in agreement.
        patchQuestionAnswers(questionId, response.answers || resolvedAnswers, { ...response, attachments: questionSubmissionContext?.attachments })
      }
      // Acceptance and visible response activity are deliberately separate.
      // Keep the card fixed through this answer-only commit; the stream hook
      // dispatches response activity in the same React commit as the first
      // visible continuation. The reducer composes either arrival order.
      dispatchQuestionFollowHandoff({
        type: keepsCurrentTurn && !noAnswerTurn ? 'accepted' : 'cancelled',
        submission: questionSubmission,
      })
      // `answer_delivered` resumes the SAME assistant turn. Keep its bridge
      // alive so terminal promotion replaces/extends the active row rather
      // than dropping the question and pre-answer output during the
      // live-to-durable source handoff. Only a recovered answer returns
      // `started`: the original runner is gone and the hidden continuation is
      // genuinely a new turn, so that path must append instead.
      // Unknown future modes also retire the bridge: preserving the completed
      // question row and appending is safer than overwriting it with output
      // from a turn whose ownership semantics this client does not know.
      if (!keepsCurrentTurn) {
        bridgeHook.markBridged()
        activeAssistantDataKeyRef.current = null
      }
      // The answer write has committed before the 202 response. Refreshing the
      // owner's chat list now makes this deliberate interaction visible in
      // drawer recency immediately, instead of waiting for the resumed turn to
      // finish and emit its terminal refresh.
      onOwnerActivityRef.current?.()
      if (questionId) setLiveQuestionId(prev => prev === questionId ? null : prev)
      // A composer send may have discovered this hidden question through the
      // backend's 409 guard. Its recovery notice is stale once the answer
      // commits; the preserved draft itself remains untouched.
      setSendFailure(null)
      return true
    } catch (err) {
      const keepQueued = shouldKeepQueuedAfterSendFailure(err)
      if (keepQueued) {
        // The outbox projects this answer on its own card, not as an accepted
        // answer or a visible user row. Restore the interrupted turn exactly.
        sendingRef.current = wasSending
        setSending(wasSending)
        setServerRunningState(wasServerRunning)
        dispatchQuestionFollowHandoff({ type: 'cancelled', submission: questionSubmission })
        return { status: 'locally_queued', cid: silentCid }
      }
      // Restore the exact pre-submit turn state. In particular, reset the
      // synchronous ref even when React state was already false; otherwise a
      // failed answer silently blocks every later composer send. A question
      // submitted while a live turn is parked keeps that live turn attached.
      // Deliberately keep the reader anchor: the failed card remains the retry
      // target, and an error-label reflow must not recreate live following.
      dispatchQuestionFollowHandoff({
        type: 'cancelled',
        submission: questionSubmission,
      })
      sendingRef.current = wasSending
      setSending(wasSending)
      setServerRunningState(wasServerRunning)
      requestModelRecovery(err)
      if (isQuestionStateChangedError(err)) {
        // The backend refused this answer because the durable transcript no
        // longer has that open question (for example Stop cancelled it, or a
        // newer question superseded it). Refetch authoritative state rather
        // than keeping the optimistic answer locally. Keep the current card
        // answerable until that read succeeds; a network failure must not turn
        // a retryable stale projection into a disabled card.
        await fetchMessages({ force: true, authoritative: true })
        throw err
      }
      // QuestionCard owns this transient failure notice and retains the
      // selection for retry. Never append an assistant-looking error row here:
      // doing so makes the question no longer be the durable tail, disables
      // its card, and used to erase the saved choice during reconnect.
      throw err
    } finally {
      sendSilentInFlightRef.current = false
    }
  }, [
    streamSend,
    requestModelRecovery,
    cancelQuestionSubmission,
    commitMessages,
    fetchMessages,
    freezeQuestionSubmission,
    pendingQueue.add,
    patchQuestionAnswers,
  ])

  // The chat's open requests as the server holds them now, read once.
  const readOwnerRequests = useCallback(async () => {
    const data = await jsonOrThrow(await api.chats.runtime(chatId, { timeoutMs: CHAT_FETCH_TIMEOUT_MS }), 'Runtime refresh failed')
    const requests = ownerRequestsOf(data)
    if (!chatIdStaleRef.current) {
      applyOwnerProjection(data)
    }
    return requests
  }, [chatId, applyOwnerProjection])

  // Whether the answers sent with `cid` were recorded, from one read of the
  // chat: their record in the transcript (drawn now) or their continuation
  // still queued; null when that is not known (no cid, a chat left
  // meanwhile; a failed read throws). The read's owner projection is
  // applied as any read's is.
  const readAnswersRecorded = useCallback(async cid => {
    if (!cid) return null
    const data = await jsonOrThrow(await apiFetch(`${chatPath(chatId)}?limit=20&compact=1`, { timeoutMs: CHAT_FETCH_TIMEOUT_MS }), 'Chat refresh failed')
    if (chatIdStaleRef.current) return null
    applyOwnerProjection(data)
    const { record, saved } = answersSavedAs(data, cid)
    if (record) commitMessages(prev => insertMessageBatchByTs(prev, [record]))
    return saved
  }, [chatId, applyOwnerProjection, commitMessages])

  // Answers to some of the open requests, through their own endpoint. The
  // hidden continuation they wrote joins the transcript (as the answered
  // block's record), and a turn they started attaches like a recovered card
  // answer. A refusal as changed keeps the drafts and re-reads the list.
  // The answers on their way are the block's (ownerPinReducer's `sending`)
  // from the press; `fold`: it minimises on the press, unless the owner is
  // still in an unanswered entry.
  // `pressing`: restarts picked in the same Submit, on their way with it.
  const submitOwnerAnswers = useCallback(async (body, { fold = true, pressing = [] } = {}) => {
    // A turn the answers start lands at the real tail, as a composer send does.
    // Awaited only from a detached window: an attached Submit folds in the
    // press's own frame.
    if (hasUnloadedNewerRef.current) {
      const latestFailure = await installLatestBeforeSend()
      if (latestFailure) throw new Error(latestFailure)
    }
    // Before the commit that folds the unanswered entries: the hold on the
    // entry worked in ends, so a reader at the bottom stays there, following.
    // A held tail keeps its hold until the reply this answer starts renders.
    const goingOut = [...body.answers.map(item => item.request_id), ...pressing]
    const tailSubmission = endEntryHoldForSubmit({ folds: fold })
    const responseKey = tailSubmission ? `owner-answers:${body.cid}` : null
    if (tailSubmission) {
      dispatchOwnerAnswerFollowHandoff({ type: 'submitted', submission: tailSubmission, questionKey: responseKey })
    }
    dispatchOwnerPin({ type: 'send', ids: goingOut, folds: fold })
    const streamedAtPress = isStreamingRef.current
    let data
    try {
      data = await jsonOrThrow(await api.chats.ownerAnswers(chatId, {
        ...body, answer_site_run_id: ownerBlockClaimRef.current || undefined,
      }), 'Answers failed')
    } catch (error) {
      if (error?.code === 'request_changed') void readOwnerRequests().catch(() => {})
      else {
        // No answer came back (a restart's drain, a dropped connection): the
        // answers may have landed. The chat is read once, while they are
        // still drawn as sent. Only the answers' own record (this Submit's
        // cid, in the transcript or queued behind a running turn) shows they
        // were recorded (`answersRecorded`); that read's record is drawn for
        // them at once. Requests that merely closed (another tab, the agent)
        // prove nothing, so without the record they come back unsent, with
        // the error. A read that found no record says they were not saved
        // (`answersNotRecorded`); a failed read leaves that unknown.
        await noteLostAnswers(error, () => readAnswersRecorded(body.cid))
      }
      dispatchOwnerPin({ type: 'sent' })
      if (tailSubmission) dispatchOwnerAnswerFollowHandoff({ type: 'cancelled', submission: tailSubmission })
      throw error
    }
    // Accepted: the record, the new list and the turn it starts land in this
    // one commit, the record where the entries being sent were. Local state,
    // so it is ended even for a pane hidden meanwhile. The newer list is
    // applied there too (versioned, so never over a newer one): the answered
    // requests never read as open on return, whose reads bring the record.
    dispatchOwnerPin({ type: 'sent' })
    applyOwnerProjection(data)
    // Queued behind a running turn, or in the transcript already: either way a
    // read from before this commit must not take the record away.
    const rows = startedMessagesFromResponse(data) || []
    setOwnerSavedAnswers(kept => savedAnswerRecords(kept, { pending_messages: rows }))
    // Only a turn this answer started has a reply here to follow; a queued
    // answer's reply begins in a later turn, so a held tail stays held.
    if (tailSubmission) {
      const followsResponse = data.status === 'started' && !chatIdStaleRef.current
      dispatchOwnerAnswerFollowHandoff({ type: followsResponse ? 'accepted' : 'cancelled', submission: tailSubmission })
    }
    if (chatIdStaleRef.current) return data
    // A waiting answer joins the transcript when its own turn starts; until
    // then it is in the queue, as the next read lists it. A slow response can
    // come after that turn started: its row is in the transcript already.
    if (data.status === 'queued') {
      for (const row of rows) {
        if (!messagesRef.current.some(message => message.cid === row.cid)) pendingQueue.add({ ...row, queued: true, serverTs: true })
      }
    } else if (rows.length) commitMessages(prev => appendMessageBatch(prev, rows))
    if (data.status === 'started') {
      onMessageStartRef.current?.()
      sendingRef.current = true
      setSending(true)
      setServerRunningState(true)
      // The turn's own start signal can come before this response. No turn ran
      // when the answers were saved, so words streamed since the press are its
      // reply: attaching again would take them away until they are replayed.
      if (!streamedAtPress && isStreamingRef.current && latestItemsRef.current.length > 0) {
        if (responseKey) handleQuestionResponseStart(responseKey)
      } else {
        bridgeHook.markBridged()
        activeAssistantDataKeyRef.current = null
        attachStartedTurn({ responseKey })
      }
    }
    // Started or queued behind the running turn: followed as a picked answer is.
    if (data.status === 'started' || data.status === 'queued') resumeFollowAfterEntryAnswer()
    onOwnerActivityRef.current?.()
    return data
  }, [chatId, applyOwnerProjection, commitMessages, readOwnerRequests, readAnswersRecorded, attachStartedTurn, bridgeHook, setServerRunningState, resumeFollowAfterEntryAnswer, endEntryHoldForSubmit, pendingQueue.add,
    hasUnloadedNewerRef, installLatestBeforeSend, isStreamingRef, latestItemsRef, handleQuestionResponseStart])

  // What the owner typed or attached for a request closed under them (by
  // another tab or participant, or the agent) joins the message box, after
  // what is already there; focus follows only from the entry they were in.
  const pendingFilesRef = useRef(pendingFiles)
  pendingFilesRef.current = pendingFiles
  const rescueOwnerDraft = useCallback(({ text, files, focus }) => {
    if (chatIdStaleRef.current) return
    if (text) appendToComposer(text)
    if (files?.length) {
      // The block's upload chips become the composer's: same chat, same uploads.
      restoreFiles([...pendingFilesRef.current, ...files.map(({ group: _group, ...file }) => ({ ...file, objectUrl: null }))])
    }
    if (focus) inputRef.current?.focus()
  }, [appendToComposer, restoreFiles])

  // Mute or unmute the open requests at the revisions shown. Only whether
  // they need the owner changes (the drawer's marker follows the server's
  // owner-input event); the block itself is the same.
  const muteOwnerRequests = useCallback(async ({ muted, requests }) => {
    const data = await jsonOrThrow(await api.chats.ownerMute(chatId, {
      muted, requests: requests.map(request => ({ request_id: request.id, revision: request.revision })),
    }), 'Mute failed')
    if (!chatIdStaleRef.current) applyOwnerProjection(data)
    return data
  }, [chatId, applyOwnerProjection])

  // Restart now on one restart request. Sent once: after a failure the chat
  // is read once and the block says whether the press was recorded, is still
  // offered, or is no longer offered; it is never resent by itself.
  const pressOwnerRestart = useCallback(async ({ request }) => {
    try {
      // Like answers, it claims the reply the block is pinned at, if it is.
      const data = await jsonOrThrow(await api.chats.ownerRestart(chatId, request.id, request.revision, {
        answerSiteRunId: ownerBlockClaimRef.current || undefined,
      }), 'Restart failed')
      if (!chatIdStaleRef.current) applyOwnerProjection(data)
      onOwnerActivityRef.current?.()
      return data
    } catch (error) {
      error.pressOutcome = await readOwnerRequests().then(
        requests => restartPressOutcome(requests, request, error),
        () => 'offered',
      )
      throw error
    }
  }, [chatId, applyOwnerProjection, readOwnerRequests])

  const {
    preparing: preparingCompaction, compactionProgress,
    runCompactCommand, continueCompaction, stopCompactCommand, stopComposerWork,
  } = useCompactCommands({
    chatId, provisionalNewChat, hidden, compactionAvailable: canCondense, serverCompactingKind,
    activationSettledRef, inputValueRef, setComposerInput, setSendFailure, fetchMessages,
    stopTurn: handleStop,
    // /context measures the parts on demand with a short-lived cache; a
    // completed compaction makes that snapshot wrong, so drop it.
    onCompacted: compactedChatId => queryClient.invalidateQueries({
      queryKey: chatQueries.keys.contextSizes(compactedChatId),
    }),
  })

  const sideQuestions = useSideQuestion({
    chatId,
    // The added row is the server's; read it back like any transcript write.
    onAdded: () => fetchMessages({ force: true }),
  })

  const { dispatchMobiusChatCommand } = useChatCommands({
    chatId, chatInfo, projectId, provisionalNewChat, onNewChatCommand, runCompactCommand, sideQuestions,
    setSendFailure, setComposerInput, inputValueRef,
    openContextPanel: () => showPanel('context'),
  })

  const branchFromReply = useCallback(
    throughId => onBranchChat(chatId, throughId),
    [onBranchChat, chatId],
  )

  // An earlier message sent again from history (`fromHistory`, ChatInputBar
  // contract 8) goes without the composer's attached files: they belong to the
  // draft set aside behind it, so they stay in the composer.
  function composerSendFiles(fromHistory) {
    return fromHistory ? { attachments: [] } : {}
  }

  function handleSubmit(e, { fromHistory = false } = {}) {
    e.preventDefault()
    if (isProviderSwitchBlocking(chatId)) return
    // During an early reveal (a no-cache open presented before the runtime
    // settles) the brain is interactive but the chat is not ready to receive a
    // turn yet; ignore a send until activation settles a moment later. After a
    // failed activation, Send retries it now instead (see activationFailed).
    if (!activationSettled) {
      if (activationFailed) retryActivation()
      return
    }
    if (needsModelSelection({ showPicker, chatInfo })) {
      setModelSelectionRequest(request => request + 1)
      return
    }
    const composed = input.trim()
    if (dispatchMobiusChatCommand(composed)) return
    doSend(composed, composerSendFiles(fromHistory))
  }

  async function handleProvisionalNewChatSubmit(e) {
    e.preventDefault()
    const composed = input.trim()
    if (!provisionalNewChat || newChatSession?.submitted || !composed) return
    if (dispatchMobiusChatCommand(composed)) return
    await settingsSaveTailRef.current
    onNewChatSubmit?.(input)
  }

  function handleSubmitSteer(e, { fromHistory = false } = {}) {
    e.preventDefault()
    if (isProviderSwitchBlocking(chatId)) return
    if (needsModelSelection({ showPicker, chatInfo })) {
      setModelSelectionRequest(request => request + 1)
      return
    }
    if (submitSteerInFlightRef.current) return
    const composed = input.trim()
    if (dispatchMobiusChatCommand(composed)) return
    submitSteerInFlightRef.current = true
    void doSend(input.trim(), { directSteer: true, ...composerSendFiles(fromHistory) })
      .finally(() => { submitSteerInFlightRef.current = false })
  }

  const handleStopFollowing = useCallback(async (dependencyId) => {
    const res = await apiFetch(`/chat-waits/dependencies/${encodeURIComponent(dependencyId)}/withdraw`, {
      method: 'POST', timeoutMs: CHAT_FETCH_TIMEOUT_MS,
    })
    if (!res.ok) {
      let data = null
      try { data = await res.json() } catch { /* use the fallback below */ }
      throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not stop following. Try again.')
    }
    // No optimistic deletion: the committed result/history and remaining Goal
    // ownership arrive together, including Resume when no handoff remains.
    await fetchMessages({ force: true, authoritative: true })
  }, [fetchMessages])

  // Goal clearing is lifecycle control, never chat content. The rail confirms
  // first, then this exact-id request dismisses completed work without
  // interrupting its final response; unfinished Goals still stop through the
  // same control path without entering the pending-message transport.
  const handleClearGoal = useCallback(async (item) => {
    const goalId = item?.goalId
    if (!goalId || goalClearInFlightRef.current) return
    goalClearInFlightRef.current = true
    setGoalClearError('')
    try {
      const res = await apiFetch(`${chatPath(chatId)}/goal`, {
        method: 'DELETE',
        body: JSON.stringify({ goal_id: goalId }),
        timeoutMs: CHAT_FETCH_TIMEOUT_MS,
      })
      let data = null
      try { data = await res.json() } catch { /* status remains authoritative */ }
      if (!res.ok) {
        const detail = typeof data?.detail === 'string'
          ? data.detail
          : data?.detail?.message
        throw new Error(detail || 'Could not clear this Goal.')
      }
      if (goalPresentationRef.current?.id === String(goalId)) {
        setGoalState(null)
      }
    } catch (err) {
      setGoalClearError(err?.message || 'Could not clear this Goal.')
    } finally {
      goalClearInFlightRef.current = false
    }
  }, [chatId, setGoalState])

  const acceptResume = useCallback((result) => {
    const rows = startedMessagesFromResponse(result)
    if (rows) commitMessages(previous => appendMessageBatch(previous, rows))
    if (result?.status === 'started' || result?.running === true) {
      promotedRef.current = false
      setSending(true)
      sendingRef.current = true
      setServerRunningState(true)
      onMessageStartRef.current?.()
    }
  }, [commitMessages, setServerRunningState])
  const refreshResume = useCallback(() => {
    void fetchMessages({ force: true, authoritative: true })
  }, [fetchMessages])
  // The saved frame's recovery run, Goal revision and liveness are not
  // runtime truth: Resume (transcript and Goal rail) waits for activation.
  const resumeBlocked = useCallback(() => (
    !activationSettledRef.current
    || isProviderSwitchBlocking(chatId) || sendingRef.current || serverRunningRef.current
  ), [chatId])
  const helperDelegationId = chatInfo?.helper_delegation_id || null
  const helperParentChatId = chatInfo?.helper_parent_chat_id || null
  const sendResume = useCallback(async (text, attachments, options) => {
    // Like doSend: the resumed turn's rows and stream belong at the real
    // tail, so a window detached from the latest message installs it first.
    const latestFailure = await installLatestBeforeSend()
    if (latestFailure) throw new Error(latestFailure)
    // The accepted Resume collapses its card; keep the reader's text still.
    holdForResume()
    const request = { chatId: String(chatId) }
    resumeRequestRef.current = request
    try {
      return await sendRecoveryResume({
        helperDelegationId, settingsSaved, request: apiFetch, send: sendAfterSettingsSaved,
      }, text, attachments, options)
    } finally {
      if (resumeRequestRef.current === request) resumeRequestRef.current = null
    }
  }, [
    chatId, helperDelegationId, sendAfterSettingsSaved, settingsSaved,
    installLatestBeforeSend, holdForResume,
  ])
  const { resume: handleResume, state: resumeState } = useResume({
    chatId,
    runId: recoveryRunId,
    send: sendResume,
    onAccepted: acceptResume,
    onRefresh: refreshResume,
    blocked: resumeBlocked,
  })
  // A provider refusal, usage limit or credits pause is answered by changing
  // the request, not by retrying it: the card reuses the composer's model
  // picker, and a refusal also the /compact handoff. Stable references keep
  // MsgContent's memo intact.
  const runCompactCommandRef = useRef(null)
  runCompactCommandRef.current = runCompactCommand
  const handleChooseModel = useCallback(() => {
    setModelSelectionRequest(request => request + 1)
  }, [])
  const handleRefusalFreshSession = useCallback(() => {
    void runCompactCommandRef.current?.('', null)
  }, [])
  // The fresh session is the /compact handoff, which the server reserves for
  // the owner's lifecycle control (or an embed holding `chat:lifecycle`): any
  // other chat embed has no manual compaction and a shared-workspace guest is
  // refused, so neither is offered the button.
  const canStartFreshSession = canStartRefusalFreshSession({ embedded: !canCondense })
  const canContinueAnyway = canContinuePastResourceFloor({ embedded })
  // Cancel one queued message via DELETE. Keep reconciliation scoped to that
  // CID: full queue snapshots can arrive out of order when two rows are
  // cancelled quickly and would otherwise resurrect a sibling cancellation.
  // One chain per message (queuedEditOrder): the cancellation waits out
  // in-flight edits, whose late responses could otherwise put the row back,
  // and an edit opened during a slow cancellation waits for its outcome
  // instead of racing the DELETE.
  const handleCancelPending = useCallback((cid) => queuedEditOrder.run(cid, async () => {
    const currentQueue = pendingQueue.pendingMessagesRef.current
    const cancelledIndex = currentQueue.findIndex(row => cidOf(row) === cid)
    const cancelledRow = cancelledIndex >= 0 ? currentQueue[cancelledIndex] : null
    if (cancelledRow?.recoveryAvailable) {
      const result = await discardRejectedIntent(cid, { chatId, principalKey: outboxPrincipalKey(getToken()) })
      if (result.status === 'discarded') forgetSendIntent({ cid })
      else setSendFailure('Couldn’t discard this local copy. It is still kept on this device.')
      return
    }
    const local = await cancelLocalIntent(cid, { chatId, principalKey: outboxPrincipalKey(getToken()) })
    if (local.status === 'cancelled') {
      pendingQueue.cancelByCid(cid)
      forgetSendIntent({ cid })
      return
    }
    if (local.status === 'unavailable') {
      setSendFailure('Couldn’t save the cancellation on this device. Your queued message is unchanged.')
      return
    }
    // A pre-upgrade tab can hold a replay snapshot without a dispatch claim.
    // Do not let a server cancellation overtake that unconfirmed replay.
    if (local.reason === 'replay_busy' || local.reason === 'replay_lock_unavailable') {
      setSendFailure('Delivery is not confirmed yet. Try cancelling after delivery is confirmed.')
      return
    }
    // localOnly describes presentation, not proof a POST never happened. An
    // uncertain/server-owned message must be cancelled at its actual owner.
    const queueWrite = queuedSendRequestsRef.current.get(cid)
    if (getDeliveryReadySnapshot() && queueWrite) await Promise.allSettled([queueWrite])
    const currentRow = pendingQueue.pendingMessagesRef.current.find(row => cidOf(row) === cid)
    if ((local.status === 'uncertain' || currentRow?.localOnly) && currentRow?.serverTs !== true) {
      // Background replay has no interactive queueWrite promise. Until exact
      // server state proves admission, DELETE could overtake that POST.
      setSendFailure('Delivery is not confirmed yet. Try cancelling after delivery is confirmed.')
      return
    }
    if (!getDeliveryReadySnapshot()) {
      setSendFailure('Reconnect to confirm cancellation. This message may already have reached Möbius.')
      return
    }
    pendingQueue.cancelByCid(cid)
    // Make replay retirement authoritative before asking the server to cancel
    // the queue row. A failed state transition restores the UI and stops here;
    // otherwise a later automatic replay could resurrect work the owner just
    // cancelled. Physical IndexedDB deletion is only best-effort compaction.
    const retired = await retireIntent(cid, { chatId, outcome: 'cancelled' })
    if (!retired) {
      pendingQueue.restoreByCid(cancelledRow, cancelledIndex)
      return
    }
    forgetSendIntent({ cid })
    try {
      const res = await apiFetch(`${chatPath(chatId)}/pending/${encodeURIComponent(cid)}`, {
        method: 'DELETE',
        timeoutMs: CHAT_FETCH_TIMEOUT_MS,
      })
      const data = await jsonOrThrow(res, 'Queued-message cancellation failed')
      pendingQueue.cancelByCid(cid, { revision: data.pending_revision })
    } catch {
      // A failed response is ambiguous: the DELETE may still have committed.
      // Read server truth, but restore only this operation's row so an older
      // response cannot overwrite unrelated queue mutations.
      try {
        const res = await apiFetch(
          `${chatPath(chatId)}/runtime`,
          { timeoutMs: CHAT_FETCH_TIMEOUT_MS },
        )
        const data = await jsonOrThrow(res, 'Queue refresh failed')
        const serverQueue = Array.isArray(data.pending_messages) ? data.pending_messages : []
        const serverIndex = serverQueue.findIndex(row => cidOf(row) === cid)
        if (serverIndex >= 0) {
          const serverRow = serverQueue[serverIndex]
          pendingQueue.restoreByCid({
            ...serverRow,
            cid: cidOf(serverRow),
            queued: true,
            serverTs: true,
          }, serverIndex)
        }
      } catch {
        // Both the mutation and its authoritative read are inconclusive. Put
        // back only this row, preserving any newer queue changes made while
        // the two requests were pending.
        pendingQueue.restoreByCid(cancelledRow, cancelledIndex)
        setSendFailure('Cancellation couldn’t be confirmed. This message may still be queued in Möbius; reconnect to check.')
      }
    }
  }), [chatId, pendingQueue, queuedEditOrder, setSendFailure])

  const handleRetryRejected = useCallback(async cid => {
    const result = await retryRejectedIntent(cid, { chatId, principalKey: outboxPrincipalKey(getToken()) })
    if (result.status !== 'queued') setSendFailure('Couldn’t retry yet. Your message is still kept on this device.')
  }, [chatId, setSendFailure])

  const updateQueuedContent = useCallback(async (cid, content, chips) => {
    // The message's own files stay unless taken off; only added ones are sent.
    const added = chips.filter(chip => !chip.saved)
    const queuedRow = () => pendingQueue.pendingMessagesRef.current.find(row => cidOf(row) === cid)
    const removed = removedQueuedFileKeys(cid, queuedRow()?.attachments)
    const { attachments, files } = chatAttachmentPayload(added)
    const local = await editLocalIntent(cid, {
      chatId, principalKey: outboxPrincipalKey(getToken()), content, attachments, files, removed,
    })
    if (local.status === 'saved') return 'saved'
    if (local.status === 'unsupported') return 'context_pending'
    if (local.reason === 'replay_busy' || local.reason === 'replay_lock_unavailable') return 'confirming'
    if (local.status === 'unavailable' || local.status === 'invalid') return 'error'
    // Let any in-flight enqueue for this cid settle first, so we PATCH a row
    // the server already knows about rather than racing its POST.
    const queueWrite = queuedSendRequestsRef.current.get(cid)
    if (getDeliveryReadySnapshot() && queueWrite) await Promise.allSettled([queueWrite])
    const currentRow = queuedRow()
    if ((local.status === 'uncertain' || currentRow?.localOnly) && currentRow?.serverTs !== true) return 'confirming'
    if (!getDeliveryReadySnapshot()) return 'waiting'
    // Its upload renamed files while this save waited: a removal could now name
    // another one, so the owner sees the new list before anything is removed.
    if (removed.length && !removedQueuedFileKeys(cid, currentRow?.attachments).length) return 'attachment_error'
    try {
      if (files.length) {
        const uploaded = await uploadStagedFiles(chatId, files)
        if (!uploaded.attachments) return 'attachment_error'
        const localChips = added.filter(chip => chip.status === 'deferred')
        markQueuedEditFilesUploaded(new Map(localChips.map((chip, index) => [chip.id, uploaded.attachments[index]])))
        attachments.push(...uploaded.attachments)
        if (!getDeliveryReadySnapshot()) return 'waiting'
      }
      const addAttachments = attachments.map(attachment => attachment.name)
      const removeAttachments = removed.map(attachmentKeyName)
      const res = await apiFetch(
        `${chatPath(chatId)}/pending/${encodeURIComponent(cid)}`,
        {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            content,
            ...(addAttachments.length ? { add_attachments: addAttachments } : {}),
            ...(removeAttachments.length ? { remove_attachments: removeAttachments } : {}),
          }),
          timeoutMs: CHAT_FETCH_TIMEOUT_MS,
        },
      )
      const data = await jsonOrThrow(res, 'Queued-message edit failed')
      if (data.updated && Array.isArray(data.pending_messages)) {
        // This edit confirms only its own row, not the pre-cut snapshot of
        // siblings. A concurrent steer must not be undone by that old list.
        const serverMsg = data.pending_messages.find(row => cidOf(row) === cid)
        const has = name => !!serverMsg?.attachments?.some(file => file.name === name)
        if (!addAttachments.every(has)
            || removeAttachments.some(name => has(name) && !addAttachments.includes(name))) {
          return 'attachment_error'
        }
        if (serverMsg) {
          pendingQueue.confirmQueued(cid, { serverMsg, revision: data.pending_revision })
        }
        return 'saved'
      }
      // updated:false — a racing promotion or cancel already pulled this row
      // from the queue, so the edit could not apply. Report it distinctly
      // instead of a phantom success; the normal stream reconcile drops the
      // stale row and the editor explains why.
      return 'gone'
    } catch {
      return 'error'
    }
  }, [chatId, pendingQueue, markQueuedEditFilesUploaded, removedQueuedFileKeys])

  const handleUpdatePending = useCallback((cid, content, chips = []) => (
    queuedEditOrder.run(cid, async () => {
      const result = await updateQueuedContent(cid, content, chips)
      if (result === 'saved' && settleQueuedEditFiles(cid, chips)) return 'saved_more'
      return result
    })
  ), [queuedEditOrder, updateQueuedContent, settleQueuedEditFiles])

  async function handleStop() {
    // Stop interrupts the running turn and nothing else. The server holds
    // the queue for the owner's next send (an empty Send runs it; a new
    // message runs first and the queue follows), so Stop neither snapshots
    // nor resends it and the composer keeps the owner's draft. One Stop at a
    // time; the guard clears in the finally.
    if (handlingStopRef.current) return
    handlingStopRef.current = true
    runEndedDuringStopRef.current = false
    let stopConfirmed = false
    const stoppedTurnOwner = streamTurnOwnerRef.current
    setStopInFlight(true)
    try {
      // Discard any refetch begun before Stop: it could land after the
      // partial is promoted below and overwrite it with older server state.
      // The stream-end refetch is skipped while Stop runs (onStreamEnd).
      fetchGenRef.current += 1
      forgetAllSendIntents()

      let stoppedCleanly = false
      // The latest runtime read after a Stop request that carried the queue.
      let serverQueue = null
      const requestStopOnce = async () => {
        const stopRes = await fetch(apiUrl('/api/chat/stop'), {
          method: 'POST',
          headers: getAuthHeaders({ 'Content-Type': 'application/json' }),
          body: JSON.stringify({ chat_id: chatId }),
          signal: AbortSignal.timeout?.(STOP_REQUEST_TIMEOUT_MS),
        })
        let data = null
        if (stopRes.ok) {
          // stop_chat returns {stopped: false} when the SDK interrupt
          // timed out — the runner is still alive. We must NOT tear
          // down local state, because the run has not ended. Leave the
          // stream attached so the user can retry. Likewise, a non-OK /
          // missing response is NOT success: keeping Stop visible is safer
          // than pretending the turn halted while the backend runs on.
          try {
            data = await stopRes.json()
          } catch { /* non-JSON body — legacy success if HTTP itself was OK */ }
        }
        return stopRequestSucceeded({ responseOk: stopRes.ok, data })
      }
      const confirmStopIdle = async () => {
        try {
          let data = null
          let closing = false
          for (const readDelayMs of STOP_CLOSE_READS_MS) {
            if (readDelayMs > 0) await delay(readDelayMs)
            const res = await apiFetch(`${chatPath(chatId)}/runtime`, { timeoutMs: 5000 })
            if (!res.ok) return { failed: true, running: null }
            data = await res.json()
            // The runner is gone but its run is not closed yet (STOP_CLOSE_READS_MS).
            closing = data?.running === false && data?.run_status === 'running'
            if (!closing || chatIdStaleRef.current) break
          }
          // The run's close moved the block's site to the stopped reply: take
          // it from the read that confirms the stop, so the block returns
          // there, not briefly at the previous site.
          // Still closing past the reads: stopped all the same, the site not taken.
          if (data?.running === false && !closing && !chatIdStaleRef.current) applyOwnerProjection(data)
          return {
            failed: false, running: data?.running,
            pending: data?.pending_messages, revision: data?.pending_revision,
          }
        } catch {
          return { failed: true, running: null }
        }
      }
      for (const retryDelayMs of STOP_RETRY_DELAYS_MS) {
        if (retryDelayMs > 0) await delay(retryDelayMs)
        let requestSucceeded = false
        try {
          requestSucceeded = await requestStopOnce()
        } catch {
          requestSucceeded = stopRequestSucceeded({ fetchFailed: true })
        }
        if (!requestSucceeded) {
          stoppedCleanly = false
          break
        }
        const confirmation = await confirmStopIdle()
        if (Array.isArray(confirmation.pending)) serverQueue = confirmation
        stoppedCleanly = stopConfirmedIdle({
          stopSucceeded: requestSucceeded,
          confirmRunning: confirmation.running,
          confirmFailed: confirmation.failed,
        })
        if (stoppedCleanly) break
        if (!shouldRetryStopAfterConfirm({
          requestSucceeded,
          confirmRunning: confirmation.running,
          confirmFailed: confirmation.failed,
        })) {
          break
        }
      }

      // The server settles the queue (owner rows held, other rows dropped)
      // before it interrupts the turn, so it has settled it even when the
      // interrupt failed. Show its queue either way: an idle one lets the
      // composer offer to send the held rows, and a turn still running must
      // not keep promising rows that no longer send after it.
      if (!serverQueue) serverQueue = await confirmStopIdle()
      if (Array.isArray(serverQueue.pending)) {
        pendingQueue.hydrate(serverQueue.pending, { revision: serverQueue.revision })
      }
      // The SDK interrupt timed out (handle.stop()'s 2s bound — see
      // claude_sdk_runner.stop): the runner is still alive and the backend
      // left the registry entry + broadcast intact for the runner's own
      // teardown. Keep the stream attached.
      if (!stoppedCleanly) return
      dispatchQuestionFollowHandoff({ type: 'cancelled' })
      dispatchOwnerAnswerFollowHandoff({ type: 'cancelled' })
      disconnect({ clearStreaming: true })
      promoteStreamToMessages()
      setSending(false)
      setServerRunningLocalState(false)
      // Stop ended the run, whoever started it. Its end signal, if it came
      // while the Stop ran, was left to this (reconcileExternalActivity).
      externalClaimedRunRef.current = false
      retireStoppedStreamSnapshot(stoppedTurnOwner)
      // Stop has now been confirmed idle by server truth. Retire the durable
      // question barrier in both mounted state and the warm activation cache;
      // failed/timed-out Stop paths return above and intentionally retain it.
      setLiveQuestionId(null)
      const currentGoal = goalPresentationRef.current
      const pausedGoal = currentGoal
        ? { ...currentGoal, status: 'paused', resumable: true }
        : null
      setGoalPresentationLocalState(pausedGoal)
      updateChatRuntimeCache(
        queryClient,
        chatMessagesQueryKey(chatId),
        {
          running: false,
          pending_question_id: null,
          goal: pausedGoal,
        },
      )
      setSendFailure(null)
      // Sync sendingRef now: an empty Send right after Stop reads it before
      // the next render mirrors the state.
      sendingRef.current = false
      onStreamEnd?.({ continues: false })
      stopConfirmed = true
    } finally {
      handlingStopRef.current = false
      setStopInFlight(false)
    }
    if (stopConfirmed && runEndedDuringStopRef.current) await settleRunEndedDuringStop()
  }

  // A run's end signal came while a Stop ran, and the Stop read only the
  // runtime for it. With the Stop's ownership given up (later signals take the
  // normal path), read the run's state afresh, not from the Stop's last
  // confirmation, which the close may have crossed: once the run is closed,
  // take its saved reply. A run still closing announces its end again.
  async function settleRunEndedDuringStop() {
    runEndedDuringStopRef.current = false
    try {
      const res = await apiFetch(`${chatPath(chatId)}/runtime`, { timeoutMs: 5000 })
      if (!res.ok || chatIdStaleRef.current) return
      const runtime = await res.json()
      if (runtime?.running === false && runtime?.run_status !== 'running') {
        await fetchMessages({ force: true, authoritative: true })
      }
    } catch { /* the run's own close signal refreshes the transcript */ }
  }

  // Send with an empty composer while a Stop holds the queue: start the next
  // turn from the queued messages, the same combined turn the queue would
  // normally drain into. The server owns the queue; this only asks it to run.
  const sendQueueInFlightRef = useRef(false)
  async function handleSendQueue() {
    if (!activationSettledRef.current) {
      if (activationFailed) retryActivation()
      return
    }
    if (sendQueueInFlightRef.current || sendingRef.current || isStreamingRef.current
      || isProviderSwitchBlocking(chatId)) return
    sendQueueInFlightRef.current = true
    setSendFailure(null)
    try {
      // Like doSend: the started rows belong at the real tail.
      const latestFailure = await installLatestBeforeSend()
      if (latestFailure) {
        setSendFailure(latestFailure)
        return
      }
      const result = await sendAfterSettingsSaved('', undefined, { continuation: 'queue' })
      // Accepted (started or queued behind other work): the server released
      // every hold, including rows this turn did not start.
      if (result?.status === 'started' || result?.status === 'queued') {
        pendingQueue.releaseHolds()
      }
      if (result?.status !== 'started') {
        fetchMessages({ force: true, authoritative: true })
        return
      }
      adoptStartedQueueTurn(result)
    } catch (err) {
      if (!requestModelRecovery(err)) setSendFailure(queueSendFailureMessage(err))
      fetchMessages({ force: true, authoritative: true })
    } finally {
      sendQueueInFlightRef.current = false
    }
  }

  // Re-entry guard for handleSteer, peer of handlingStopRef. Two rapid
  // taps on the fast-forward button would otherwise both snapshot the
  // same queue and both POST a force_steer for the same cids → the second
  // POST's consume_pending_cids no longer matches pending (the first
  // already consumed them) and comes back not_steered, but the optimistic
  // double-fire is still wasteful. Synchronous flip at entry, cleared in
  // finally.
  const handlingSteerRef = useRef(false)
  const [steerBusy, setSteerBusy] = useState(false)

  // STEER (fast-forward): inject the queued messages into the LIVE turn
  // at the next natural boundary, instead of hard-stopping (handleStop)
  // or waiting for turn-end (the default queue drain). It has a re-entry
  // guard and snapshots before its await, and never interrupts the running
  // turn. The backend force-steers (bypassing the
  // steer_enabled opt-in) for BOTH providers; the rows render inline when the
  // `steered_into_turn` SSE event reports the transcript split (onSteeredIntoTurn
  // above), and THAT is when they leave the local tray. Until the cut lands the
  // rows stay durably queued but presentation-reserved.
  // The shared force-steer core: given serverTs-CONFIRMED queue rows (in
  // queue order), reserve them from further queue actions, POST one
  // force_steer selecting them by cid, and reconcile the accepted cut. The
  // durable rows stay in pendingQueue until the backend commits the transcript
  // cut; only their tray presentation is hidden in that window. A rejected
  // request releases the reservation and shows the unchanged queue again.
  async function steerRows(steerRowsList, { pressIntent = null } = {}) {
    // A Stop that has already begun is ending the turn a steer would target.
    if (handlingStopRef.current) return
    // Until the activation read settles, the turn and queue shown may be saved
    // ones. Read here, after the callers' waits, so an early tap still counts.
    if (!liveControlsReady(activationPhaseRef.current, activationSettledRef.current).stop) return
    // The steered rows leave the tray on the live stream's split event, which
    // only an attached window receives.
    const latestFailure = await installLatestBeforeSend()
    if (latestFailure) {
      setSendFailure(latestFailure)
      return
    }
    await steerRowsImpl(steerRowsList, pressIntent)
  }

  // Where the reader was when they pressed Fast-forward decides whether the
  // steered row goes to the top. Read it before any wait: a live reply keeps
  // growing under a held view while the queued row's save settles.
  function readSteerPressIntent(cid) {
    if (!cid) return null
    return {
      cid,
      intent: readSendIntent({
        isFirstUserMsg: isFirstVisibleUserMessage(),
        previousIntent: sendIntentByCidRef.current.get(cid) || null,
      }),
    }
  }

  async function steerRowsImpl(steerRowsList, pressIntent = null) {
    const steerTexts = steerRowsList
      .map(m => (m.content || '').trim())
      .filter(Boolean)
    const content = steerTexts.join('\n\n')
    const consumePendingCids = steerRowsList.map(m => cidOf(m))
    // De-dupe attachments by name.
    const seenNames = new Set()
    const attachments = []
    for (const m of steerRowsList) {
      for (const a of (m.attachments || [])) {
        if (a && a.name && !seenNames.has(a.name)) {
          seenNames.add(a.name)
          attachments.push(a)
        }
      }
    }
    if (!hasSendablePayload(content, attachments)) return

    const steerCid = consumePendingCids[0] || null
    let explicitSteerIntent = null
    let previousSendIntent = null
    try {
      previousSendIntent = sendIntentByCidRef.current.get(steerCid) || null
      // Preserve the press-time (else queue-time) intent through the waits and
      // tray reflow. The controller replaces it after real reader movement and
      // retires any older gesture settlement.
      explicitSteerIntent = captureSendIntent({
        isFirstUserMsg: isFirstVisibleUserMessage(),
        previousIntent: pressIntent?.cid === steerCid
          ? pressIntent.intent
          : previousSendIntent,
      })
      cancelOlderPage()
      rememberSendIntent(steerCid, explicitSteerIntent)
      // Queue-only sends deliberately retain mobile focus. Remember a touch
      // fast-forward's focus/draft now, but do not blur yet: the authoritative
      // cut must render and pin the steered row before keyboard geometry
      // changes. Both composer and per-row steer actions share this path.
      const inputEl = inputRef.current
      steerKeyboardDismissRequestRef.current = null
      if (isTouchPrimary() && document.activeElement === inputEl) {
        steerKeyboardDismissRequestRef.current = {
          chatId: String(chatId),
          cid: steerCid,
          draft: inputValueRef.current,
        }
      }
      // The queued tray is part of the footer height. Reserve these rows from
      // presentation before the request so the tray closes once, at the
      // deliberate steer action. The records remain in pendingQueue until the
      // authoritative cut, which keeps Stop/reconnect recovery honest while a
      // provider cut is deferred.
      landSentMessage(steerCid, { intent: explicitSteerIntent })
      pendingQueue.reserveForSteer(consumePendingCids)
      setTraySteerCid(steerCid)
      const result = await streamSend(content, attachments, {
        forceSteer: true,
        consumePendingCids,
        steeredMessages: steerRowsList.map(m => ({
          ts: m.ts,
          cid: cidOf(m),
          content: m.content || '',
          ...(m.attachments ? { attachments: m.attachments } : {}),
        })),
      })
      if (result?.status === 'steered') {
        // The handle owns provider settlement. Keep accepted rows reserved
        // (and therefore out of the tray) until onSteeredIntoTurn retires
        // them at the authoritative cut.
        // This can expose the row's already-durable enqueue recency
        // immediately. The later steered_into_turn event refreshes again at
        // the authoritative transcript cut, when steer recency itself moves.
        onOwnerActivityRef.current?.()
      }
      if (result?.status !== 'steered') {
        if (steerKeyboardDismissRequestRef.current?.cid === steerCid) {
          steerKeyboardDismissRequestRef.current = null
        }
        restoreReplacedSendIntent(
          steerCid,
          explicitSteerIntent,
          previousSendIntent,
        )
        pendingQueue.releaseSteerReservation(consumePendingCids)
      }
      // not_steered (the turn closed between the gate and the POST) or any
      // other status: release the unchanged queue back to the tray and let it
      // drain at turn-end.
    } catch {
      if (steerKeyboardDismissRequestRef.current?.cid === steerCid) {
        steerKeyboardDismissRequestRef.current = null
      }
      restoreReplacedSendIntent(
        steerCid,
        explicitSteerIntent,
        previousSendIntent,
      )
      pendingQueue.releaseSteerReservation(consumePendingCids)
      // Network/POST error — show the unchanged queue for the turn-end drain.
    }
  }

  // STEER (fast-forward): inject the queued messages into the LIVE turn
  // at the next natural boundary, instead of hard-stopping (handleStop)
  // or waiting for turn-end (the default queue drain). It has a re-entry
  // guard and snapshots before its await, and never interrupts the running
  // turn. The backend force-steers (bypassing the
  // steer_enabled opt-in) for BOTH providers; the rows render inline when the
  // `steered_into_turn` SSE event reports the transcript split (onSteeredIntoTurn
  // above), and THAT is when they leave the local tray. Both providers defer
  // the cut until their live handle settles delivery.
  async function handleSteer() {
    if (handlingSteerRef.current) return
    const pressIntent = readSteerPressIntent(
      cidOf(pendingQueue.getSteerCandidates()[0] || {}),
    )
    handlingSteerRef.current = true
    setSteerBusy(true)
    try {
      // The UI changes Send → Steer in the same render that adds the
      // optimistic queue row. If the owner taps during its persistence
      // round-trip, wait for those exact writes; doSend's continuation
      // confirms/removes each row before this continuation reads the queue.
      const queueWrites = [...queuedSendRequestsRef.current.values()]
      if (queueWrites.length > 0) await Promise.allSettled(queueWrites)
      // Steer the saved text of every row, never the text an edit in flight
      // is replacing.
      await queuedEditOrder.settled()
      const snapshot = pendingQueue.getSteerCandidates()
      // Only server-confirmed entries can be force-steered: the backend
      // reconstructs the durable rows from chat.pending_messages, so an
      // optimistic-only entry whose queue-POST hasn't acked yet is not visible
      // there and its cid selects nothing. We take the simpler-correct option:
      // only steer when EVERY queue candidate is serverTs-confirmed (usePendingQueue
      // sets that flag on the confirmQueued / hydrate paths). The awaited writes
      // above should establish that state, so this is belt-and-suspenders — if a
      // rejected or otherwise stray optimistic entry slips in, bail
      // and leave the queue intact (it drains at turn-end as usual).
      // Before bailing, run one forced runtime reconcile: a mounted mobile
      // client can have visible queued rows whose serverTs flag is stale
      // until focus/new input wakes a fetch. If hydrate confirms them, retry
      // from the now-canonical snapshot in the same tap.
      if (snapshot.length > 0 && !snapshot.every(
        m => typeof m.ts === 'number' && m.serverTs === true,
      )) {
        await reconcileRuntimeState()
      }
      const confirmedSnapshot = pendingQueue.getSteerCandidates()
      const allServerConfirmed = confirmedSnapshot.length > 0 && confirmedSnapshot.every(
        m => typeof m.ts === 'number' && m.serverTs === true,
      )
      if (!allServerConfirmed) return
      await steerRows(confirmedSnapshot, { pressIntent })
    } finally {
      handlingSteerRef.current = false
      setSteerBusy(false)
    }
  }

  // Per-row steer (owner ask, 2026-07-17): the tray's arrow beside a row's
  // cancel-X sends exactly THAT queued message into the live turn, leaving
  // its siblings queued. Same core as the fast-forward button — one cid in
  // consume_pending_cids instead of all of them; the backend already selects
  // pending rows by cid. The arrow renders with the optimistic row. If it is
  // tapped before persistence settles, wait for that row's exact queue write
  // before reading it; the existing reconcile remains the recovery path for
  // a stale mounted client whose local confirmation flag lagged the server.
  async function handleSteerOne(cid) {
    if (handlingSteerRef.current) return
    const pressIntent = readSteerPressIntent(cid)
    handlingSteerRef.current = true
    setSteerBusy(true)
    try {
      const queueWrite = queuedSendRequestsRef.current.get(cid)
      if (queueWrite) await Promise.allSettled([queueWrite])
      // Send the row's saved edit, not the text that edit is replacing: run on
      // the row's chain, so earlier edits settle first and an edit opened
      // during a slow send waits for this steer instead of racing it.
      await queuedEditOrder.run(cid, async () => {
        const findRow = () => pendingQueue.getSteerCandidates().find(m => cidOf(m) === cid)
        let row = findRow()
        if (row && !(typeof row.ts === 'number' && row.serverTs === true)) {
          await reconcileRuntimeState()
          row = findRow()
        }
        if (!row || !(typeof row.ts === 'number' && row.serverTs === true)) return
        await steerRows([row], { pressIntent })
      })
    } finally {
      handlingSteerRef.current = false
      setSteerBusy(false)
    }
  }
  // Re-anchor the scroll mode when the tab returns to the foreground
  // (visibilitychange/pageshow/online) while a turn is active, so a
  // backgrounded-then-resumed streaming chat doesn't snap away from where the
  // user was reading. A chat must return to exactly where it was — never to a
  // NEW tail that grew while hidden, even if it had been following before it
  // left. Returning freezes hold; only a later manual bottom gesture can
  // re-enter FOLLOW_BOTTOM. No-op when the turn isn't active or the tab is hidden.
  // (The fast-forward identity/readiness gates are computed separately below.)
  const turnActive = sending || isStreaming || serverRunning

  // A new turn/reply retires the previous glance before paint, including a
  // silent Resume whose new assistant row has not reached the transcript yet.
  useLayoutEffect(() => {
    if (messageMetaTimerRef.current) clearTimeout(messageMetaTimerRef.current)
    messageMetaTimerRef.current = null
    setVisibleMessageMetaKey(null)
  }, [chatId, turnActive, activeAssistantMessageId, streamAssistantMessageId])

  const handleOpenChanges = useCallback((returnFocus = null) => {
    changesReturnFocusRef.current = returnFocus || document.activeElement
    showPanel('changes')
  }, [showPanel])

  useEffect(() => {
    if (embedded || hidden) return undefined
    const openRequestedChanges = () => {
      if (consumeChatChanges(chatId)) handleOpenChanges()
    }
    const unsubscribe = subscribeChatChanges(chatId, openRequestedChanges)
    openRequestedChanges()
    return unsubscribe
  }, [chatId, embedded, hidden, handleOpenChanges])

  const chatProvider = chatInfo?.provider || null
  // Passive app blocks learn this chat's id from the transcript itself, and
  // re-read their own state when a turn here settles or the tab is shown. A
  // card's ask (`ask-v1`) is sent as the owner's own message in this chat,
  // without touching the composer's draft; doSend resolves to 'duplicate'
  // when the server already had its message id.
  const askSendRef = useRef(null)
  askSendRef.current = (text, { cid }) => doSend(text, { attachments: [], composer: false, cid })
  const appBlockChat = useMemo(() => chatId
    ? createAppBlockChat(chatId, { send: (text, options) => askSendRef.current(text, options) })
    : null, [chatId])
  useEffect(() => {
    if (!appBlockChat || hidden) return undefined
    const onVisible = () => { if (document.visibilityState === 'visible') appBlockChat.refresh('visible') }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [appBlockChat, hidden])
  const wasTurnActiveRef = useRef(turnActive)
  useEffect(() => {
    if (wasTurnActiveRef.current && !turnActive) {
      appBlockChat?.turnSettled()
      if (!hidden && document.visibilityState === 'visible') appBlockChat?.refresh('turn')
      // Only this chat's provider spent allowance. Refreshing every provider
      // on every pane's turn end multiplied reads of rate-limited services.
      if (chatProvider) {
        settingsQueries.providerUsage.invalidate(queryClient, chatProvider)
      }
      chatQueries.usage.invalidate(queryClient, chatId)
      // The settled run now records what the live reading showed; drop the
      // live one only once that record is in, so the gauge never steps back.
      void chatQueries.currentUsage.invalidate(queryClient, chatId)
        .finally(() => setLiveContext(null))
    }
    wasTurnActiveRef.current = turnActive
  }, [chatId, chatProvider, turnActive, queryClient, appBlockChat, hidden])

  useEffect(() => {
    function freezeStreamingReturn(event) {
      if (!shouldFreezeStreamingReturn({
        eventType: event?.type,
        pagePersisted: event?.persisted === true,
        visibilityState: typeof document !== 'undefined'
          ? document.visibilityState
          : 'visible',
        turnActive,
      })) return
      freezeForegroundReturn()
    }

    document.addEventListener('visibilitychange', freezeStreamingReturn)
    window.addEventListener('pageshow', freezeStreamingReturn)
    window.addEventListener('online', freezeStreamingReturn)
    return () => {
      document.removeEventListener('visibilitychange', freezeStreamingReturn)
      window.removeEventListener('pageshow', freezeStreamingReturn)
      window.removeEventListener('online', freezeStreamingReturn)
    }
  }, [freezeForegroundReturn, turnActive])

  // Promotion and this sequence update share one React batch, so the terminal
  // pin decision runs after the settled assistant DOM is committed and before
  // paint. This avoids racing a concurrent commit from the stream callback.
  useLayoutEffect(() => {
    if (pinnedSettleSeq === 0) return
    settleStreamingPin()
  }, [pinnedSettleSeq, settleStreamingPin])

  // Composer action state: queued work is also non-idle from the user's point
  // of view. Even if we momentarily don't have a live stream attached yet, a
  // visible queue must keep the primary action on Stop/Send-now, never Mic.
  // Fast-forward is stricter: it appears only when the click can actually
  // steer a live turn with server-confirmed pending rows. Optimistic rows stay
  // visible in the tray but do not expose an inert fast-forward button.
  // A held queue reads the same to everyone viewing the chat; only the owner
  // may send it (the server refuses a shared-browser guest).
  // A shared browser's guest, or a shared chat's guest: the held queue is the
  // owner's to send either way.
  const sharedGuest = isSharedBrowserAuth() || guestViewer
  const queueHeld = queueAwaitsOwnerSend({
    turnActive, pendingMessages: pendingQueue.pendingMessages,
  })
  const sendHeldQueue = queueHeld && !sharedGuest ? handleSendQueue : undefined
  const composerBusy = turnActive || (pendingQueue.pendingMessages.length > 0 && !queueHeld)
  // A connection failure owns the action slot until Retry succeeds. Keep both
  // the visible fast-forward affordance and its keyboard shortcut inert while
  // the stream is unavailable; otherwise the tray disappears but the composer
  // can still offer an action whose request cannot reach the running turn.
  useEffect(() => {
    if (hidden || !deliveryReady) return
    const hasQueue = pendingQueue.pendingMessages.length > 0
    if (!turnActive && !hasQueue) return
    let cancelled = false
    const run = () => {
      if (cancelled) return
      reconcileRuntimeState({ shared: true })
        .then(runtime => {
          if (!cancelled && runtime) ensureRuntimeStreamConnected(runtime)
        })
    }
    // Tick fast, but while the chat stream is demonstrably delivering, read
    // only at the safety cadence (and not at once): the stream already carries
    // the run, question, steer, and queue-promotion state this read fetches.
    const delivering = () => runtimeStreamDelivering({
      isStreaming, connectionError, lastReadAt: streamLastReadAtRef.current,
    })
    let lastRuntimeReadAt = delivering() ? Date.now() : 0
    const tick = () => {
      if (delivering() && Date.now() - lastRuntimeReadAt < RUNTIME_SAFETY_POLL_MS) return
      lastRuntimeReadAt = Date.now()
      run()
    }
    tick()
    const timer = setInterval(tick, hasQueue ? 1000 : 3000)
    // Foreground and recovery signals belong to the effect below, also for
    // idle chats. This effect owns only active-turn/queue fallback polling.
    return () => {
      cancelled = true
      clearInterval(timer)
    }
  }, [
    ensureRuntimeStreamConnected,
    hidden,
    turnActive,
    deliveryReady,
    pendingQueue.pendingMessages.length,
    isStreaming,
    connectionError,
    streamLastReadAtRef,
    reconcileRuntimeState,
  ])

  useEffect(() => {
    let cancelled = false
    let observedRecoveryGeneration = getRecoverySnapshot()
    const run = ({ recovery = false } = {}) => {
      if (cancelled) return
      // Retained panes do not spend work on ordinary focus/visibility nudges.
      // A shared recovery generation is different: it is the explicit server
      // restart edge and must reattach every mounted pane.
      if (!recovery && hiddenRef.current) return
      // Runtime reads wait for a loaded transcript, so this edge is what
      // restarts a visible failed activation: at once rather than after a
      // pending quiet retry's wait, and also once those retries have run out.
      if (
        recovery
        && !hiddenRef.current
        && activationPhaseRef.current === 'error'
      ) {
        retryActivation()
        return
      }
      void reconcileFailedSendOutbox({ authoritative: false })
      reconcileRuntimeState({ shared: true }).then(runtime => {
        if (!cancelled && runtime) ensureRuntimeStreamConnected(runtime)
      })
    }
    const onVisible = () => {
      if (document.visibilityState === 'visible') run()
    }
    window.addEventListener('focus', run)
    window.addEventListener('pageshow', run)
    window.addEventListener('online', run)
    document.addEventListener('visibilitychange', onVisible)
    const unsubscribeRecovery = subscribeRecovery(() => {
      const generation = getRecoverySnapshot()
      if (generation === observedRecoveryGeneration) return
      observedRecoveryGeneration = generation
      run({ recovery: true })
    })
    return () => {
      cancelled = true
      unsubscribeRecovery()
      window.removeEventListener('focus', run)
      window.removeEventListener('pageshow', run)
      window.removeEventListener('online', run)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [
    ensureRuntimeStreamConnected,
    hidden,
    reconcileFailedSendOutbox,
    reconcileRuntimeState,
    retryActivation,
  ])

  // Only authoritative answered blocks retire the local card projection. A
  // delivery receipt alone leaves it stable while the transcript catches up.
  useEffect(() => {
    if (localAnswerIntents.length === 0) return
    const answeredIds = [
      ...messages.flatMap(message => message.blocks || []),
      ...streamItems,
    ].filter(block => block.type === 'question' && (block.answers || block.platform_action?.status === 'activated'))
      .map(block => block.question_id).filter(Boolean)
    acknowledgeLocalAnswers(answeredIds)
  }, [messages, streamItems, localAnswerIntents, acknowledgeLocalAnswers])

  // The shell can deliver this chat's intent while another pane is visible.
  // Reconcile the authoritative transcript immediately when this mounted chat
  // becomes that delivery target. The runtime-only projection carries no
  // message cids and therefore cannot settle the restored composer.
  useEffect(() => subscribeOutboxSettlement((settlement) => {
    if (String(settlement?.chatId) !== String(chatId)) return
    if (settlement.type === 'answer') {
      // Interactive acknowledgement patches its own card. A later outbox
      // delivery has no such caller, and a quiet answer has no queued message
      // or agent output that could otherwise trigger transcript reconciliation.
      if (settlement.outcome === 'delivered' && !sendSilentInFlightRef.current) {
        fetchMessages({ force: true, authoritative: true }).then(runtime => {
          if (runtime) ensureRuntimeStreamConnected(runtime)
        })
      }
      return
    }
    const attempt = failedSendAttemptRef.current
    const queued = pendingQueue.pendingMessagesRef.current.some(
      row => String(cidOf(row)) === String(settlement?.cid),
    )
    if ((!attempt || String(settlement?.cid) !== String(attempt.cid)) && !queued) return
    if (!attempt || String(settlement?.cid) !== String(attempt.cid)) {
      fetchMessages({ force: true, authoritative: true }).then(runtime => {
        if (runtime) ensureRuntimeStreamConnected(runtime)
      })
      return
    }
    failedSendTerminalRef.current = {
      attempt,
      outcome: settlement.outcome,
    }
    if (settlement.outcome === 'failed') {
      void reconcileFailedSendOutbox({
        terminalOutcome: 'failed',
        expectedAttempt: attempt,
      })
      return
    }
    fetchMessages({
      force: true,
      authoritative: true,
      expectedFailedAttempt: attempt,
      failedAttemptTerminalOutcome: 'delivered',
    }).then(runtime => {
      if (runtime) ensureRuntimeStreamConnected(runtime)
    })
  }), [
    chatId,
    ensureRuntimeStreamConnected,
    failedSendAttemptRef,
    fetchMessages,
    pendingQueue.pendingMessagesRef,
    reconcileFailedSendOutbox,
  ])

  const newChatStatusMessage = !provisionalNewChat
    ? null
    : newChatSession.failure === 'refused'
      ? `${newChatSession.submitted ? 'Queued — your' : 'Your'} chosen model wasn’t accepted. Pick another, or Retry to use your default.`
      : newChatSession.submitted
        ? (newChatSession.failure === 'offline'
            ? 'Queued — your message will send when Möbius reconnects.'
            : (newChatSession.failure
                ? 'Queued — waiting to start this chat.'
                : 'Queued — starting this chat…'))
        : (newChatSession.failure === 'offline'
            ? 'You’re offline — your draft is safe.'
            : (newChatSession.failure === 'queue'
                ? 'Couldn’t queue this message — your draft is safe.'
                : (newChatSession.failure
                    ? 'Couldn’t start a new chat — your draft is safe.'
                    : null)))

  // Collect the question keys currently live in streamItems so MsgContent
  // can suppress any persisted question block that is already rendered by
  // the streaming <li>. Without this dedup, when doSendSilent retires the
  // bridge gate and the SSE catch-up burst fires a `question` event into
  // streamItems, BOTH the persisted message row AND the streaming <li>
  // render the card — the duplicate is impossible by construction when
  // MsgContent skips blocks whose key is already in streamItems.
  // The Set keeps one identity while its keys are unchanged: every memoised
  // reply in the transcript receives it, so a fresh Set on each streamed frame
  // would re-render all of them.
  const streamItemQuestionKeyList = (turnActive && streamItems.length > 0)
    ? JSON.stringify(
        streamItems
          .filter(it => it.type === 'question')
          .map(it => questionKey(it))
      )
    : null
  const streamItemQuestionKeys = useMemo(
    () => (streamItemQuestionKeyList == null ? null : new Set(JSON.parse(streamItemQuestionKeyList))),
    [streamItemQuestionKeyList],
  )
  // A safe cached window can prepare while its freshness check runs. History
  // and progressive preparation remain hidden; `cached` is granted only after
  // the saved-coordinate coverage check above. A coordinate-validated cached
  // frame, idle or mid-reply, presents immediately at the reader's position;
  // the activation verdict and stream catch-up reconcile beneath it into the
  // same active assistant row. Sending stays blocked until activation settles.
  const transcriptPaintable = (
    initialEntryPhase === 'cached'
    || initialEntryPhase === 'stream-catchup'
    || initialEntryPhase === 'ready'
  ) && revealed
  const { showEmpty, showLoadError, displayReady } = chatEntryFrame({
    messageCount: messages.length,
    loading,
    loadError,
    activationRetrying,
    turnActive,
    activationPhase,
    activationSettled,
    transcriptPaintable,
    // Before activation, `stream-catchup` can only come from a cached running
    // window; afterwards activation is settled and this input is moot.
    cachedFrame: (initialEntryPhase === 'cached' || initialEntryPhase === 'stream-catchup')
      && revealed,
  })
  useStillOpening(footRef, displayReady && transcriptPaintable)
  // Until it is shown the transcript is only clipped away, which leaves its
  // buttons in the Tab order.
  useKeyboardBarrier(useCallback(
    () => (transcriptPaintable ? [] : [scrollRef.current]), [transcriptPaintable],
  ))
  // What the owner sees of this chat, for the chat-opening timer
  // (chatOpenTiming.js). Nothing is waited for on the empty screen, in a New
  // Chat not created yet, or on a load error no retry is working on: a first
  // message or a Retry later starts a new wait.
  const onScreen = !embedded && !hidden
  const openingStage = provisionalNewChat || showEmpty || (showLoadError && !activationRetrying)
    ? 'settled'
    : transcriptPaintable && !showLoadError ? 'shown' : 'waiting'
  const openedFromSavedCopy = initialEntryPhase === 'cached' || initialEntryPhase === 'stream-catchup'
  useEffect(() => {
    if (onScreen) noteChatOpening('viewChanged', chatId, openingStage, openedFromSavedCopy)
  }, [chatId, onScreen, openingStage, openedFromSavedCopy])
  useEffect(() => (
    onScreen ? () => noteChatOpening('viewChanged', chatId, null) : undefined
  ), [chatId, onScreen])

  // Transcript geometry reads force a synchronous layout of the whole
  // transcript, so they follow its size (content, spacer, and viewport) rather
  // than running after every commit. A tall viewport or an unusually compact
  // page can have older history, or a detached window newer history, but no
  // scroll range: fill only until scrolling becomes possible; later pages
  // remain user-driven and bounded. Observation reports an initial size, so
  // re-subscribing when loading or the loaded window changes re-checks both.
  useFootReveal(scrollRef, footRef, footHandoffsRef, !showEmpty && !showLoadError)
  const hasTranscript = !showEmpty && !showLoadError
  useEffect(() => {
    if (embedded || hidden || !hasTranscript || !transcriptPaintable || !scrollRef.current) return
    return attachShortChatSpring(scrollRef.current)
  }, [chatId, embedded, hidden, hasTranscript, transcriptPaintable])
  useLayoutEffect(() => {
    const el = scrollRef.current
    if (!el) {
      updateJumpToLatest()
      return
    }
    const observer = new ResizeObserver(() => {
      updateJumpToLatest()
      if (!loadingOlder.current && !loading && offset > 0
          && olderHistoryShouldLoad(el)) loadOlderMessages()
      else if (hasUnloadedNewerRef.current && !loadingNewer.current && !loading
          && newerHistoryShouldLoad(el)) loadNewerMessages()
    })
    observer.observe(el)
    observer.observe(el.querySelector('.chat__list'))
    observer.observe(spacerRef.current)
    return () => observer.disconnect()
  }, [chatId, hasTranscript, loading, offset, hasUnloadedNewer, activationSettled]) // eslint-disable-line react-hooks/exhaustive-deps

  // The requested server window starts just before the matching row.
  // Resolve the result's alias only after validation made the visible transcript
  // paintable. The saved reading coordinate stays untouched until the owner
  // next scrolls or otherwise chooses a new position.
  useLayoutEffect(() => {
    if (!searchReveal || searchRevealConsumed || !displayReady) return
    if (hidden) {
      // More than one physical ChatView can retain this logical chat. A hidden
      // copy must neither reveal nor consume the one intent; the visible copy
      // owns it, and the TTL clears a navigation that never becomes visible.
      return
    }
    const localIndex = messages.findIndex((message, index) => (
      messageMatchesKey(message, offset + index, searchReveal.anchorKey)
    ))
    if (localIndex < 0) return
    const renderIndex = ownerMessageBatch(messages, localIndex)?.start ?? localIndex
    let canonicalKey = messageKey(messages[renderIndex], offset + renderIndex)
    const sourceRows = [...(scrollRef.current?.querySelectorAll('.chat__msg[data-key]') || [])]
    let row = sourceRows
      .find(element => element.dataset.key === canonicalKey || element.dataset.sourceKey === canonicalKey)
    if (!canonicalKey || !row) return
    canonicalKey = row.dataset.key

    searchRevealCleanupRef.current()
    let highlight = highlightSearchTerms(row, searchReveal.terms)
    // Exact hidden replay may extend an earlier text surface. Keep the saved
    // source identity, but reveal the rendered words rather than its empty row.
    if (!highlight.firstRange && row.dataset.textOwnerKey) {
      const owner = sourceRows.find(element => element.dataset.key === row.dataset.textOwnerKey)
      if (owner) {
        highlight.clear()
        row = owner
        canonicalKey = row.dataset.key
        highlight = highlightSearchTerms(row, searchReveal.terms)
      }
    }
    // Words folded into the reply's block of work: they show at the top of its
    // first row. A closed block opens, and this runs again on that render to
    // reveal them, so the reader moves once.
    if (!highlight.firstRange) {
      const work = row.closest('.chat__reply')?.querySelector('.chat__reply-fold-body')
      const inWork = work && highlightSearchTerms(work, searchReveal.terms)
      if (inWork?.firstRange) {
        highlight.clear()
        row = work.closest('.chat__msg')
        canonicalKey = row.dataset.key
        highlight = inWork
      }
    }
    if (!highlight.firstRange && foldRevealedRef.current !== searchReveal.id) {
      const ask = new CustomEvent(REVEAL_FOLDED_EVENT, { bubbles: true, detail: { terms: searchReveal.terms, opened: false } })
      row.dispatchEvent(ask)
      if (ask.detail.opened) {
        highlight.clear()
        foldRevealedRef.current = searchReveal.id
        setFoldRevealed(count => count + 1)
        return
      }
    }
    row.classList.add('chat__msg--search-reveal')
    row.focus({ preventScroll: true })
    if (!revealAnchor(canonicalKey, 96, highlight.firstRange)) {
      row.classList.remove('chat__msg--search-reveal')
      highlight.clear()
      return
    }
    const timer = setTimeout(() => {
      row.classList.remove('chat__msg--search-reveal')
      highlight.clear()
    }, 2600)
    searchRevealCleanupRef.current = () => {
      clearTimeout(timer)
      row.classList.remove('chat__msg--search-reveal')
      highlight.clear()
    }
    searchActivationRef.current = consumeChatSearchActivation(
      searchActivationRef.current,
      searchReveal.id,
    )
    clearChatSearchReveal(chatId, searchReveal.id)
  }, [
    chatId,
    displayReady,
    hidden,
    messages,
    offset,
    revealAnchor,
    searchReveal,
    searchRevealConsumed,
    foldRevealed,
  ])

  useLayoutEffect(() => {
    if (displayReady) onDisplayReady?.(chatId)
  }, [chatId, displayReady, onDisplayReady])
  const lastUserIdx = messages.reduce((acc, m, i) => (
    isOwnerUserMessage(m) ? i : acc
  ), -1)
  // The transcript's tail presentation (live assistant surface, Thinking row,
  // working footer, tail Resume) belongs to the latest message. A window
  // detached from it shows settled history only; the composer and runtime
  // controls still follow `turnActive`.
  const tailTurnActive = turnActive && !hasUnloadedNewer
  // The captured bridge partial enters the active row before catch-up emits a
  // single item. Source comparison can walk and normalize the complete live
  // block list several times, so memoize it on transcript/stream ownership:
  // composer input cannot change which assistant source owns this row.
  const {
    activeMirrorMsg,
    activeMirrorMsgIdx,
    hasLiveAssistantPayload,
    showActiveAssistantSurface,
    useDbActivePayload,
    activeAssistantIsStreaming,
  } = useMemo(() => deriveActiveAssistantSelection({
    turnActive: tailTurnActive,
    messages,
    streamItems,
    streamAssistantMessageId,
    activeAssistantMessageId,
    liveItemsRetired: retiredAssistantItemsRef.current === streamItems,
    findBridgeIndex: bridgeHook.findBridgeIndex,
  }), [
    bridgeMountInputs,
    activeAssistantMessageId,
    messages,
    streamAssistantMessageId,
    streamItems,
    tailTurnActive,
  ])

  // A cold parked chat does not own a live socket. If its restored stream
  // prefix lacks the durable question, retire that regenerable prefix before
  // Stop or promotion can mutate history from data we already proved stale.
  // Live sockets keep their buffer because same-turn answer continuation
  // still promotes from it. The proof covers only this owner's frame, so a
  // newly painted twin retires it locally and keeps the newer shared frame
  // its predecessor handed off.
  const retireRestoredQuestionSnapshot = shouldRetireRestoredQuestionSnapshot({
    isStreaming,
    messages,
    streamItems,
    pendingQuestionId: liveQuestionId,
  })
  useLayoutEffect(() => {
    if (retireRestoredQuestionSnapshot) retireStaleStreamFrame()
  }, [retireRestoredQuestionSnapshot, retireStaleStreamFrame])

  // ── Sticky "needs your answer" affordance ──────────────────────────
  // A pending AskUserQuestion freezes the turn until the user answers,
  // but the card can sit outside the viewport (the user scrolled away,
  // or content streamed in around it) — the chat then just looks hung.
  // "A question is open" is the chat's durable pending_question_id
  // (liveQuestionId) — set when the card is asked, cleared when it is answered
  // or the turn ends, and KEPT across a resumable interruption. Trusting that
  // marker instead of the card's block position is what lets a still-open card
  // trailed by parallel output or a terminal error keep blocking the composer.
  // The live-stream branch covers the window before the question_id persists.
  const pendingStreamQuestion = activeAssistantIsStreaming
    ? streamItems.find(it => it.type === 'question' && !it.answers)
    : null
  const chatDiffEntries = useMemo(() => collectChatDiffs([
    ...messages,
    { role: 'assistant', blocks: streamItems },
  ]), [messages, streamItems])
  const hasPendingQuestion = !!pendingStreamQuestion || !!liveQuestionId

  // Answerability id: prefer the durable pending_question_id marker; during the
  // streaming window BEFORE that marker persists (or reaches the client via a
  // runtime poll), fall back to the live streamed question's own id so its card
  // is answerable immediately. This mirrors the composer lock, which already
  // trusts pendingStreamQuestion. Without it, a freshly-streamed question is
  // un-answerable until the marker lands — the regression that broke the
  // AskUserQuestion / Q&A e2e flows.
  const answerableQuestionId = liveQuestionId
    || pendingStreamQuestion?.question_id
    || null

  // A live question parks Codex's JSON-RPC reader inside request_user_input.
  // turn/steer cannot be acknowledged until that question is released, so a
  // steer button here is a dead end. Keep the existing deterministic Stop path
  // available instead: Stop cancels the question first, interrupts the turn,
  // and re-sends the queued rows as one fresh continuation.
  const steerCandidates = pendingQueue.getSteerCandidates()
  const showSteer = !hasPendingQuestion
    && deliveryReady
    && connectionError !== 'disconnected'
    && turnActive
    && steerCandidates.length > 0
  const canRequestSteer = showSteer && !steerBusy
  const canSteer = canRequestSteer
    && canFastForwardQueue(steerCandidates, turnActive)
  const canSubmitSteer = !hasPendingQuestion
    && deliveryReady
    && connectionError !== 'disconnected'
    && !steerBusy
    && turnActive

  // ── Sticky "tap to resume" affordance ──────────────────────────────
  // A turn paused by a drain-gated restart or a provider-limit park
  // persists a resumable error block at the tail of the last assistant message
  // (the same tail invariant MsgContent's Resume gate enforces). Like a pending
  // question, that card can sit outside the viewport after a scroll — the chat
  // then just looks stopped. Detect the tail resumable block so the offscreen
  // nudge + SR status can name the recovery. A pause is terminal (the turn has
  // ended), so it only ever lives in `messages`, never in a live stream item.
  const recoveryMessages = useMemo(() => supersedeResumedPauseBlocks(messages, {
    running: serverRunning && !hasPendingQuestion,
    activeAssistantMessageId,
    streamAssistantMessageId,
  }), [messages, serverRunning, hasPendingQuestion, activeAssistantMessageId, streamAssistantMessageId])
  const pendingResumeBlock = hasUnloadedNewer ? null : tailResumableBlock(recoveryMessages)
  const resourcePause = isResourcePause(pendingResumeBlock)
    ? pendingResumeBlock
    : null
  const modelCapacityPause = pendingResumeBlock?.pause?.kind === 'model_capacity'
  // An open question is the single blocker: answering it IS the continuation,
  // so don't surface a competing Resume (which the backend would now refuse).
  const hasPendingResume = !!pendingResumeBlock
    && !hasPendingQuestion
    && !resourcePause
    && !modelCapacityPause
  const { checkAt: pendingLimitCheckAt, resetAt: pendingLimitResetAt } = pauseTiming(pendingResumeBlock?.pause)
  const pendingLimitPark = isProviderLimitPause(pendingResumeBlock?.pause)
  // New parks preserve the provider that actually enforced the limit. Older
  // cards predate that fact, so fall back to the chat's current provider.
  const pendingLimitProvider = pendingResumeBlock?.pause?.provider
    || chatInfo?.provider
    || null
  const pendingLimitUsageQuery = settingsQueries.providerUsage.useQuery(
    pendingLimitProvider,
    { enabled: Boolean(pendingLimitPark && pendingLimitProvider) },
  )
  const pendingLimitRecoveryCredit = limitRecoveryCredit(
    pendingLimitProvider,
    pendingLimitUsageQuery.data,
  )
  useEffect(() => {
    if (!embedded || !autoResumeEnabled || !pendingLimitPark || !pendingLimitCheckAt) {
      if (!pendingLimitCheckAt) armedEmbeddedResetRef.current = null
      return
    }
    if (armedEmbeddedResetRef.current === pendingLimitCheckAt) return
    armedEmbeddedResetRef.current = pendingLimitCheckAt
    // Arm the parent protocol once per durable park, before the automatic run
    // exists. If both system events are missed, the stream-open authoritative
    // idle handshake can still complete this new turn exactly once.
    onExternalRunEventRef.current?.('auto_resume_waiting')
  }, [autoResumeEnabled, embedded, pendingLimitPark, pendingLimitCheckAt])
  const handleEmbeddedRunEvent = useCallback((event) => {
    if (!embedded) return
    if (event.type === 'chat_wait_changed') {
      if (String(event.chat_id ?? event.chatId ?? '') !== String(chatId || '')) return
      setEmbeddedRunSignal(previous => advanceChatRunSignal(previous, 'chat_run_reconcile'))
      return
    }
    if (
      String(event.chatId || '') !== String(chatId || '')
      || (event.type !== 'chat_run_started' && event.type !== 'chat_run_finished')
    ) return
    setEmbeddedRunSignal(previous => advanceChatRunSignal(previous, event.type))
    setEmbeddedRunActive(event.type === 'chat_run_started')
    onExternalRunEventRef.current?.(event.type)
  }, [chatId, embedded])
  const handleEmbeddedStreamOpen = useCallback(() => {
    setEmbeddedRunSignal(previous => (
      advanceChatRunSignal(previous, 'chat_run_reconcile')
    ))
  }, [])
  // Embedded chats do not have Shell's process stream (embeddedSystemStream.js
  // says when one listens; a shared chat's guest always does).
  useSystemEventStream(handleEmbeddedRunEvent, {
    enabled: embeddedSystemStreamWanted({
      embedded,
      guestViewer,
      goalWaiting: goalAwaitsChanges(goalPresentation),
      limitParkArmed: !!(autoResumeEnabled && pendingLimitPark && pendingLimitCheckAt),
      runActive: embeddedRunActive,
    }),
    onOpen: handleEmbeddedStreamOpen,
  })
  const limitResetElapsed = resetDeadlineState(pendingLimitCheckAt).elapsed
  const showAutoResumeControl = !!(
    !embedded
    && chatInfo !== null
    && pendingLimitPark && pendingLimitCheckAt
    // Once enabled, keep the persistent policy cancellable even if the
    // viewer's clock passes the advertised reset before the server resumes.
    && (!limitResetElapsed || autoResumeEnabled)
  )

  useEffect(() => {
    clearAutoResumeError()
    let timer = null
    let cancelled = false
    const schedule = () => {
      if (cancelled) return
      const delayMs = resetDeadlineDelay(pendingLimitCheckAt)
      if (delayMs === null) return
      timer = setTimeout(() => {
        setLimitResetClockTick(tick => tick + 1)
        // Deadlines beyond the browser timer ceiling need another wait rather
        // than being treated as elapsed at the first capped wake-up.
        schedule()
      }, delayMs)
    }
    schedule()
    return () => {
      cancelled = true
      if (timer !== null) clearTimeout(timer)
    }
  }, [clearAutoResumeError, pendingLimitCheckAt])

  // Visibility of either card is a pure viewport question — an
  // IntersectionObserver rooted at the scroll container is the signal, no
  // scroll math and no interaction with the spacer machinery. ChatView must
  // NOT look the card up: the pending question moves between two rendering
  // surfaces (the live streaming <li> and the durable message row) at a moment
  // ChatView cannot enumerate, and a lookup taken at bind time then observes a
  // node React has since detached — with the turn parked on the answer nothing
  // re-renders, so the cue would stick forever. Instead the element that IS
  // the card publishes its node through these refs (see useNudgeTargetRef);
  // both surfaces publish through the same channel, so the live→durable
  // handoff reaches the observer as an ordinary node swap.
  const [pendingQuestionEl, pendingQuestionRef] = useNudgeTargetRef()
  const pendingCardOffscreen = useOffscreenNudge(
    scrollRef, !hidden && hasPendingQuestion, pendingQuestionEl,
  )
  // The resume card publishes the same way, from the TAIL resumable note only
  // — the same block tailResumableBlock arms the cue on. MsgContent applies
  // that tail ownership to the card and its actions together, so this shared
  // ref always names the single actionable recovery surface. A tap on the
  // nudge scrolls that node in.
  const [resumeCardEl, resumeCardRef] = useNudgeTargetRef()
  const resumeCardOffscreen = useOffscreenNudge(
    scrollRef, !hidden && hasPendingResume, resumeCardEl,
  )
  const questionNudgeShown = hasPendingQuestion && pendingCardOffscreen
  const [ownerRequestEl, ownerRequestRef] = useNudgeTargetRef()
  // Muted questions are still open but no longer ask for the owner's attention.
  const ownerRequestsNeedOwner = shownOwnerRequests.some(request => !request?.muted) && !ownerRequestsHidden
  const ownerRequestOffscreen = useOffscreenNudge(
    scrollRef, !hidden && ownerRequestsNeedOwner, ownerRequestEl,
  )
  // Never introduce a new visual cue during the protected Submit→first-text
  // interval; the existing floating lane remains geometry-neutral at rest.
  // An app block the owner still has to act on (a prepared change waiting to
  // be sent, say) gets the same cue once it has scrolled away. A running turn
  // or an open question comes first: the block is not the next step then.
  const waitingBlock = useWaitingBlock(appBlockChat)
  const blockNudgeArmed = Boolean(waitingBlock) && !turnActive && !hasPendingQuestion
  const waitingBlockOffscreen = useOffscreenNudge(
    scrollRef, !hidden && blockNudgeArmed, waitingBlock?.node ?? null,
  )
  const blockNudgeShown = blockNudgeArmed && waitingBlockOffscreen
  useChatQuestionReveal({
    activation: questionActivation, hidden, displayReady, rootRef: scrollRef,
    pendingElement: hasPendingQuestion ? pendingQuestionEl : null,
    revealElement: revealPendingQuestion, contentVersion: messages,
  })
  const resumeNudgeShown = hasPendingResume && resumeCardOffscreen

  // The ONE active <li> carries this data-key for both DB and live payloads.
  // ANCHOR_AT resolves `[data-key]`, so source selection must never change it.
  // The first committed source owns the key: a DB-first bridge seeds the
  // partial's durable key, while a live-first answer keeps its absolute
  // transcript-position alias even if a related DB partial arrives later.
  //
  // Fast-forward can insert a user row after the mounted partial while the
  // stream remains live. Explicit assistant identity keeps that row stable
  // across the split; the mount-ts bridge exists only for id-less history. For
  // multi-turn flow with no mirror, the prior assistant and current stream are
  // different rows, so the live row uses its eventual absolute index.
  const activeSourceId = activeMirrorMsg?.id || streamAssistantMessageId || activeAssistantMessageId
  const streamingDataKey = chooseActiveAssistantDataKey({
    latched: activeAssistantDataKeyRef.current,
    mirroredMsg: activeMirrorMsg,
    mirrorIndex: activeMirrorMsgIdx,
    hasLivePayload: hasLiveAssistantPayload,
    appendIndex: offset + messages.length,
    ownerId: activeSourceId,
    ownerDisplayKey: assistantDisplayKeys.get(activeSourceId),
  })
  const activeSteerContinuationIndex = activeMirrorMsgIdx >= 0
    ? activeMirrorMsgIdx
    : messages.length
  const sealedSteerAssistant = sealedAssistantBeforeSteer(
    messages,
    activeSteerContinuationIndex,
  )
  const activeSteerPrefix = useMemo(() => {
    if (!showActiveAssistantSurface || !sealedSteerAssistant) return null
    const source = useDbActivePayload ? activeMirrorMsg : hasLiveAssistantPayload
      ? { role: 'assistant', id: streamAssistantMessageId || activeAssistantMessageId,
          ...streamItemsToAssistantPayload(streamItems, { finalize: false }) }
      : null
    const continuation = projectSteerContinuationMessage(sealedSteerAssistant, source, { active: activeAssistantIsStreaming })
    return continuation?.steer_replay?.prefixRange ? { continuationIndex: activeSteerContinuationIndex, continuation } : null
  }, [showActiveAssistantSurface, sealedSteerAssistant, activeSteerContinuationIndex, useDbActivePayload, activeMirrorMsg,
    hasLiveAssistantPayload, streamAssistantMessageId, activeAssistantMessageId, streamItems, activeAssistantIsStreaming])
  useLayoutEffect(() => {
    if (showActiveAssistantSurface && activeSourceId) assistantDisplayKeys.set(activeSourceId, streamingDataKey)
    if (!turnActive) {
      activeAssistantDataKeyRef.current = null
      return
    }
    if (!showActiveAssistantSurface) return
    const latched = activeAssistantDataKeyRef.current
    if (latched?.key === streamingDataKey) {
      // A live answer can paint before its id is known; bind the latch once it is.
      latched.ownerId ||= activeSourceId
      return
    }
    activeAssistantDataKeyRef.current = {
      key: streamingDataKey,
      ownerId: activeSourceId,
      mirrorKey: activeMirrorMsg
        ? (activeMirrorMsg.id
            || `${activeMirrorMsg.role}-${activeMirrorMsg.ts ?? activeMirrorMsgIdx}`)
        : null,
    }
  }, [turnActive, showActiveAssistantSurface, streamingDataKey, activeMirrorMsg, activeMirrorMsgIdx, activeSourceId, assistantDisplayKeys])

  // Polite aria-live status: announced once per state transition, not per
  // token. Visually hidden via the sr-only utility in ChatView.css.
  // When the tail turn paused/parked and needs a Resume tap, announce the
  // recovery state — "Response ready." would be a lie (a paused turn isn't
  // ready, it's waiting on the owner), and a screen-reader user has no visual
  // Resume card to fall back on.
  const resumeStatus = (() => {
    if (!pendingResumeBlock) return null
    if (serverHandoff?.kind === 'recovery') return 'This chat needs recovery. Review the saved recovery card.'
    if (resourcePause) {
      return `${resourcePausePresentation(resourcePause).summary}. This chat will resume automatically.`
    }
    if (modelCapacityPause) {
      const label = formatResetTime(pendingLimitCheckAt)
      return label
        ? `Selected model is busy. Retrying ${label}.`
        : 'Selected model is busy. Retrying automatically shortly.'
    }
    if (pendingLimitPark) {
      const label = formatResetTime(pendingLimitCheckAt)
      const resetLabel = formatResetTime(pendingLimitResetAt)
      const providerReset = resetLabel
        ? `Provider reports the limit resets ${resetLabel}.`
        : 'Provider reset time unknown.'
      if (autoResumeEnabled) {
        return `Provider limit reached. ${providerReset} ${label ? `Next retry check ${label}.` : 'Retry check pending.'} Automatic continuation enabled.`
      }
      if (limitResetElapsed) return `Ready to retry; availability is not confirmed. ${providerReset}`
      return `Provider limit reached. ${providerReset} ${label ? `Next retry check ${label}.` : 'Retry check pending.'} Automatic continuation available.`
    }
    if (pendingResumeBlock.pause?.kind === 'restart' && !pendingResumeBlock.pause.manual) {
      return 'Response paused for restart. Möbius will continue automatically.'
    }
    if (pendingResumeBlock.pause?.kind === 'provider_refusal') {
      return ['This model declined to continue.', refusalActionSentence({
        switchModel: showPicker,
        freshSession: canStartFreshSession,
      })].filter(Boolean).join(' ')
    }
    return 'Turn paused — Resume available.'
  })()
  // Chat surfaces retain all work, but Goal labels use only its exact owners.
  const chatHandoff = classifyChatHandoff({
    turnActive,
    ownerInput: hasPendingQuestion,
    waits: armedWaits,
    resourcePause: pendingResumeBlock,
    autoResumeEnabled,
    authoritativeHandoff: serverHandoff,
  })
  const goalHandoff = goalPresentation?.handoff?.kind || 'none'
  const goalResumeBlocked = useCallback(() => resumeBlocked() || !canResumeGoal(goalPresentation, {
    turnActive, hasPendingQuestion, chatHandoff,
  }), [resumeBlocked, goalPresentation, turnActive, hasPendingQuestion, chatHandoff])
  // A retained Goal may outlive the unrelated turn's recovery identity.
  const { resume: handleResumeGoal, state: goalResumeState } = useResume({
    chatId,
    goalId: goalPresentation?.id,
    goalRevision: goalPresentation?.revision,
    send: sendResume,
    onAccepted: acceptResume,
    onRefresh: refreshResume,
    blocked: goalResumeBlocked,
  })
  const handleGoalRailAction = useCallback((item) => {
    if (item?.actionKind === 'owner-question') {
      revealPendingQuestion(pendingQuestionEl)
    } else if (item?.actionKind === 'resume-goal') {
      handleResumeGoal()
    }
  }, [pendingQuestionEl, revealPendingQuestion, handleResumeGoal])

  const ariaStatus = currentChatAnnouncement({
    turnActive, hasPendingQuestion, chatHandoff,
    goal: goalPresentation,
    recoveryStatus: resumeStatus,
    hasAnswer: messages.length > 0 && messages.at(-1)?.role === 'assistant',
  })
  const continuationHandoff = goalContinuationHandoff(goalPresentation, {
    turnActive, hasPendingQuestion, hasPendingResume: !!pendingResumeBlock, chatHandoff,
  })
  const progressGoal = currentProgressGoal(goalPresentation, { turnActive })
  const ownedHelpers = useMemo(
    () => trayHelpers(backgroundHelpers, progressGoal), [backgroundHelpers, progressGoal],
  )
  // A resource or model-capacity park is the idle chat's own hold; a running
  // turn has already moved past it. A provider-limit park is not repeated
  // here: its card in the transcript is the one place it lives (with the next
  // retry time and its actions), and the off-screen nudge points back to it.
  const footResourcePause = turnActive
    ? null
    : resourcePause || (modelCapacityPause ? pendingResumeBlock : null)
  // While that card holds the chat, the waits it is blocking fold into one
  // line under it instead of stacking their own bars above the composer.
  const footFoldWaits = !turnActive && pendingLimitPark
  const buildPhaseRail = buildPhaseRailViewModel(buildPhases)
  // Goal ownership comes from authoritative runtime reconciliation, never
  // message text or a momentary browser transport signal.
  const visibleGoalObjective = activeGoalObjective
  const progressRail = progressRailViewModel(
    progressGoal,
    buildPhaseRail,
    { turnActive, directHelpersInTray: !hasPendingQuestion && backgroundHelpers.with_goal?.goal_id === progressGoal?.id },
  ).map(item => {
    if (item.key !== 'goal') return item
    // The Goal step owns a two-tap clear affordance and the plan details.
    return {
      ...item,
      clearable: !!goalPresentation?.id,
      goalId: goalPresentation?.id,
      clearConfirmationKey: goalPresentation?.id,
      clearLabel: visibleGoalObjective
        ? `Clear goal: ${visibleGoalObjective}`
        : 'Clear goal',
      clearConfirmLabel: visibleGoalObjective
        ? `Confirm clear goal: ${visibleGoalObjective}`
        : 'Confirm clear goal',
      ...(goalClearError ? { clearError: goalClearError } : {}),
      ...(hasPendingQuestion && goalHandoff === 'owner_input' && ['active', 'paused'].includes(goalPresentation?.status)
        ? {
            actionKind: 'owner-question',
            actionLabel: 'View question',
            actionAriaLabel: `Answer question for goal: ${visibleGoalObjective}`,
            actionIcon: <Chat width={13} height={13} aria-hidden="true" />,
          }
        : {}),
      ...(continuationHandoff ? {
        actionKind: 'resume-goal',
        actionLabel: goalResumeState.pending ? 'Continuing…' : continuationHandoff.actionLabel,
        actionAriaLabel: `${continuationHandoff.actionLabel}: ${visibleGoalObjective}`,
        actionIcon: <Play width={14} height={14} aria-hidden="true" />,
        actionDisabled: providerSwitching || goalResumeState.pending || goalResumeState.unavailable,
        actionError: goalResumeState.error,
      } : {}),
      icon: <Flag width={14} height={14} aria-hidden="true" />,
      ...(goalPresentation?.plan || goalPresentation?.hold_reason || continuationHandoff || goalPresentation?.dependencies?.length || goalPresentation?.dependency_history?.length || goalPresentation?.needed_by?.length
        ? { details: <GoalPlanDetails
            plan={goalPresentation?.plan}
            dependencies={goalPresentation?.dependencies}
            onStopFollowing={!embedded ? handleStopFollowing : undefined}
            dependencyHistory={goalPresentation?.dependency_history}
            neededBy={goalPresentation?.needed_by}
            onInternalNav={internalNav}
            holdReason={continuationHandoff
              ? `${continuationHandoff.description} ${continuationHandoff.boundary}`
              : goalPresentation?.hold_reason}
          /> }
        : {}),
    }
  })
  // A `/goal ` composer draft keeps the goal visual open while the objective is
  // still being typed (null once the draft is no longer a goal command).
  const draftGoal = draftGoalObjective(input)
  const settledMessages = useMemo(
    () => projectSettledSteerContinuations(
      recoveryMessages,
      { preserveHidden: true },
    ),
    [recoveryMessages],
  )
  // Answering a card starts the turn the moment it is submitted, before the
  // server acknowledges it; a failed answer ends it and the controls return
  // in the line the answer kept.
  const questionPending = questionFollowHandoff != null
  const ownerTurnStarting = turnActive || questionPending
  // The requests the block can hold: open, or on their way from Submit.
  const ownerLiveIds = useMemo(() => [...shownOwnerRequests.map(request => request.id), ...ownerPin.sending],
    [shownOwnerRequests, ownerPin.sending])
  // The pin counts only while it holds one of them (ownerPinHolds).
  const ownerPinned = ownerPinHolds(ownerPin, ownerLiveIds)
  // While the owner is in the block, it holds whatever it draws since.
  const ownerLiveKey = ownerLiveIds.join(' ')
  useLayoutEffect(() => {
    if (ownerPin.phase === 'pinned') dispatchOwnerPin({ type: 'hold', ids: ownerLiveIds })
  }, [ownerPin.phase, ownerLiveKey]) // eslint-disable-line react-hooks/exhaustive-deps -- judged per live set
  const ownerAside = ownerBlockAside({
    ownerQueued: !queueHeld && pendingQueue.pendingMessages.some(isOwnerPendingMessage),
    running: ownerTurnStarting || stopInFlight,
    engaged: ownerPinned,
  })
  const ownerHeld = useOwnerRequestsHeld(chatId)
  const ownerPresses = useMemo(() => heldPresses(ownerHeld), [ownerHeld])
  // The reply where the block still draws questions, beside a press it holds
  // or not: the one it is pinned at, which a press claims, or its site.
  const ownerOpenAt = !ownerAside && !ownerRequestsHidden
    && shownOwnerRequests.some(request => !ownerPresses.some(press => press.id === request.id))
    ? (ownerPinned && ownerPin.at?.runId) || ownerBlockRunId : undefined
  const savedMessages = useMemo(
    // The stream may lead its DB mirror; apply its newer parse after history.
    () => projectActiveSteerPrefix(settledMessages, activeSteerPrefix),
    [settledMessages, activeSteerPrefix],
  )
  // The transcript's rows, then the answers' records it does not hold yet
  // (`waitingRecords`). Only what draws or places an answer reads the latter:
  // they have no place in the transcript's order, times or reply groups.
  const answeredMessages = useMemo(
    () => withSavedAnswerRecords(savedMessages, ownerSavedAnswers, { hasUnloadedNewer, rootOf: assistantReplyRoot }),
    [savedMessages, ownerSavedAnswers, hasUnloadedNewer],
  )
  const recordedMessages = useMemo(
    () => withPressesInRecords(answeredMessages, ownerPresses, { openAt: ownerOpenAt }),
    [answeredMessages, ownerPresses, ownerOpenAt],
  )
  const savedCount = savedMessages.length
  const displayedMessages = useMemo(
    () => (recordedMessages.length > savedCount ? recordedMessages.slice(0, savedCount) : recordedMessages),
    [recordedMessages, savedCount],
  )
  const waitingRecords = recordedMessages.slice(savedCount)
  // A closed request's record has landed: its trace is the record's now.
  useEffect(() => {
    setOwnerClosedAwaitingRecord(kept => withoutRecorded(kept, recordedMessages))
  }, [recordedMessages])
  // Once more than one person has written here, each person's message names
  // its author and only the viewer's own stay on the right.
  const people = useMemo(
    () => chatPeople(displayedMessages, isOwnerUserMessage),
    [displayedMessages],
  )
  // Whether the owner shares this chat (a person or a live link) and its
  // title, from the sidebar's list; an embedded session has no such list.
  const listFacts = useChatListRowFacts(embedded ? null : chatId)
  sharedQueueRef.current = guestViewer || !!listFacts?.shared
  const peerTimeline = usePeerTimeline(
    chatId,
    displayedMessages,
    // Read beside the transcript, not after it shows: these rows then appear
    // with it instead of moving it. They are the agent's work: a guest is
    // never sent them.
    !hidden && !provisionalNewChat && !guestViewer,
    streamItems,
  )
  // Replies read only these two; the rest of the timeline must not redraw them.
  const peerRecords = useMemo(
    () => ({ tools: peerTimeline.tools, positions: peerTimeline.positions }),
    [peerTimeline.tools, peerTimeline.positions],
  )
  const committedReplyGroupsRef = useRef(null)
  const replyGroups = useMemo(() => assistantReplyGroups(
    showActiveAssistantSurface && activeMirrorMsgIdx < 0
      ? [...peerTimeline.messages, { role: 'assistant', id: streamAssistantMessageId || activeAssistantMessageId || streamingDataKey, blocks: [] }]
      : peerTimeline.messages,
    { offset, slots: peerTimeline.slots, activeIndex: showActiveAssistantSurface ? (activeMirrorMsgIdx >= 0 ? activeMirrorMsgIdx : messages.length) : -1, activeKey: streamingDataKey, displayKeys: assistantDisplayKeys,
      previousGroups: committedReplyGroupsRef.current },
  ), [peerTimeline.messages, peerTimeline.slots, offset, showActiveAssistantSurface, activeMirrorMsgIdx, streamingDataKey, streamAssistantMessageId, activeAssistantMessageId, messages.length, assistantDisplayKeys])
  useLayoutEffect(() => {
    committedReplyGroupsRef.current = replyGroups
  }, [replyGroups])
  // Source handoffs can change geometry without changing message count.
  // Synchronize those commits here; the controller's ResizeObserver owns live
  // reveal and intrinsic growth without a second layout pass per text frame.
  useLayoutEffect(() => {
    reapplyActiveMode()
  }, [catchUpCommitSeq, transcriptReconcileSeq, peerTimeline.activityEvents, reapplyActiveMode])
  const projectedActiveMirrorMsg = activeMirrorMsg?.id
    ? peerTimeline.messages.find(message => message.id === activeMirrorMsg.id)
      || activeMirrorMsg
    : activeMirrorMsgIdx >= 0
      ? peerTimeline.messages[activeMirrorMsgIdx] || activeMirrorMsg
      : activeMirrorMsg
  // A window detached from the latest message has no last row: its bottom is
  // not the conversation's tail, so tail-only presentation keys off -1.
  const lastVisibleMessageIndex = hasUnloadedNewer
    ? -1
    : displayedMessages.findLastIndex(message => !message.hidden)

  // The Thinking row a turn shows before its next reply exists.
  const turnStarting = tailTurnActive || questionPending
  // The settled footer reply's end (see replyFooters). It is state set from a
  // committed render's layout effect, so a discarded render cannot name a
  // reply, and it updates before paint. ChatView is mounted per chat (keyed
  // by its id), so it never carries one chat's settled reply into another.
  const [settledEnd, setSettledEnd] = useState(null)
  // One footer per complete answer. Only the current answer follows the live
  // surface: it keeps its line, without controls, while the same answer
  // continues (a question answered inside its row), and leaves it to the new
  // reply when another turn starts. A visible owner message settles the
  // answer before it even while the run that wrote it continues; Branch on
  // such an answer waits for its footer's `branchReady`.
  const footerLiveIndex = showActiveAssistantSurface
    ? (activeMirrorMsgIdx >= 0 ? activeMirrorMsgIdx : messages.length) : -1
  const runningRoot = tailTurnActive
    ? assistantReplyRoot({ role: 'assistant', id: activeAssistantMessageId || streamAssistantMessageId })
    : null
  // Shown words and the block's site belong to the server. Compact
  // transcript tool rows and tab-arrival time have no placement authority.
  // Where the block sits, one decision every consumer below reads: the
  // panel, the traces, the nudge and the reply footers (ownerBlockPlacement).
  const ownerPinAt = ownerPinned ? ownerPin.at : null
  const ownerSitePlacement = useMemo(() => ownerBlockPlacement({
    messages: displayedMessages, siteRunId: ownerBlockRunId, rootOf: assistantReplyRoot, hasUnloadedNewer,
  }), [displayedMessages, ownerBlockRunId, hasUnloadedNewer])
  const ownerPlacement = useMemo(() => (ownerPinAt ? ownerBlockPlacement({
    messages: displayedMessages, siteRunId: ownerBlockRunId, rootOf: assistantReplyRoot,
    pin: ownerPinAt, hasUnloadedNewer,
  }) : ownerSitePlacement), [displayedMessages, ownerBlockRunId, ownerPinAt, hasUnloadedNewer, ownerSitePlacement])
  // A new pin is taken where the block sits unpinned: a pin that no longer
  // holds (a lapsed grace, nothing it held still live) leaves that place.
  const ownerPinFrom = ownerSitePlacement.identity
  const ownerPresentation = ownerBlockPresentation({
    aside: ownerAside, hidden: ownerRequestsHidden, detached: ownerPlacement.detached, sending: ownerPin.sending, folds: ownerPin.folds,
  })
  // Submit's press folds the block's unanswered entries away in its own
  // commit, a geometry change without a message: synchronize the scroll
  // controller's one layout pass to that commit (as for source handoffs), so
  // the reservation and the reader's mode are applied before it paints.
  const ownerFoldedForSend = ownerPin.folds && ownerPin.sending.length > 0
  useLayoutEffect(() => {
    reapplyActiveMode()
  }, [ownerFoldedForSend, reapplyActiveMode])
  // Answer records, unlike the open block, still use the server-owned anchor.
  const ownerRecordPlaces = useMemo(() => recordPlaces(recordedMessages, { rootOf: assistantReplyRoot, savedCount }), [recordedMessages, savedCount])
  const ownerBlockAt = ownerPlacement.at
  useLayoutEffect(() => { ownerBlockClaimRef.current = ownerPlacement.claim }, [ownerPlacement])
  // The file chooser the block opened holds it as focus does.
  useLayoutEffect(() => {
    handleOwnerBlockEngaged('chooser', ownerAnswerFiles.picking, ownerPinFrom, ownerLiveIds)
  }, [handleOwnerBlockEngaged, ownerAnswerFiles.picking]) // eslint-disable-line react-hooks/exhaustive-deps -- pinned where it is drawn when the chooser opens
  // The turn's Thinking row is drawn (the pending reply below), unless the
  // reply the run is writing already ends the transcript: after a hidden
  // same-run delivery its next segment starts empty, and that reply's live
  // stretch already shows the work, so the segment's first event extends it
  // in place instead of collapsing a separate row into it.
  const replyPending = tailTurnActive && streamItems.length === 0 && !loading && !showActiveAssistantSurface
  const runningReplyPending = replyPending
    && runningReplyAtTail(displayedMessages, lastVisibleMessageIndex, runningRoot)
  const thinkingShown = replyPending && !runningReplyPending
  const footers = useMemo(() => replyFooters({
    messages: peerTimeline.messages, replyGroups, liveIndex: footerLiveIndex,
    lastVisibleIndex: lastVisibleMessageIndex, offset, turnStarting, settledEnd, runningRoot,
    questionPending, thinkingShown, endsBeforeLatest: hasUnloadedNewer,
  }), [peerTimeline.messages, replyGroups, footerLiveIndex,
    lastVisibleMessageIndex, offset, turnStarting, settledEnd, runningRoot, questionPending, thinkingShown,
    hasUnloadedNewer])
  const footerEnd = footers.current?.end ?? null
  useLayoutEffect(() => {
    if (!turnStarting) {
      setSettledEnd(footerEnd)
    }
  }, [turnStarting, footerEnd])
  // At most the first loaded answer can begin before the history page. Its
  // start is read lazily (abortable, retryable), whether it is historical or
  // the current answer.
  const truncatedFooter = [...footers.byGroup.values()].some(item => item.truncated)
  const [stretchStartRows, requestStretchStart] = useStretchPrefix(
    chatId, truncatedFooter ? offset : 0, { timeoutMs: CHAT_FETCH_TIMEOUT_MS },
  )
  // Copy shows when an answer settled with prose to copy (footerHasCopy) and
  // builds its text only when pressed, from the transcript as it is then.
  // The handler is stable and each answer's References rows keep their
  // identity, so the footer gives an unchanged settled answer no new props on
  // a streamed frame.
  const copyReadRef = useRef(null)
  useLayoutEffect(() => {
    copyReadRef.current = {
      footers,
      context: {
        startRows: stretchStartRows, messages: peerTimeline.messages, offset,
        slots: peerTimeline.slots, positions: peerTimeline.positions,
        displayKeys: assistantDisplayKeys, liveQuestionId: answerableQuestionId,
      },
    }
  })
  const copyAnswer = useCallback((button, answerKey) => {
    const { footers: current, context } = copyReadRef.current
    const footer = [...current.byGroup.values()].find(item => item.group.rows[0].key === answerKey)
    const parts = footerCopyParts(footer, context)
    return parts?.length ? stretchClipboard(parts, button?.closest('.chat__list')) : null
  }, [])

  const fileDragHandlers = createFileDragHandlers({
    getDepth: () => fileDragDepthRef.current,
    setDepth: depth => { fileDragDepthRef.current = depth },
    setActive: setFileDropActive,
    onFiles: uploadGate.addFiles,
  })
  const reservedSteerMessage = combineOwnerMessagesForDisplay(
    pendingQueue.steerReservedMessages,
  )
  // A reader who is not at the tail keeps their place when they steer, so the
  // message's own row can be out of view, or scroll away while it waits.
  const [steerNoteEl, steerNoteRef] = useNudgeTargetRef()
  const steerNoteOffscreen = useOffscreenNudge(
    scrollRef, !hidden && reservedSteerMessage != null, steerNoteEl, footRef,
  )

  // A DB refresh may commit the steer before its cut reaches this socket.
  // Keep the identity-owned active row in its transcript slot through that
  // handoff; moving it to the tail would paint the owner message above it.
  const renderAssistantReply = (group, footerPart = ownerFooterApart.has(group) ? 'apart' : 'inside') => {
    if (!group) return null
    const activeIndex = showActiveAssistantSurface
      ? group.rows.findIndex(row => row.index === (activeMirrorMsgIdx >= 0 ? activeMirrorMsgIdx : messages.length))
      : -1
    const active = activeIndex >= 0
    const replyRoot = assistantReplyRoot(group.rows[0].message)
    // The running run is still writing this reply (see runningRoot).
    const continuingRun = !!runningRoot && replyRoot === runningRoot
    const running = continuingRun || (active && activeAssistantIsStreaming)
    const tail = group.rows.at(-1)
    const groupFooter = footers.byGroup.get(group)
    const last = active || (lastVisibleMessageIndex >= 0
      && group.lastVisibleIndex === lastVisibleMessageIndex)
    // The running reply carries the turn's live state until its next segment
    // has content (runningReplyPending).
    const liveTail = runningReplyPending && !active && last
    const Reply = footerPart === 'only' ? ReplyFooter : AssistantReply
    return <Reply
      key={footerPart === 'only' ? `${group.rows[0].key}:footer` : group.rows[0].key}
      footerPart={footerPart}
      replyGroup={group}
      activeRowIndex={activeIndex}
      activeMirrorMsg={active ? projectedActiveMirrorMsg : tail.message}
      activitySourceBlocks={active ? activeMirrorMsg?.blocks : tail.message.blocks}
      useDbActivePayload={active ? useDbActivePayload : true}
      hasLivePayload={active && hasLiveAssistantPayload}
      streamItems={active ? streamItems : null}
      chatId={chatId}
      onQuestionAnswer={doSendSilent}
      onQuestionSubmitIntent={prepareQuestionSubmission}
      onQuestionSubmitCancel={cancelQuestionSubmission}
      onResume={activeAssistantIsStreaming && active ? undefined : handleResume}
      onChooseModel={showPicker ? handleChooseModel : undefined}
      onRefusalFreshSession={canStartFreshSession ? handleRefusalFreshSession : undefined}
      canContinueAnyway={canContinueAnyway}
      helperChat={!!helperDelegationId}
      helperParentChatId={helperParentChatId}
      resumeState={resumeState}
      onInternalNav={internalNav}
      autoResumeEnabled={last && autoResumeEnabled}
      autoResumeAvailable={last && showAutoResumeControl}
      autoResumeSaving={last && autoResumeSaving}
      autoResumeError={last && autoResumeErrorSource === 'card' ? autoResumeError : ''}
      onAutoResumeChange={last ? handleAutoResumeChange : undefined}
      limitResetElapsed={last && limitResetElapsed}
      recoveryCredit={last ? pendingLimitRecoveryCredit : null}
      handoff={last ? serverHandoff : null}
      submissionBlocked={providerSwitching}
      liveQuestionId={answerableQuestionId}
      pendingQuestionRef={pendingQuestionRef}
      resumeCardRef={resumeCardRef}
      isStreaming={running && groupFooter?.state !== 'settled'}
      running={running}
      isLastMsg={last}
      liveTail={liveTail}
      previousMsg={last ? previousVisibleMessage(peerTimeline.messages, tail.index) : null}
      // Each complete answer keeps its own footer; only one the running turn
      // is still writing, or briefly the one it is leaving, has no controls.
      footer={groupFooter?.state ?? null}
      copyPending={footerCopyPending(groupFooter, stretchStartRows)}
      copy={footerHasCopy(groupFooter, {
        startRows: stretchStartRows, messages: peerTimeline.messages, liveQuestionId: answerableQuestionId,
      })
        ? copyAnswer : undefined}
      metaVisible={!!groupFooter && visibleMessageMetaKey === group.rows[0].key}
      onRevealMeta={groupFooter ? showMessageMeta : undefined}
      onFooterIntent={groupFooter?.truncated ? requestStretchStart : undefined}
      // References sit in the answer footer. While the answer continues they
      // keep their place, held and unusable, so submitting an answer cannot
      // move the transcript; they are usable again once it settles.
      stretchSourceRows={groupFooter?.sourceRows ?? null}
      // A chat an app owns stays with that app: no Branch.
      onBranch={groupFooter?.branchReady && onBranchChat && chatInfo?.created_by_app_id == null ? branchFromReply : undefined}
      suppressedQuestionKeys={showActiveAssistantSurface ? streamItemQuestionKeys : null}
      sealedSteerAssistant={active ? sealedSteerAssistant : sealedAssistantBeforeSteer(messages, group.start)}
    />
  }
  // A branch marks where its copied history ends (BranchOrigin). The divider
  // renders only when that position is within the loaded page.
  const branchOrigin = chatInfo?.branch_origin
  const branchOriginIndex = Number.isInteger(branchOrigin?.through_count)
    ? branchOrigin.through_count : null
  const branchOriginRow = branchOriginIndex != null
    ? <BranchOrigin key="branch-origin" origin={branchOrigin} onInternalNav={internalNav} />
    : null
  const branchOriginAtEnd = branchOriginIndex != null
    && branchOriginIndex === offset + displayedMessages.length
  // Sharing a project starts its agents over: mark which messages above this
  // chat's agent never got.
  const agentUnseenCount = chatInfo?.agent_unseen_count || null
  const agentStartsRow = agentUnseenCount ? <AgentStartsHere key="agent-starts-here" /> : null
  const agentStartsAtEnd = agentUnseenCount === offset + displayedMessages.length
  // Answers, Restart presses and secure inputs the records drawn here show;
  // they leave the block.
  const ownerRecordedSettlements = recordedSettlements(recordedMessages.map((msg, i) => peerTimeline.messages[i] || msg))
  // The chat's open requests: one block, never part of the saved transcript,
  // after row `ownerBlockAt` or at the end.
  const ownerBlock = (
    <OwnerRequestsPanel
      key={OWNER_REQUESTS_ROW_KEY}
      chatId={chatId}
      requests={shownOwnerRequests}
      authoritative={ownerProjectionFresh}
      hidden={ownerRequestsHidden}
      offscreen={hidden}
      placementHidden={ownerPlacement.detached}
      onSubmitAnswers={submitOwnerAnswers}
      onPressRestart={guestViewer ? undefined : pressOwnerRestart}
      onMute={guestViewer ? undefined : muteOwnerRequests}
      onInternalNav={internalNav}
      onEngagedChange={(engaged, how) => handleOwnerBlockEngaged('panel', engaged, ownerPinFrom, ownerLiveIds, { ...how, quiet: Boolean(how?.seen) && ownerTurnStarting })}
      onSubmitAccepted={handleOwnerBlockSubmitted}
      onDrawsChange={setOwnerBlockDraws}
      onRescue={rescueOwnerDraft}
      attachControl={ownerAnswerFiles.attachControl}
      attachRef={ownerAnswerFiles.attachRef}
      attachClosedAtOnce={ownerAnswerFiles.closedAtOnce}
      rowNodeRef={ownerRequestRef}
      presentation={ownerPresentation}
      recorded={ownerRecordedSettlements}
      pressed={pressOutcomes(answeredMessages, ownerPresses)}
    />
  )
  const ownerTracePlaces = questionTracePlaces(
    recordedMessages, ownerRequestsHidden ? [] : traceRequests(shownOwnerRequests, ownerClosedAwaitingRecord, recordedMessages),
    ownerBlockAt, ownerPresentation,
    { rootOf: assistantReplyRoot, places: ownerRecordPlaces, pressed: ownerPresses.map(press => press.id) },
  )
  // An unanswered neighbour of an answered record at its own asking reply
  // belongs AFTER that record, which stands where the block was: saved-data
  // placement, the same after reload. From Submit's press, while the answers
  // are on their way, the questions left open at the block's reply already
  // take that row, so nothing moves when the record replaces them. Older
  // marks at that reply remain in their old slots.
  const traceAfterAnswerIds = new Set()
  if (ownerFoldedForSend && ownerPresentation.sending.length && ownerBlockAt != null) {
    const blockRoot = assistantReplyRoot(displayedMessages[ownerBlockAt])
    for (const request of shownOwnerRequests) {
      if (request.asking_run_id === blockRoot && !ownerPresentation.sending.includes(request.id)) traceAfterAnswerIds.add(request.id)
    }
  }
  recordedMessages.forEach((message, i) => {
    if (!isAnswerRecord(message) || !message.owner_answers?.length) return
    const recordAt = ownerRecordPlaces.get(i) ?? i
    for (const asked of message.owner_unanswered || []) {
      if (asked?.id && assistantReplyRoot(displayedMessages[recordAt]) === asked.asking_run_id) {
        traceAfterAnswerIds.add(asked.id)
      }
    }
  })
  // Keyed by the reply they belong to, never its index in this window, so a
  // history prepend or a new segment never remounts a mark.
  const ownerTraceRowsOf = (kind, keep) => new Map([...ownerTracePlaces].map(([at, asked]) => [at,
    asked.filter(item => keep(traceAfterAnswerIds.has(item.id))),
  ]).filter(([, asked]) => asked.length).map(([at, asked]) => {
    const root = assistantReplyRoot(displayedMessages[at])
    const rowKey = `${kind}:${root || messageKey(displayedMessages[at], offset + at)}`
    return [at, <AsideTrace key={rowKey} chatId={chatId} rowKey={rowKey} asked={asked} />]
  }))
  const ownerTraceRows = ownerTraceRowsOf('owner-trace', after => !after)
  const ownerTraceAfterRows = ownerTraceRowsOf('owner-trace-after', after => after)
  // What the chat places after a reply (the block, an answered block, the
  // line one left) is part of that message, as the request card was: the
  // reply's footer (time, Copy, Branch, References) follows them, drawn apart
  // after the last of them (AssistantReply's footerPart).
  // The block counts while it draws something: open requests, or what this
  // view is still sending or pressed.
  // A held entry the server no longer lists (a pressed Restart now) still
  // draws, as the panel reports. Its report only adds: the open list decides
  // the first render, so the opening scroll restore sees the final layout.
  const ownerBlockShows = (!hasUnloadedNewer || ownerPinned) && (ownerBlockDraws
    || (ownerPresentation.showOpenEntries && shownOwnerRequests.length > 0))
  // The nudge points at the block only where it draws open entries.
  const ownerRequestNudgeShown = ownerRequestsNeedOwner
    && !turnActive && ownerRequestOffscreen
    && ownerBlockShows && ownerPresentation.showOpenEntries
  const openQuestionEl = shownOwnerRequests.length > 0 && ownerPresentation.showOpenEntries ? ownerRequestEl : pendingQuestionEl
  const finalQuestionSubmitVisible = useVisibleQuestionSubmit(
    scrollRef, footRef, isTouchPrimary() && (shownOwnerRequests.length > 0 || hasPendingQuestion),
    openQuestionEl,
  )
  const jumpToLatestVisible = hasUnloadedNewer || (!finalQuestionSubmitVisible && jumpToLatestShown({
    // A send-owned PIN_USER_MSG is the expected latest-turn location, not a
    // reader escape. Its keyboard-close reachability floor can temporarily
    // extend the physical tail before the viewport grows, so suppress the
    // navigation affordance until either the pin hands off or the reader
    // scrolls into an ordinary anchor.
    awayFromTail: awayFromLatest && !following && !pinning,
    questionNudgeShown: questionNudgeShown || ownerRequestNudgeShown,
    blockNudgeShown,
    resumeNudgeShown,
  }))
  const offscreenControlsVisible = questionNudgeShown
    || ownerRequestNudgeShown
    || blockNudgeShown
    || resumeNudgeShown
    || jumpToLatestVisible
  const ownerPlacedAt = [
    ownerBlockShows ? ownerBlockAt : null,
    ...ownerTraceRows.keys(),
    ...recordedMessages.flatMap((msg, i) => {
      const projected = peerTimeline.messages[i] || msg
      return isAnswerRecord(projected) ? [ownerRecordPlaces.get(i) ?? i] : []
    }),
  ]
  const ownerFooterApart = new Map()
  for (const at of ownerPlacedAt) {
    const host = replyHostAt(displayedMessages, at, replyGroups)
    if (host && footers.byGroup.get(host.group)?.state != null) ownerFooterApart.set(host.group, host.tail)
  }
  const ownerFooterRows = new Map([...ownerFooterApart].map(([group, tail]) => [tail, renderAssistantReply(group, 'only')]))
  const appendedReply = replyGroups.get(messages.length)
  const activeAssistantSurface = activeMirrorMsgIdx < 0 && appendedReply?.start === messages.length
    ? renderAssistantReply(appendedReply) : null


  // An answered block, drawn the same while its answers wait and once saved.
  const answerRecordRow = (msg, i) => (
    <li key={`owner-answers-${msg.cid || msg.id || msg.ts || i}`} className="chat__msg chat__msg--assistant owner-requests-record" data-key={messageKey(msg, offset + i)}>
      <AnsweredBlock answers={msg.owner_answers}
        attachments={msg.attachments} chatId={chatId} onInternalNav={internalNav} />
    </li>
  )

  const pane = (
    <div
      ref={chatRef}
      className={`chat${showEmpty || showLoadError ? ' chat--empty' : ''}`}
      onDragEnter={fileDragHandlers.onDragEnter}
      onDragOver={fileDragHandlers.onDragOver}
      onDragLeave={fileDragHandlers.onDragLeave}
      onDrop={fileDragHandlers.onDrop}
    >
      {ownerAnswerFiles.input}
      {fileDropActive && (
        <div className="chat__file-drop-target" aria-hidden="true">
          <div className="chat__file-drop-card">Drop files into the message composer</div>
        </div>
      )}
      {/* Single polite live region — announces state transitions only.
          aria-atomic keeps the full phrase together for NVDA/VoiceOver. */}
      <div
        className="chat__sr-status"
        aria-live="polite"
        aria-atomic="true"
        aria-relevant="text"
      >
        {ariaStatus}
      </div>
      <div
        className="chat__sr-status"
        aria-live="polite"
        aria-atomic="true"
        aria-relevant="text"
      >
        {buildPhaseStatus}
      </div>
      <ChatPanels
        panels={panels}
        chatId={chatId}
        chatInfo={chatInfo}
        chatTitle={listFacts?.title || ''}
        embedded={embedded}
        canReadUsage={canReadUsage}
        started={!neverStarted}
        liveContext={liveContext}
        onCompact={() => { void runCompactCommand('', null) }}
        diffEntries={chatDiffEntries}
        changesReturnFocusRef={changesReturnFocusRef}
      />
      {/* Above whichever body is showing: the welcome and the load error fill
          the chat, so a line after them would end up behind the composer. */}
      {!helperDelegationId && (people.several || listFacts?.shared) && (
        <Suspense fallback={null}>
          <SharedChatPeopleLine
            chatId={chatId}
            shared={!!listFacts?.shared}
            people={people}
            viewer={viewer}
            onOpen={embedded ? null : () => showPanel('sharing')}
          />
        </Suspense>
      )}
      {showEmpty && (
        <div className="chat__empty-wrap">
          {embedded && !embedGreeting ? (
            // Guidance is the current contextual instruction and therefore
            // takes precedence. Older apps keep their quick-action chips until
            // they deliberately migrate; an app may also choose a bare composer.
            typeof guidance === 'string' && guidance.trim() ? (
              <div className="chat__empty chat__empty--embed chat__empty--guidance">
                <p className="chat__empty-guidance">{guidance}</p>
              </div>
            ) : Array.isArray(quickActions) && quickActions.length > 0 ? (
              <div className="chat__empty chat__empty--embed chat__empty--chips">
                <div className="chat__quick-actions" role="list">
                  {quickActions.slice(0, 4).map((action, i) => (
                    <button
                      key={i}
                      type="button"
                      className="chat__quick-action-chip"
                      role="listitem"
                      onClick={() => restoreComposerText(action.prompt)}
                    >
                      {action.label}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              // Embedded chat with no quick-action chips: render nothing. The
              // embed peeks past the collapsed pill, and any greeting text
              // leaks into the app surface. The empty composer is enough.
              <div className="chat__empty chat__empty--embed" />
            )
          ) : (
            <div className="chat__empty">
              <ChatLandingGreeting onSuggestion={restoreComposerText} draft={input} />
              {newChatStatusMessage && (
                <>
                  <p className="chat__empty-sub" role="status">
                    {newChatStatusMessage}
                  </p>
                  {newChatSession.failure
                    && newChatSession.failure !== 'queue'
                    && onNewChatRetry && (
                    <button
                      type="button"
                      className="chat__empty-action"
                      onPointerDown={event => event.preventDefault()}
                      onClick={onNewChatRetry}
                    >
                      Retry
                    </button>
                  )}
                </>
              )}
            </div>
          )}
        </div>
      )}
      {!embedded && !readOnly && (
        // Accepted or waiting to be sent, a first message may have no row yet.
        <NewChatLayers text={input} hidden={hidden}
          active={showEmpty && !hadMessagesRef.current && pendingQueue.pendingMessages.length === 0} />
      )}
      {showLoadError && (
        <div className="chat__empty-wrap">
          <div className="chat__empty">
            <p className="chat__empty-title">Couldn't load this chat.</p>
            <p className="chat__empty-sub">
              {activationRetrying
                ? 'Trying again…'
                : 'Check your connection and try again.'}
            </p>
            <button
              type="button"
              className="chat__empty-action"
              onClick={retryActivation}
            >
              Retry
            </button>
          </div>
        </div>
      )}
      {!showEmpty && !showLoadError && (
      <div
        className="chat__scroll"
        ref={scrollRef}
        onScroll={handleScroll}
        // An empty clip hides the text and refuses taps like `visibility:
        // hidden`, which every element of the transcript would inherit: hiding
        // and showing it again restyled the whole chat twice per opening.
        style={transcriptPaintable ? undefined : { clipPath: 'inset(100%)' }}
        aria-hidden={transcriptPaintable ? undefined : 'true'}
      >
        <AppBlockChatContext.Provider value={appBlockChat}>
        <LocalAnswersContext.Provider value={localAnswerIntents}>
        <DraftContext.Provider value={readOnly ? null : appendToComposer}>
        <ChatReaderContext.Provider value={reader}>
        <PeerTimelineContext.Provider value={peerRecords}>
        <RevealInChatContext.Provider value={revealOpenedPart}>
        <ul className="chat__list" style={{ minHeight: 0, '--chat-list-top-inset': `${PIN_OFFSET}px` }}>
          {/* One keyed list, so the block of open requests keeps its state
              when it moves from its place in the conversation to the end. */}
          {[
          ...withOwnerBlock(withRecordsInPlace([...displayedMessages.map((msg, i) => {
            // Every row's output starts with its peer slot, so the branch
            // divider rides there, before the first row after the copied history.
            const peerRows = [
              offset + i === branchOriginIndex ? branchOriginRow : null,
              offset + i === agentUnseenCount ? agentStartsRow : null,
              <PeerTimelineRows key={`peer-slot-${msg.cid || msg.id || msg.ts || i}`} notes={peerTimeline.slots.get(i)} chatId={chatId} onInternalNav={internalNav} />,
            ]
            const replyGroup = replyGroups.get(i)
            if (replyGroup) return i === replyGroup.start
              ? [...peerRows, renderAssistantReply(replyGroup), ...(replyGroup.end === i && ownerTraceRows.has(i) ? [ownerTraceRows.get(i)] : [])]
              : ownerTraceRows.has(i) ? [ownerTraceRows.get(i)] : []
            const projectedMsg = peerTimeline.messages[i] || msg
            if (projectedMsg.hidden) {
              // A hidden request continuation keeps its answered block where it
              // was answered, from the commit that accepted it. A closure
              // without answers leaves only its trace (ownerTraceRows).
              if (isMessageApproval(projectedMsg)) return [...peerRows, (
                <MessageApprovalRecord key={`owner-approval-${msg.cid || msg.id || msg.ts || i}`} chatId={chatId}
                  rowKey={messageKey(msg, offset + i)} answers={projectedMsg.owner_answers} />
              )]
              return isAnswerRecord(projectedMsg) && projectedMsg.owner_answers?.length
                ? [...peerRows, answerRecordRow(projectedMsg, i)] : [...peerRows]
            }
            const ownerBatch = ownerMessageBatch(displayedMessages, i)
            if (ownerBatch && !ownerBatch.first) return [...peerRows]
            const renderedMsg = ownerBatch
              ? combineOwnerMessagesForDisplay(
                  peerTimeline.messages.slice(ownerBatch.start, ownerBatch.end + 1),
                )
              : projectedMsg
            // Product rows that keep role=user (continuations, added side
            // questions) take the full-width marker lane, not a bubble.
            const markerRow = isContinuationMessage(msg)
              || isSideQuestionMessage(msg)
            const renderedEndIndex = ownerBatch?.end ?? i
            // Assistant replies have already been handled above. Owner and
            // product rows retain their existing scroll and metadata identity.
            const dataKey = messageKey(msg, offset + i)
            // User rows key + pin on the stable cid so the optimistic→confirm
            // display-ts update never remounts the row (which would drop the
            // pin target mid-swap). data-ts stays for the revealed metadata row.
            const ownerUserMessage = isOwnerUserMessage(renderedMsg)
            const userCid = ownerUserMessage ? cidOf(renderedMsg) : null
            const copyText = ownerUserMessage ? messageCopyText(renderedMsg) : ''
            const hasMessageMeta = Boolean(copyText || (ownerUserMessage && renderedMsg.ts))
            // A guest always shares the chat with its owner, so the owner's
            // rows sit on the left for them even before the guest writes.
            const authorship = (people.several || viewer?.role === 'guest') && ownerUserMessage
              ? messageAuthorship(renderedMsg, viewer, people.ownerHandle || viewer?.ownerHandle || '')
              : null
            return [...peerRows, (
            <li
              key={userCid || msg.id || msg.ts || `${msg.role}-${i}`}
              className={`chat__msg chat__msg--${markerRow ? 'marker' : msg.role}${authorship && !authorship.own ? ' chat__msg--others' : ''}`}
              tabIndex={-1}
              ref={renderedEndIndex === lastUserIdx ? setLastUserMsgRef : null}
              data-key={dataKey}
              data-cid={userCid || undefined}
              data-ts={ownerUserMessage && renderedMsg.ts ? String(renderedMsg.ts) : undefined}
              onClick={hasMessageMeta
                ? (event) => showMessageMeta(event, dataKey)
                : undefined}
            >
              {authorship?.label && <span className="chat__author">{authorship.label}</span>}
              <MsgContent
                msg={renderedMsg}
                chatId={chatId}
                messageKey={dataKey}
                onInternalNav={internalNav}
              />
              <MessageMetaRow
                timestamp={ownerUserMessage ? renderedMsg.ts : null}
                copyText={copyText}
                visible={visibleMessageMetaKey === dataKey}
              />
            </li>
          )]
          }), ...waitingRecords.map((msg, i) => (msg.owner_answers?.length ? [answerRecordRow(msg, savedCount + i)] : []))], ownerRecordPlaces).map((rows, i) => ownerTraceAfterRows.has(i) && i !== ownerBlockAt
            ? [...rows, ownerTraceAfterRows.get(i)] : rows), ownerBlockAt,
          // At the block's own reply that trace follows the block: the record
          // that replaces its sent entries is drawn just before it.
          ownerTraceAfterRows.has(ownerBlockAt) ? [ownerBlock, ownerTraceAfterRows.get(ownerBlockAt)] : ownerBlock, ownerFooterRows),
          ...(activeMirrorMsgIdx < 0 && activeAssistantSurface
            ? [activeAssistantSurface]
            : []),
          // A fresh branch with nothing after its copied history yet.
          branchOriginAtEnd && branchOriginRow,
          agentStartsAtEnd && agentStartsRow,

          thinkingShown && (
            <li key="pending-reply" className="chat__msg chat__msg--assistant chat__msg--pending-reply">
              {/* The placeholder occupies the same wrapper and shared header as
                  the first real activity stretch, so event promotion cannot
                  change its alignment. The hook remains a presence probe only. */}
              <div className="chat__tools chat__thinking">
                <div className="chat__activity chat__activity--running">
                  <ActivityLineHeader
                    text="Thinking"
                    displayState="running"
                    iconKind="reasoning"
                    ariaLabel="Thinking, in progress"
                    reserveInteractiveGeometry
                  />
                </div>
              </div>
            </li>
          ),

          <PeerTimelineRows key="peer-slot-tail" notes={peerTimeline.slots.get(displayedMessages.length)} chatId={chatId} onInternalNav={internalNav} />,

          /* Steering is accepted locally before the provider control channel
             acknowledges it. Keep the durable rows out of the actionable
             queue, but render them in their eventual transcript position now:
             after the active assistant segment. The authoritative cut seals
             that segment and replaces these provisional rows with the same
             cid-keyed messages, so provider latency never hides owner text. */
          reservedSteerMessage && (() => {
            const cid = cidOf(reservedSteerMessage)
            const dataKey = `steer-pending-${cid || 'batch'}`
            const copyText = messageCopyText(reservedSteerMessage)
            return (
              <li
                key={cid || dataKey}
                className="chat__msg chat__msg--user"
                tabIndex={-1}
                data-key={dataKey}
                data-cid={cid || undefined}
                data-ts={reservedSteerMessage.ts ? String(reservedSteerMessage.ts) : undefined}
                data-steer-pending="true"
                onClick={copyText
                  ? event => showMessageMeta(event, dataKey)
                  : undefined}
              >
                <MsgContent
                  msg={reservedSteerMessage}
                  chatId={chatId}
                  messageKey={dataKey}
                />
                <SteerSendingNote
                  noteRef={steerNoteRef}
                  concealed={visibleMessageMetaKey === dataKey}
                />
                <MessageMetaRow
                  timestamp={reservedSteerMessage.ts || null}
                  copyText={copyText}
                  visible={visibleMessageMetaKey === dataKey}
                />
              </li>
            )
          })(),
          ownerBlockAt == null && ownerBlock,
          ]}
        </ul>
        </RevealInChatContext.Provider>
        </PeerTimelineContext.Provider>
        </ChatReaderContext.Provider>
        </DraftContext.Provider>
        </LocalAnswersContext.Provider>
        </AppBlockChatContext.Provider>

        <div className="spacer-dynamic" ref={spacerRef} aria-hidden="true" />
      </div>
      )}

      <div ref={footRef} className="chat__foot">
        {/* Foot order, top to bottom:
            floating actions overlay the transcript without joining the measured
            footer; handoff layer (progress, helpers, waits) → connection/retry →
            queued messages → composer remain in normal footer flow. The shell owns the one persistent
            offline explanation; the composer retains contextual send-failure copy.
            Transient trouble (a stream reattaching, an older page or activation
            that failed) recovers quietly with no note here. Only a state the
            owner must act on, such as "Connection lost — Retry", earns a place
            in this footer. */}
        <div className="chat__floating-actions">
          {/* Only short-lived navigation nudges may float over the transcript,
              so nothing persistent can cover the composer or an unanswered
              question. */}
          {connectionError !== 'disconnected'
            && offscreenControlsVisible && (
            <div className="chat__floating-transients">
              {offscreenControlsVisible && (
                <div className="chat__offscreen-nudges">
                  {/* Touches use the keyboard-safe path; mouse and keyboard retain
                      the native click path. */}
                  {/* When newer messages are not loaded, the jump still has
                      a distinct destination. Keep it above the local cue. */}
                  {jumpToLatestVisible && (
                    <button
                      type="button"
                      className="chat__jump-latest"
                      aria-label="Jump to the latest message"
                      title="Jump to latest"
                      {...composerAdjacentActionProps(followLatestIncludingUnloaded, {
                        activateOnTouchEnd: true,
                      })}
                    >
                      <ArrowDown size={18} strokeWidth={2.25} aria-hidden="true" />
                    </button>
                  )}
                  {resumeNudgeShown && (
                    <button
                      type="button"
                      className="chat__question-nudge chat__resume-nudge"
                      {...composerAdjacentActionProps(revealConversationTail, {
                        activateOnTouchEnd: true,
                      })}
                    >
                      {pendingLimitPark
                        ? autoResumeEnabled
                          ? (() => {
                              const label = formatResetTime(pendingLimitCheckAt)
                              return label
                                ? `Queued to retry ${label}`
                                : 'Queued to retry automatically'
                            })()
                          : limitResetElapsed
                            ? 'Ready to retry — availability unconfirmed'
                            : 'Provider limit reached — continuation available'
                        : pendingResumeBlock?.pause?.kind === 'restart' && !pendingResumeBlock.pause.manual
                          ? 'Paused for restart — continuing automatically'
                          : pendingResumeBlock?.pause?.kind === 'provider_refusal'
                            ? 'Model declined — choose how to continue'
                            : 'Turn paused — tap to resume'}
                    </button>
                  )}
                  {blockNudgeShown && (
                    <button
                      type="button"
                      className="chat__question-nudge"
                      {...composerAdjacentActionProps(
                        () => revealPendingQuestion(waitingBlock.node),
                        { activateOnTouchEnd: true },
                      )}
                    >
                      {waitingBlock.appName} is waiting for you — tap to view
                    </button>
                  )}
                  {/* The question cues come last, nearest the composer. */}
                  {questionNudgeShown && (
                    <button
                      type="button"
                      className="chat__question-nudge"
                      {...composerAdjacentActionProps(
                        () => revealPendingQuestion(pendingQuestionEl),
                        { activateOnTouchEnd: true },
                      )}
                    >
                      Möbius asked you something — tap to answer
                    </button>
                  )}
                  {ownerRequestNudgeShown && (
                    <button
                      type="button"
                      className="chat__question-nudge"
                      {...composerAdjacentActionProps(
                        () => revealPendingQuestion(ownerRequestEl),
                        { activateOnTouchEnd: true },
                      )}
                    >
                      Question waiting in chat — tap to view
                    </button>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
        {/* Handoffs slide behind input without changing footer clearance. */}
        <div ref={footHandoffsRef} className="chat__foot-handoffs">
          <ProgressRail
            items={progressRail}
            resetKey={goalPresentation?.id || visibleGoalObjective || 'build-progress'}
            ariaLabel={visibleGoalObjective ? 'Goal progress' : 'Build progress'}
            onClearItem={handleClearGoal}
            onActionItem={handleGoalRailAction}
          />
          {/* What this chat is still owed (helpers, armed waits, an idle
              park) stays beside the composer through running turns. A saved
              owner question outranks it, as it does the Goal helper headline,
              and needs the room. Its height joins the measured foot. */}
          <WaitingChip
            hidden={hasPendingQuestion}
            waits={armedWaits}
            helpers={ownedHelpers.rows}
            unlistedHelpers={ownedHelpers.unlistedHelpers}
            resourcePause={footResourcePause}
            foldWaits={footFoldWaits}
            handoff={turnActive ? null : serverHandoff}
            chatId={chatId}
            onCancel={handleCancelWait}
            onRevealRecovery={resumeCardEl ? () => revealPendingQuestion(resumeCardEl) : undefined}
            onRevealQuestion={openQuestionEl ? () => revealPendingQuestion(openQuestionEl) : undefined}
          />
        </div>
        {draftGoal !== null && <GoalDraftChip objective={draftGoal} />}
        {archived && !provisionalNewChat && (
          <ArchivedChatNotice onRestore={onRestoreArchived} />
        )}
        <ConnectionStatus
          error={connectionError}
          onRetry={retry}
        />
        {reservedSteerMessage && steerNoteOffscreen && (
          <SteerSendingRow
            key={cidOf(reservedSteerMessage)}
            message={reservedSteerMessage}
            fromQueue={cidOf(reservedSteerMessage) === traySteerCid}
          />
        )}
        <QueuedMessages
            items={pendingQueue.visiblePendingMessages}
            chatId={chatId}
            onCancel={cid => {
              // The row leaves the tray at once, so the chat box returns to
              // the draft now; the unsaved edit stays with the message, so a
              // cancel that fails loses nothing and reopening shows it.
              queuedComposerRef.current?.setAside(cid)
              void handleCancelPending(cid)
            }}
            onRetry={handleRetryRejected}
            onEditInComposer={cid => queuedComposerRef.current?.open(cid)}
            onStopEditing={fromKeyboard => queuedComposerRef.current?.back(fromKeyboard)}
            inComposerCid={queuedInComposer?.cid ?? null}
            inComposerSaving={!!queuedInComposer?.saving}
            onSteerOne={handleSteerOne}
            steerActive={turnActive && !hasPendingQuestion && deliveryReady}
            steerBusy={steerBusy || !liveControls.stop}
            turnActive={turnActive}
            online={online}
            restarting={restartPending}
            sharedGuest={sharedGuest}
            onSendHeld={sendHeldQueue}
            viewer={viewer}
          />
        <CompactionProgress
          progress={compactionProgress}
          busy={preparingCompaction}
          onContinue={continueCompaction}
          onStartOver={() => runCompactCommand('', null)}
          onStop={stopCompactCommand}
        />
        {sideQuestions.sideQuestion && (
          <LazySurface label="side-question-card" onDismiss={sideQuestions.close}>
            <SideQuestionCard
              sideQuestion={sideQuestions.sideQuestion}
              onAdd={sideQuestions.add}
              onClose={sideQuestions.close}
              onRetry={sideQuestions.retry}
            />
          </LazySurface>
        )}
        {uploadGate.pending && (
          <LazySurface label="shared-folder-upload-prompt" onDismiss={uploadGate.cancel}>
            <SharedFolderUploadPrompt
              pending={uploadGate.pending}
              onUploadAnyway={uploadGate.uploadAnyway}
              onCancel={uploadGate.cancel}
              onShared={uploadGate.folderShared}
            />
          </LazySurface>
        )}
        {readOnly && (
          <section className="chat__waits" aria-label="Read-only chat">
            <div className="chat__wait-card chat__archived-card">
              <p className="chat__archived-text">Read only: you can follow this chat but not write in it</p>
            </div>
          </section>
        )}
        {!readOnly && <ChatInputBar
          chatId={chatId}
          hidden={hidden}
          onInternalNav={internalNav}
          input={input}
          onInputChange={handleComposerInputChange}
          onInputIntent={composerEdited}
          onSubmit={provisionalNewChat ? handleProvisionalNewChatSubmit : handleSubmit}
          onSubmitSteer={provisionalNewChat
            ? handleProvisionalNewChatSubmit
            : handleSubmitSteer}
          inputRef={inputRef}
          // Stop and Steer act only on runtime truth, so a saved frame cannot
          // stop or send a queue: before it, the slot keeps the disabled
          // Send/mic, or the disabled Stop/Steer of a copy that caught up.
          sending={showTurnControls && composerBusy}
          stopReady={liveControls.stop}
          listening={listening}
          listeningRef={listeningRef}
          onToggleVoice={toggleVoice}
          onStop={() => { if (liveControls.stop) stopComposerWork() }}
          onSendQueue={sendHeldQueue}
          onSteer={handleSteer}
          canSteer={canSteer}
          // A guest is offered Stop only for a turn guests alone started.
          stopOffered={!guestViewer || guestMayStop}
          showSteer={showSteer}
          steerReady={!steerBusy && liveControls.stop}
          canRequestSteer={canRequestSteer}
          canSubmitSteer={canSubmitSteer}
          sendFailure={sendFailure}
          notice={compactionNotice(
            serverCompactingKind || (preparingCompaction ? 'compact' : null),
          )}
          submissionBlocked={
            (!activationSettled && !activationFailed)
            || providerSwitching
            || !!newChatSession?.submitted
          }
          questionBlocked={showTurnControls && hasPendingQuestion && !localAnswerIntents.some(record => record.body?.question_id === answerableQuestionId)}
          pendingFiles={pendingFiles}
          onAddFiles={uploadGate.addFiles}
          onRemoveFile={handleComposerRemoveFile}
          attachTriggerRef={attachTriggerRef}
          slashTriggerRef={slashTriggerRef}
          messageHistory={messageHistory}
          queuedMessages={pendingQueue.visiblePendingMessages}
          onSaveQueued={handleUpdatePending}
          queuedEditFiles={queuedEditFiles}
          onRemoveQueuedEditFile={removeQueuedEditFile}
          onDiscardQueuedEditFiles={discardQueuedEditFiles}
          draftAside={composerDraftAside}
          queuedComposerRef={queuedComposerRef}
          onQueuedInComposerChange={setQueuedInComposer}
          provider={chatInfo?.provider}
          projectRef={chatInfo?.project || null}
          leftButtons={
            <BrainUsageButton
              // A hidden instance paints no gauge (a handoff cover still
              // does); it reads usage when it is shown again.
              usageEnabled={!embedded && (!hidden || keepTranscriptPainted)}
              chatId={chatId}
              provider={agentInfo?.provider}
              providerSessionId={agentInfo?.session_id}
              model={selectedChatModel(agentInfo)}
              liveContext={liveContext}
              started={!neverStarted}
            >
              {({ icon, ariaLabel, providerUsage }) => (
              <ComposerPopover
                onOpenExtra={extra => openExtra(composerSlot(chatId), extra, composerItem(chatId, input))}
                triggerIcon={icon}
                providerUsage={providerUsage}
                triggerAriaLabel={embedded ? 'Attach files' : ariaLabel}
                chatInfo={showPicker || canRecoverModel ? agentInfo : null}
                showPicker={showPicker}
                canHandoff={canCondense}
                chatId={chatId}
                hidden={hidden}
                chatReady={activationSettled && !provisionalNewChat}
                onAttachClick={() => attachTriggerRef.current?.()}
                onSlashCommandsClick={embedded ? undefined : () => slashTriggerRef.current?.()}
                /* Derive live — `chatInfo.has_assistant_turns` is set
                   once on mount via the API and never refreshed when
                   the running turn finishes. Without this OR, sending
                   a message and getting a reply in the same session
                   would skip the cross-provider handoff confirmation:
                   the user could flip Claude ↔ Codex mid-chat without
                   confirming that the new provider starts a fresh session. */
                hasAssistantTurns={
                  (chatInfo?.has_assistant_turns ?? false)
                  || messages.some(m => m.role === 'assistant')
                }
                autoResumeEnabled={autoResumeEnabled}
                autoResumeSaving={autoResumeSaving}
                autoResumeError={
                  autoResumeErrorSource === 'settings' ? autoResumeError : ''
                }
                onAutoResumeChange={
                  embedded ? undefined : handleAutoResumeSettingsChange
                }
                onChangeChatInfo={mergeChatInfo}
                onNewChatChoice={provisionalNewChat ? onNewChatChoice : null}
                onOpenProviderSettings={onOpenProviderSettings}
                providerSwitchState={providerSwitchState}
                settingsSaveTailRef={settingsSaveTailRef}
                composerInputRef={inputRef}
                modelSelectionRequest={modelSelectionRequest}
                onOpenInspector={embedded ? undefined : () => showPanel('inspector')}
                onOpenSummary={embedded ? undefined : () => showPanel('summary')}
                onOpenSharing={embedded || helperDelegationId || provisionalNewChat
                  ? undefined : () => showPanel('sharing')}
                onOpenUsage={canReadUsage ? () => showPanel('usage') : undefined}
                onOpenNetwork={() => showPanel('network')}
                onOpenChanges={handleOpenChanges}
                initialChangeEntries={chatDiffEntries}
                creationApps={creationApps}
                onOpenArtifact={onOpenArtifact}
                appArtifacts={builtApps}
                appArtifactsReady={builtAppsReady && !hidden}
                onOpenAppArtifact={onOpenApp}
                embedded={embedded}
              />
              )}
            </BrainUsageButton>
          }
        />}
      </div>
    </div>
  )
  // The running answer goes last; what it shares with its saved copy counts once.
  const readLoadedPictures = () => ({
    messages: [...messagesRef.current, { role: 'assistant', blocks: streamItems }],
    offset: offsetRef.current,
    end: offsetRef.current + messagesRef.current.length,
    newer: hasUnloadedNewerRef.current,
  })
  // One helper preview per chat pane, docked beside it or a sheet over it:
  // opening another helper replaces the open one. Other previews opened inside
  // this chat (PaneHost.jsx) mount in it too.
  const paneWithPictures = (
    <SentAttachmentPreviews.Provider value={sentAttachmentPreviews}>
      <ChatPictures chatId={chatId} readTranscript={readLoadedPictures}>{pane}</ChatPictures>
    </SentAttachmentPreviews.Provider>
  )
  // Helpers are part of the agent's work, which a shared chat's guest isn't
  // sent: no preview host.
  return <ChatSurfaceHiddenContext.Provider value={hidden}><ChatGuestContext.Provider value={guestViewer}>
    <PaneHostProvider hostRef={chatRef}>
      {guestViewer ? paneWithPictures : (
        <HelperPanelHost chatId={chatId} hidden={hidden} hostRef={chatRef} composerRef={inputRef} embedded={embedded}
          onInternalNav={internalNav}>
          {paneWithPictures}
        </HelperPanelHost>
      )}
    </PaneHostProvider>
  </ChatGuestContext.Provider></ChatSurfaceHiddenContext.Provider>
}
