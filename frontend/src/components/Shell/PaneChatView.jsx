import { memo, useCallback, useEffect, useMemo, useRef } from 'react'
import ChatView from '../ChatView/ChatView.jsx'
import ErrorBoundary from '../ErrorBoundary/ErrorBoundary.jsx'
import { chatAppArtifactQueries } from '../../hooks/queries.js'
import { projectChatAppArtifacts } from './chatAppArtifactState.js'
import { samePaneChatProps } from './paneChatProps.js'
import { scheduleAfterBrowserPaint } from './scheduleAfterBrowserPaint.js'

// Per-chat binding for a tiled pane (design §2, M13). The single-mount ChatView
// in Shell closes every callback over the ONE global `activeChatId`; a second
// mounted ChatView bound to those closures would fire its stream-end, artifact,
// attention, and repair logic against the wrong chat. This wrapper parameterizes
// every such callback by its OWN chatId so each visible chat pane is self-bound.
//
// Rendered as a chatId-sorted flat sibling list in Shell (same stable-order rule
// as the app iframes): a cross-pane move or divider drag changes only the
// wrapper's rect, never its DOM position, so the ChatView never remounts and its
// stream + scroll survive. The wrapper `<div>` (rect, visibility, data-tab-key)
// lives in Shell; this component is only the ChatView + its error boundary.
//
// The FOCUSED pane's chatId equals today's activeChatId, so its wiring is
// byte-identical to the single-mount path — it simply arrives via chatId instead
// of the global. paneContentHeight forwards committed pane-geometry to the
// scroll controller (design §2, constraint 1).
function PaneChatView({
  chatId,
  paneId,
  newChatSession = null,
  onNewChatSubmit,
  onNewChatChoice,
  onNewChatRetry,
  projectId = null,
  onNewChatCommand,
  onBranchChat,
  creationApps = undefined,
  runtimeActive = true,
  keepTranscriptPainted = false,
  focusedPresentation = false,
  paneContentHeight,
  readingHandoff,
  onReadingHandoffDone,
  // Shell selects this chat's stable signal before React.memo compares props.
  // An unrelated chat can replace the global signal Map without crossing this
  // pane's render boundary.
  externalRunSignal,
  composerRequest,
  onComposerRequestHandled,
  composerTop = null,
  onSystemEvent,
  markStreamingStart,
  markStreamingEnd,
  refreshApps,
  refreshChats,
  markChatOwnerActivity,
  loadTheme,
  openAppWithIntent,
  onInternalNav,
  onOpenProviderSettings,
  onChatMissing,
  onFirstMessage,
  onDisplayReady,
  onChatBoundaryError,
  archived = false,
  setChatArchived,
}) {
  // A runtime-inactive pane (hidden in the other world, or a handoff cover)
  // renders its cached artifacts and reads when it becomes active, so the
  // same chat is not fetched once per mounted copy.
  const appArtifactsQuery = chatAppArtifactQueries.detail.useQuery(chatId, {
    enabled: runtimeActive && (!newChatSession || newChatSession.materialized),
  })
  const builtApps = useMemo(
    () => projectChatAppArtifacts(appArtifactsQuery.data),
    [appArtifactsQuery.data],
  )

  // A settled runtime verdict retires this view's Shell streaming marker even
  // when the run's terminal event was missed (for example a mid-stream provider
  // disconnect while the pane was hidden). markStreamingEnd is idempotent, so
  // this composes with the ordinary stream-end path.
  const handleRuntimeSettledIdle = useCallback(() => {
    markStreamingEnd(chatId)
  }, [chatId, markStreamingEnd])

  const handleStreamEnd = useCallback(({ continues } = {}) => {
    if (!continues) markStreamingEnd(chatId)
    // Every idle chat probes its broadcast once on activation and receives a
    // terminal 204. That is not a completed turn and must not turn ordinary
    // chat switching into an unrelated full apps/theme reconciliation. A real
    // `done` event always carries the boolean continuation fact; keep the
    // refresh only as a fallback for that committed-turn boundary (live app /
    // theme events normally update their own projections first).
    if (continues !== undefined) {
      refreshApps()
      loadTheme()
    }
  }, [chatId, markStreamingEnd, refreshApps, loadTheme])

  const handleFirstMessage = useCallback(() => {
    onFirstMessage?.(chatId)
    markChatOwnerActivity(chatId)
    // The server commits the fallback title with the first message. This one
    // fresh read restores that exact row (New chat -> message preview) without
    // bringing back the per-run start/finish refetches removed for performance.
    refreshChats()
  }, [chatId, markChatOwnerActivity, onFirstMessage, refreshChats])

  const handleOwnerActivity = useCallback(() => {
    markChatOwnerActivity(chatId)
  }, [chatId, markChatOwnerActivity])

  const handleMessageStart = useCallback(() => {
    markStreamingStart(chatId)
  }, [chatId, markStreamingStart])

  // Artifact opens stay pane-local, so a background chat never steals the
  // globally focused pane.
  const handleOpenApp = useCallback((app, { intent = '' } = {}) => {
    const target = app?.id ?? app?.slug ?? app
    void openAppWithIntent(target, intent, () => true, { paneId })
  }, [openAppWithIntent, paneId])

  // An item an app declares as its creation opens in that app, by its intent.
  const handleOpenArtifact = useCallback((item) => {
    if (item?.appId == null || !item.intent) return
    void openAppWithIntent(item.appId, item.intent, () => true, { paneId })
  }, [openAppWithIntent, paneId])

  const handleChatMissing = useCallback((missingId) => {
    onChatMissing?.(missingId, chatId)
  }, [chatId, onChatMissing])

  const displayReadyCancelRef = useRef(() => {})
  const handleDisplayReady = useCallback((readyChatId) => {
    displayReadyCancelRef.current()

    // ChatView reports layout readiness before the transcript's first paint.
    // Prepare that frame beneath the outgoing cover before promotion.
    displayReadyCancelRef.current = scheduleAfterBrowserPaint(
      () => onDisplayReady(paneId, readyChatId, focusedPresentation),
    )
  }, [focusedPresentation, onDisplayReady, paneId])

  useEffect(() => () => displayReadyCancelRef.current(), [])

  const handleRestoreArchived = useCallback(() => {
    void setChatArchived?.(chatId, false)
  }, [chatId, setChatArchived])

  return (
    <ErrorBoundary
      key={chatId}
      variant="inline"
      label="chat"
      recoveryKey={`chat:${chatId}`}
      onError={onChatBoundaryError}
    >
      <ChatView
        key={chatId}
        chatId={chatId}
        newChatSession={newChatSession}
        onNewChatSubmit={onNewChatSubmit}
        onNewChatChoice={onNewChatChoice}
        onNewChatRetry={onNewChatRetry}
        projectId={projectId}
        onNewChatCommand={onNewChatCommand}
        onBranchChat={onBranchChat}
        hidden={!runtimeActive}
        keepTranscriptPainted={keepTranscriptPainted}
        paneContentHeight={paneContentHeight}
        readingHandoff={readingHandoff}
        onReadingHandoffDone={onReadingHandoffDone}
        externalRunSignal={externalRunSignal}
        onStreamEnd={handleStreamEnd}
        onRuntimeSettledIdle={handleRuntimeSettledIdle}
        onFirstMessage={handleFirstMessage}
        onSystemEvent={onSystemEvent}
        onChatMissing={handleChatMissing}
        builtApps={builtApps}
        builtAppsReady={appArtifactsQuery.isSuccess}
        onOpenApp={handleOpenApp}
        creationApps={creationApps}
        onOpenArtifact={handleOpenArtifact}
        onInternalNav={onInternalNav}
        onOpenProviderSettings={onOpenProviderSettings}
        onMessageStart={handleMessageStart}
        onOwnerActivity={handleOwnerActivity}
        composerRequest={composerRequest}
        onComposerRequestHandled={onComposerRequestHandled}
        composerTop={composerTop}
        onDisplayReady={onDisplayReady ? handleDisplayReady : null}
        archived={archived}
        onRestoreArchived={setChatArchived ? handleRestoreArchived : undefined}
      />
    </ErrorBoundary>
  )
}

export default memo(PaneChatView, samePaneChatProps)
