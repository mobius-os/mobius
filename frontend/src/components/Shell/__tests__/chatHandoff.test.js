import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'

const shell = readFileSync(new URL('../Shell.jsx', import.meta.url), 'utf8')
const shellCss = readFileSync(new URL('../Shell.css', import.meta.url), 'utf8')
const intentNavigation = readFileSync(new URL('../useAppIntentNavigation.js', import.meta.url), 'utf8')
const paneChatView = readFileSync(new URL('../PaneChatView.jsx', import.meta.url), 'utf8')
const drawer = readFileSync(new URL('../../Drawer/Drawer.jsx', import.meta.url), 'utf8')
const drawerCss = readFileSync(new URL('../../Drawer/Drawer.css', import.meta.url), 'utf8')
const indexCss = readFileSync(new URL('../../../index.css', import.meta.url), 'utf8')
const chatSurfaceModel = readFileSync(new URL('../chatSurfaceModel.js', import.meta.url), 'utf8')
const workspaceChrome = readFileSync(new URL('../WorkspaceChrome.jsx', import.meta.url), 'utf8')
const chatView = readFileSync(new URL('../../ChatView/ChatView.jsx', import.meta.url), 'utf8')
const scrollMode = readFileSync(new URL('../../ChatView/useScrollMode.js', import.meta.url), 'utf8')
const scrollRestore = readFileSync(new URL('../../ChatView/scroll/restore.js', import.meta.url), 'utf8')
const detailCache = readFileSync(new URL('../../../lib/chatDetailCache.js', import.meta.url), 'utf8')
const searchTermHighlight = readFileSync(new URL('../../../lib/searchTermHighlight.js', import.meta.url), 'utf8')
const apiClient = readFileSync(new URL('../../../api/client.js', import.meta.url), 'utf8')
const navigationSource = readFileSync(new URL('../../../hooks/useNavigation.js', import.meta.url), 'utf8')

function ruleBody(selector, source = shellCss) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  return source.match(new RegExp(`${escaped}\\s*\\{([\\s\\S]*?)\\}`))?.[1] || ''
}

test('chat display readiness admits only coordinate-complete cached transcripts', () => {
  assert.match(
    detailCache,
    /function chatCacheEntryState\([\s\S]*cached\?\.restorationWindowComplete !== true[\s\S]*messageKey\(message, baseOffset \+ index\)[\s\S]*if \(savedAnchorHasNestedPart\) return 'validating'[\s\S]*cached\.running[\s\S]*'stream-catchup' : 'paintable'/,
    'only canonical caches containing the durable row may paint or validate',
  )
  assert.match(chatView,
    /: savedReadingAnchorHasNestedPart\(chatId\)\s*const initialSavedAnchorKey = handoffMode \? handoffAnchorKey : savedReadingAnchorKey\(chatId\)[\s\S]*const initialCacheEntryState = chatCacheEntryState\([\s\S]*savedCoordinateHasNestedPart[\s\S]*initialCacheEntryState === 'missing'[\s\S]*'cache-validating'/,
    'mount paints a safe cache or mounts an exact-part cache behind validation')
  assert.match(chatView,
    /const activationCacheEntryState = chatCacheEntryState\([\s\S]*const activationShownCacheState = keepsOfflineFrame\s*\? activationLatestCacheState\s*: activationCacheEntryState[\s\S]*setLoading\(activationShownCacheState === 'missing'\)[\s\S]*const activationEntryPhase = cacheEntryPhase\(activationCacheEntryState\)/,
    'a retained chat revalidates cache coverage on every visible activation')
  assert.match(scrollMode,
    /const phaseShows = phase => phase === 'cached' \|\| phase === 'stream-catchup' \|\| phase === 'ready'\n[\s\S]*const shown = revealed && phaseShows\(initialEntryPhase\)[\s\S]*if \(!phaseShows\(initialEntryPhaseRef\.current\)\) return\s*if \(forceRevealRef\.current\)/,
    'the reveal deadline admits only caller-validated or authoritative transcript frames')
  assert.match(
    chatView,
    /shown: transcriptPaintable,[\s\S]*const \{ showEmpty, showLoadError, displayReady \} = chatEntryFrame\(\{[\s\S]*activationPhase,\s*activationSettled,\s*transcriptPaintable,[\s\S]*cachedFrame: \(initialEntryPhase === 'cached' \|\| initialEntryPhase === 'stream-catchup'\)\s*&& revealed,/,
    'a coordinate-validated cache, idle or mid-reply, presents before runtime confirmation (chatEntryFrame); an unvalidated frame waits, and Send stays blocked either way',
  )
  assert.match(
    chatView,
    /const \[activationState, setActivationState\] = useState\(\(\) => \(\{[\s\S]*phase: provisionalNewChat \? 'ready' : 'pending',[\s\S]*const activationPhase = activationState.chatId === activationIdentity[\s\S]*const activationSettled = provisionalNewChat \|\| activationPhase === 'ready'/,
    'runtime settlement must be bound to the exact retained ChatView identity',
  )
  assert.match(
    chatView,
    /setChatInfo\(detailCache\.chatInfo\)[\s\S]*if \(activationCacheEntryState === 'missing' && !activationAnchorKey\)[\s\S]*setActivationPhase\('cold'\)/,
    'early composer reveal waits for authoritative detail and requires no saved/search coordinate',
  )
  assert.match(
    chatView,
    /const doSend = useCallback[\s\S]*if \(!activationSettledRef\.current\) return false[\s\S]*submissionBlocked=\{[\s\S]*!activationSettled/,
    'every visible and programmatic send remains blocked until this chat activation settles',
  )
  assert.match(
    chatView,
    /chatReady=\{activationSettled && !provisionalNewChat\}/,
    'row-backed composer controls stay unavailable until this exact activation settles',
  )
  assert.match(
    chatView,
    /const activationCache = queryClient\.getQueryData\(queryKey\)[\s\S]*setChatInfo\(activationCache\?\.chatInfo \?\? null\)/,
    'a retained view must drop the previous chat policy before any cold error can paint',
  )
  assert.match(chatView, /useLayoutEffect\(\(\) => \{[\s\S]*onDisplayReady\?\.\(chatId\)/,
    'ChatView must report layout readiness before its transcript can be promoted')
  assert.match(
    paneChatView,
    /scheduleAfterBrowserPaint\(\s*\(\) => onDisplayReady\(paneId, readyChatId, focusedPresentation\),\s*\)/,
    'the pane boundary must prepare one real destination paint before promotion',
  )
  assert.match(
    paneChatView,
    /displayReadyCancelRef\.current\(\)[\s\S]*useEffect\(\(\) => \(\) => displayReadyCancelRef\.current\(\), \[\]\)/,
    'a superseded or unmounted staging chat must cancel its pending paint handoff',
  )
  assert.match(chatView,
    /if \(displayReady\) onDisplayReady\?\.\(chatId\)[\s\S]*\}, \[chatId, displayReady, onDisplayReady\]\)/,
    'an already-ready chat must re-announce when a cross-pane move changes its handoff owner')
  assert.doesNotMatch(chatView, /onDisplayReadyRef/,
    'the callback dependency is the owner-change signal; a parallel mutable ref would obscure it')
  assert.doesNotMatch(
    chatView,
    /scrollEl\.addEventListener\(['"](?:load|error)['"], requestRevealOnQuiet/,
    'reserved image frames must not extend chat entry while their bytes resolve',
  )
  assert.doesNotMatch(
    chatView,
    /new MutationObserver\(requestRevealOnQuiet\)/,
    'DOM churn without a geometry change must not extend the reveal quiet window',
  )
})

test('activation presents a confirmed running transcript while stream catch-up reconciles', () => {
  const initialLoad = chatView.match(
    /const loadActivation = async \(\) => \{[\s\S]*?\n    loadActivation\(\)/,
  )?.[0] || ''
  assert.match(
    initialLoad,
    /activationCacheReusable && typeof activationCache\?\.updated_at[\s\S]*\/runtime`[\s\S]*const latestCache = queryClient\.getQueryData\(queryKey\)[\s\S]*chatSnapshotMatchesRuntime\(latestCache, runtime\)[\s\S]*detailCache = latestCache[\s\S]*reused = true/,
    'an unchanged row version reuses the newest complete cache, never its captured predecessor',
  )
  assert.match(
    initialLoad,
    /if \(!reused\) \{[\s\S]*\$\{chatPath\(chatId\)\}\?limit=20&compact=1/,
    'missing or changed versions must fail closed to the full detail route',
  )
  assert.match(
    initialLoad,
    /if \(reused\) \{[\s\S]*updateChatRuntimeCache[\s\S]*applyMessagesToView\(msgs, detailCache\.offset\)[\s\S]*settleRuntime\(runtime, msgs, msgs\)[\s\S]*return/,
    'the fast path must reconcile a retained hidden owner before revealing it',
  )
  assert.match(
    chatView,
    /const settleRuntime = \(runtime, visibleMessages, authoritativeMessages\) => \{[\s\S]*adoptWaits\(runtime\)/,
    'every activation must hydrate the composer wait card from current runtime truth',
  )
  assert.match(
    chatView,
    /const settleRuntime = \(runtime, visibleMessages, authoritativeMessages\) => \{[\s\S]*retireUnownedRuntimeStream\(\{[\s\S]*running,[\s\S]*pendingQuestionId: runtime\.pending_question_id/,
    'opening a completed hidden chat must retire any stale failed stream from its previous run',
  )
  assert.match(
    initialLoad,
    /if \(reused\) \{[\s\S]*updateChatRuntimeCache[\s\S]*waits: runtime\.waits \|\| \[\],\s*turn_results: runtime\.turn_results \|\| null/,
    'the retained-cache fast path must persist current waits instead of reviving an empty cache',
  )
  assert.match(chatView,
    /activationAnchorKey = searchAnchorKey \|\| savedAnchorKey/,
    'search navigation takes precedence over the saved reading row for one activation')
  assert.match(chatView,
    /reconcileChatSearchActivation\([\s\S]*const searchRevealConsumed[\s\S]*if \(!searchReveal \|\| searchRevealConsumed \|\| !displayReady\) return[\s\S]*consumeChatSearchActivation\([\s\S]*clearChatSearchReveal/,
    'consumption stays latched to the searched activation instead of reloading its saved anchor')
  assert.match(chatView,
    /highlightSearchTerms\(row, searchReveal\.terms\)[\s\S]*row\.focus\(\{ preventScroll: true \}\)[\s\S]*revealAnchor\(canonicalKey, 96, highlight\.firstRange\)/,
    'a validated visible destination focuses and positions the exact marked word')
  assert.doesNotMatch(searchTermHighlight, /replaceWith\(|createElement\(['"]mark['"]\)/,
    'search emphasis must never rewrite React-owned transcript text')
  assert.match(initialLoad,
    /anchorParam = activationAnchorKey[\s\S]*&anchor=\$\{encodeURIComponent\(activationAnchorKey\)\}/,
    'every authoritative return read must contain the exact saved or searched row')
  assert.match(chatView,
    /messageMatchesKey\(message, baseOffset \+ index, activationAnchorKey\)[\s\S]*!searchActivation[\s\S]*remapSavedReadingAnchor/,
    'cache and server rows must resolve every durable alias before canonicalizing it')
  assert.match(initialLoad,
    /runtime\.requested_anchor_found === false[\s\S]*if \(runtimeAnchorMatch\)[\s\S]*CHAT_READING_ANCHOR_NOT_FOUND[\s\S]*retireSavedReadingPosition\(chatId\)[\s\S]*anchorRetired = true/,
    'only an authoritative absent row retires the saved coordinate')
  assert.match(initialLoad,
    /if \(activationShownCacheState !== 'missing' && !anchorRetired\) \{[\s\S]*applyMessagesToView\(refreshed\.messages, refreshed\.offset\)[\s\S]*settleRuntime\(runtime, refreshed\.messages, msgs\)[\s\S]*return[\s\S]*const renderFrames = coldTranscriptRenderFrames/,
    'a complete warm window, including nested-coordinate validation, must settle atomically before the cold prefix scheduler')
  assert.match(chatView,
    /cacheIsSafeFallback[\s\S]*CHAT_READING_ANCHOR_NOT_FOUND[\s\S]*applyMessagesToView\(\[\], 0\)[\s\S]*setLoadError\(!cacheIsSafeFallback && retry == null\)/,
    'an incomplete or contradictory cache must be cleared before the error surface paints')
  assert.match(`${scrollRestore}\n${scrollMode}`,
    /mode\?\.kind !== 'INITIAL'[\s\S]*phase === 'cache-validating' && !resolved[\s\S]*action: 'wait'[\s\S]*initialEntryPhaseRef\.current === 'cache-validating'[\s\S]*onCachedCoordinateReady\?\.\(\)/,
    'the scroll controller admits a nested cache only after the exact DOM part resolves')
  assert.match(scrollMode,
    /savedLocationUnresolvedRef\.current[\s\S]*hasReadingPosition\(chatId\)/,
    'an activation error before ready must not erase the unconsumed saved coordinate')
  assert.match(
    chatView,
    /setInitialEntryPhase\(settledEntryPhase\(\{\s*attachesToStream,\s*detached: hasUnloadedNewerRef\.current,\s*\}\)\)[\s\S]*if \(running\) \{[\s\S]*if \(attachesToStream\) \{\s*connectToStream\(false\)/,
    'a running persisted frame keeps an explicit reconciliation phase while its stream attaches',
  )
  assert.match(
    chatView,
    /const \[activationState, setActivationState\][\s\S]*if \(hidden \|\| provisionalNewChat\) return[\s\S]*setActivationPhase\('pending'\)[\s\S]*const settleRuntime[\s\S]*setActivationPhase\('ready'\)[\s\S]*chatEntryFrame\(\{[\s\S]*activationSettled,/,
    'a provisional empty chat is ready immediately while persisted chats still wait for runtime truth',
  )
  assert.match(
    initialLoad,
    /serverSnapshotBehindLocal\(msgs, messagesRef\.current\)[\s\S]*optimisticHandoffWindow\([\s\S]*messagesRef\.current,[\s\S]*offsetRef\.current/,
    'an optimistic handoff must select between the concurrent cache and mounted transcript',
  )
  assert.doesNotMatch(initialLoad, /existing\?\.messages \|\| messagesRef\.current/,
    'a truthy empty cache must not erase the selected transcript during a cross-owner handoff')
})

test('a staging chat cannot leave the outgoing transcript held on a wedged request', () => {
  assert.match(chatView, /const CHAT_FETCH_TIMEOUT_MS = 15000/)
  assert.match(
    chatView,
    /const requestJson = async \(path, label\) => \{[\s\S]*apiFetch\(path, \{\s*timeoutMs: CHAT_FETCH_TIMEOUT_MS,\s*signal: initialLoadController\.signal,\s*\}\)/,
    'both version and detail reads must share the bounded activation deadline',
  )
  assert.match(chatView, /initialLoadController\.abort\(\)/,
    'hiding or unmounting a staging chat must release its request immediately')
  assert.match(
    apiClient,
    /relayCallerAbort = \(\) => ctrl\.abort\(callerSignal\.reason\)[\s\S]*signal = ctrl\.signal/,
    'apiFetch must compose lifecycle cancellation with its deadline',
  )
  assert.doesNotMatch(apiClient, /AbortSignal\.any/,
    'the bounded lifecycle path must work on the original iOS 17.2 handoff floor')
  assert.match(apiClient, /error\.name = 'TimeoutError'\s*ctrl\.abort\(error\)/,
    'a deadline remains distinguishable from routine lifecycle cancellation')
  assert.match(apiClient, /if \(error\?\.name !== 'AbortError'\) void verifyConnectivity\(\)/,
    'switching panes must not trigger a redundant connectivity probe')
})

test('a fresh empty chat settles before interruptible transcript work', () => {
  const emptySettlement = chatView.indexOf('if (refreshed.messages.length === 0)')
  const warmTransition = chatView.indexOf(
    "if (activationShownCacheState !== 'missing' && !anchorRetired)",
    emptySettlement,
  )

  assert.ok(emptySettlement >= 0,
    'fresh empty chats need an explicit synchronous readiness path')
  assert.ok(warmTransition > emptySettlement,
    'empty readiness must settle before any transition that outgoing activity can starve')
  const branch = chatView.slice(emptySettlement, warmTransition)
  const emptyBody = branch.match(
    /if \(refreshed\.messages\.length === 0\) \{([\s\S]*?)\n      \}/,
  )?.[1] || ''
  assert.match(
    emptyBody,
    /applyMessagesToView\(\[\], refreshed\.offset\)[\s\S]*settleRuntime\(runtime, \[\], msgs\)[\s\S]*return/,
    'the full empty ChatView must become ready without waiting for transcript scheduling',
  )
  assert.doesNotMatch(emptyBody, /startTransition/,
    'an empty chat has no reflow worth deprioritizing')
})

test('each pane holds one outgoing chat over one staging chat', () => {
  assert.match(chatSurfaceModel, /chatId: previousId,[\s\S]*role: 'held'/,
    'the transition keeps only the last painted chat in its pane')
  assert.match(chatSurfaceModel, /role: transitioning \? 'staging' : 'active'/,
    'the destination stages only while a different painted chat exists')
  assert.match(
    shell,
    /paneModel\.activeKeyForOwner\(workspaceStateRef\.current\.ws, paneKey\) !== `chat:\$\{id\}`/,
    'late readiness must be validated against either a real pane or the synthetic single owner',
  )
  assert.match(
    shell,
    /runtimeActive=\{surfaceVisible && chatPanesVisible && role !== 'held'\}[\s\S]*keepTranscriptPainted=\{surfaceVisible && role === 'held'\}/,
    'Shell must explicitly distinguish the inactive held runtime from its painted cover',
  )
  assert.match(
    paneChatView,
    /hidden=\{!runtimeActive\}[\s\S]*keepTranscriptPainted=\{keepTranscriptPainted\}/,
    'the pane boundary must pass both independent responsibilities to ChatView',
  )
  assert.match(
    chatView,
    /if \(!hidden\) return[\s\S]*if \(provisionalNewChat\) return[\s\S]*if \(keepTranscriptPainted\) return[\s\S]*setInitialEntryPhase\('history'\)[\s\S]*setLoading\(true\)/,
    'a held cover must relinquish runtime ownership without arming the transcript blanking gate',
  )
})

test('only the painted workspace world can expose its handoff layers', () => {
  assert.match(
    shell,
    /const layoutPaneId = presentationPaneId \?\? paneId[\s\S]*const paneActiveKey = paneModel\.activeKeyForOwner\(workspace, layoutPaneId\) \|\| tabKey/,
    'handoff visibility must follow the owner current content, including the synthetic single-screen owner',
  )
  assert.match(
    shell,
    /const surfaceVisible = !!\(paned \|\| fullBleed\)/,
    'a retained owner in the hidden world must remain mounted without becoming visible',
  )
  assert.match(
    shell,
    /const handoffClass = !settingsOverlay && surfaceVisible && role !== 'active'/,
    'held and staging visibility classes belong only to the world that is actually painting',
  )
  assert.match(
    shell,
    /data-chat-surface=\{surfaceVisible && role === 'active' \? 'painted' : undefined\}/,
    'browser contracts need one explicit selector for the settled interactive chat surface',
  )
  assert.match(
    shell,
    /inert=\{\(surfaceVisible && \(!!settingsOverlay \|\| role !== 'active'\)\) \|\| undefined\}/,
    'a chat under Settings, or one being handed over, stays out of reach',
  )
  assert.match(
    shell,
    /aria-hidden=\{!surfaceVisible \|\| settingsOverlay \|\| role !== 'active'\s*\? 'true' : undefined\}/,
    'a retained chat in the parked workspace world must leave the accessibility tree',
  )
  assert.match(
    shell,
    /const appRuntimeVisible = visibleAppIds\.has\(String\(id\)\) && !heldForChat[\s\S]*?const appFrameVisible = appRuntimeVisible \|\| heldForChat/,
    'the visual cover must not turn the outgoing app back into the active runtime',
  )
  assert.match(
    shell,
    /visible=\{appRuntimeVisible\}[\s\S]*?frameVisible=\{appFrameVisible\}[\s\S]*?interactive=\{appRuntimeVisible/,
    'the visually retained app keeps its frame foreground while navigation and interaction stay inactive',
  )
  // Its contents are skipped whole, so nothing in it can be tapped or focused,
  // through properties its elements do not inherit: showing it again must not
  // restyle its transcript.
  const parked = shellCss.match(/\.shell__chat-view:not\(\.shell__view--active, \.shell__view--paned\) \{([^}]*)\}/)?.[1] || ''
  assert.match(parked, /content-visibility: hidden;/)
  assert.match(parked, /clip-path: inset\(100%\);/)
})

test('app-supplied drafts update retained composers as well as remounted chats', () => {
  assert.match(shell,
    /navToRef\.current\('chat', \{ chatId: request\.chatId \}\)[\s\S]*if \(draft !== undefined\) requestComposer\(request\.chatId, \{ draft \}\)/,
    'the open-chat handoff must target the live composer after navigation')
  assert.match(chatView,
    /typeof composerRequest\.draft === 'string'[\s\S]*handleComposerInputChange\(composerRequest\.draft\)/,
    'a retained ChatView must apply the requested draft to controlled state')
  assert.match(chatView, /if \(!shouldApplyComposerFocusRequest\(\{[\s\S]*onComposerRequestHandled\?\.\(token\)/,
    'a draft-only handoff must settle without stealing focus')
})

test('a draft saved outside the composer is adopted whole by a retained composer, never typed over it', () => {
  // The answer sheet over an app saves a rescued reply and its files as the
  // chat's draft; the open composer re-reads that saved draft (files and a
  // draft set aside for history included) instead of taking text as input.
  assert.match(shell,
    /adoptSavedChatDraft = useCallback\(chatId => requestComposer\(chatId, \{ adoptSavedDraft: true \}\)/)
  assert.match(shell, /onChatDraftSaved=\{adoptSavedChatDraft\}/)
  assert.match(chatView,
    /if \(composerRequest\.adoptSavedDraft\) \{\s*restoreDurableDraft\(\)\s*onComposerRequestHandled\?\.\(token\)\s*return\s*\}/)
})

test('direct chat actions hand focus to the destination composer', () => {
  assert.match(shell,
    /startupChatComposerFocusPendingRef = useRef\([\s\S]*activeView === 'chat' && effectiveViewMode === 'single'[\s\S]*\)/,
    'only a restored single-screen chat may retain the startup focus intent')
  assert.match(shell,
    /if \(!startupChatComposerFocusPendingRef\.current\) return[\s\S]*activeView !== 'chat' \|\| activeChatId == null[\s\S]*startupChatComposerFocusPendingRef\.current = false[\s\S]*focusDesktopChatPaneComposer\(activeChatId\)/,
    'restored chat focus must be one-shot rather than following later mode changes')
  const startUserChat = shell.match(
    /function startUserChat\(\) \{([\s\S]*?)\n  \}/,
  )?.[1] || ''
  assert.match(startUserChat,
    /const forceNew = workspaceStateRef\.current\.ws\.viewMode === 'panes'/,
    'only Builder makes the owner-facing New chat action additive')
  assert.match(startUserChat,
    /return startUserNewChatPresentation\(\{ forceNew \}\)/,
    'both modes must enter the same immediate draft-owned composer')
  const programmaticNewChat = shell.match(
    /async function newChat\([\s\S]*?\n  \}/,
  )?.[0] || ''
  assert.match(programmaticNewChat, /resolution = await resolveNewChatId\(\)/)
  assert.doesNotMatch(programmaticNewChat,
    /focusComposer|beginTouchComposerFocusLease|newChatPresentationRef|requestComposer/,
    'programmatic creation cannot revive the former ID-less composer path')
  const startUserNewChatPresentation = shell.match(
    /function startUserNewChatPresentation\(\{ forceNew = false, fromHistory = false \} = \{\}\) \{([\s\S]*?)\n  \}\n\n  \/\/ Materialize/,
  )?.[1] || ''
  assert.match(startUserNewChatPresentation,
    /if \(pendingNewChatRef\.current\) \{[\s\S]*newChatRequestSeqRef\.current \+= 1[\s\S]*pendingNewChatRef\.current = null[\s\S]*setPendingNewChatToken\(0\)/,
    'an explicit New Chat must invalidate an older deferred null-slot result')
  const emptySlotRepair = shell.match(
    /const requestEmptySingleNewChat = useCallback\(\(\) => \{([\s\S]*?)\n  \},/,
  )?.[1] || ''
  assert.match(emptySlotRepair, /if \(!single \|\| ws\.singleScreen != null\) return/,
    'a concrete destination, including a provisional chat, prevents automatic allocation')
  assert.doesNotMatch(emptySlotRepair, /newChatPresentationRef/,
    'an off-screen pending creation cannot strand an unrelated empty Standard slot')
  assert.match(startUserNewChatPresentation,
    /const openIntent = resumableNewChatIntent\(newChatIntentRef\.current[\s\S]*const openIntentDraft = openIntent \? readComposerDraft\(openIntent\.chatId\) : null[\s\S]*const visibleSingleChatId = ws\.viewMode === 'single'[\s\S]*const savedIntentIsElsewhere = openIntent != null[\s\S]*visibleSingleChatId !== String\(openIntent\.chatId\)[\s\S]*!savedIntentIsElsewhere[\s\S]*visibleSingleChatId === String\(activeChatIdRef\.current\)/,
    'only the chat in the actual Standard slot can be reused, and never over a durable New Chat intent')
  assert.match(startUserNewChatPresentation,
    /const visibleBlank = !forceNew[\s\S]*resolveNewChatIntentId\([\s\S]*paneId: forceNew \? ws\.focusedPaneId : null[\s\S]*flushSync\([\s\S]*settleDraftFirstNewChat\(presentation\)/,
    'Builder stays additive while mounting the UUID-backed presentation synchronously')
  assert.match(startUserNewChatPresentation,
    /flushSync\(\(\) => \{[\s\S]*setNewChatPresentation\(presentation\)[\s\S]*applyModeDestination\(\{[\s\S]*chatId,[\s\S]*paneId: ws\.focusedPaneId[\s\S]*closeDrawer\(modalDrawerOpen \? \{ preserveModalUntilTraversal: true \} : undefined\)/,
    'the client id must enter the workspace before the tap dismisses navigation, independent of allocation')
  assert.match(shell,
    /const newChatSession = String\(newChatPresentation\?\.chatId[\s\S]*<PaneChatView[\s\S]*newChatSession=\{newChatSession\}[\s\S]*onNewChatSubmit=\{queueDraftFirstNewChat\}/,
    'the active pane passes allocation state into its canonical ChatView instead of covering it')
  assert.doesNotMatch(shell, /shell__new-chat-presentation|handleNewChatLandingComposerReady/,
    'the interactive New Chat path must not retain a second visual/composer owner')
  assert.match(shell,
    /className="shell__composer-focus-lease"[\s\S]*onInput=\{\(event\) => \{[\s\S]*composerFocusLeaseDirtyRef\.current = true[\s\S]*persistComposerDraft\([\s\S]*onBlur=\{\(event\) => \{[\s\S]*draftId != null && composerFocusLeaseDirtyRef\.current[\s\S]*persistComposerDraft\(/,
    'the temporary touch lease persists real edits without erasing an untouched durable fallback')
  assert.match(shell, /onClick=\{startUserChat\}/,
    'the desktop rail must use the shared mode-scoped action')
  assert.match(shell, /onNewChat=\{startUserChat\}/,
    'the mobile drawer must use the shared mode-scoped action')
  const selectChat = shell.match(
    /function selectChat\(id, \{ focusComposer = true \} = \{\}\) \{([\s\S]*?)\n  \}/,
  )?.[1] || ''
  assert.match(selectChat,
    /navTo\('chat', \{ chatId: id \}\)[\s\S]*if \(focusComposer\) focusSelectedChatComposer\(id\)/,
    'drawer and settings chat selection must focus after requesting navigation')
  assert.match(intentNavigation,
    /target\.focusComposer === true[\s\S]*requestComposer\(target\.chatId, \{ focus: true \}\)/,
    'the shared header navigation boundary preserves title-only search focus')
  assert.match(chatView,
    /className=\{`chat__msg[\s\S]*tabIndex=\{-1\}/,
    'message rows must accept the programmatic search focus without joining tab order')
  assert.match(chatView,
    /flushSync\(\(\) => restoreDurableDraft\(\)\)[\s\S]*placeCaretAtTextEnd\(inputRef\.current\)/,
    'the destination composer must place the caret after its final draft re-read')
  assert.match(shell,
    /onActivate=\{\(\) => \{[\s\S]*tabModel\.tabNavTarget\(tab\)[\s\S]*navTo\(view, opts\)[\s\S]*tab\.kind === 'chat'[\s\S]*focusSelectedChatComposer\(tab\.id\)/,
    'the single-pane tab strip must focus a selected chat composer')
  const selectedChatHandoffs = workspaceChrome.match(
    /if \(tab\.kind === 'chat'\) onChatPaneSelected\?\.\(tab\.id\)/g,
  ) || []
  assert.equal(selectedChatHandoffs.length, 2,
    'both active-tab and tab-switch paths in a tiled pane must focus chat composers')
  assert.match(shell,
    /const reserveTouchComposer = useCallback[\s\S]*beginTouchComposerFocusLease\([\s\S]*initialValue: saved\?\.input[\s\S]*requestComposer\(chatId, \{ focus: true, restoreExistingDraft: true \}\)[\s\S]*composerDraftWantsKeyboard\(saved\) && reserveTouchComposer\(chatId, saved\)/,
    'a selected touch chat with an unsent draft must reserve the keyboard until its real composer takes focus')
  assert.match(shell,
    /beforeRestoreRouteRef\.current = \(route\) => \{[\s\S]*route\?\.view !== 'chat'[\s\S]*focusSelectedChatComposer\(route\.chatId\)/,
    'Back and Forward must use the same destination-composer focus handoff')
  assert.match(shell, /const beforeRestoreRouteRef = useRef\(null\)/)
  assert.match(shell, /beforeRestoreRouteRef,\s*beforeDrawerOpenRef,\s*navigationStorage:[\s\S]*?routePath:[\s\S]*?\}\)/)
  assert.match(
    navigationSource,
    /\{\s*beforeRestoreRouteRef\?\.current\?\.\(itemRoute\)\s*applyModeDestination\(itemRoute\)/,
    'Back and Forward must reserve the draft keyboard before restoring the destination',
  )
  assert.match(
    navigationSource,
    /function closeDrawer[\s\S]*beforeRestoreRouteRef\?\.current\?\.\(snapshotRoute\(\)\)[\s\S]*const userBackTraversal = !drawerClosePendingRef\.current[\s\S]*if \(drawerOpenRef\.current && drawerPushedRef\.current\)[\s\S]*beforeRestoreRouteRef\?\.current\?\.\(returnRoute\)/,
    'both explicit and Back-driven drawer closes must consult the prior keyboard state',
  )
})

test('Back to an empty Builder home shows its new chat before allocation settles', () => {
  // useNavigation's Back calls this opener and expects the home in the same
  // task; an awaited create left a cold-opened file on screen when it failed,
  // was offline, or lost to a quick Forward/Back.
  const opener = shell.match(
    /openEmptyChatHomeRef\.current = \(\) => \{([\s\S]*?)\n  \}/,
  )?.[1] || ''
  assert.match(opener,
    /^\s*startUserNewChatPresentation\(\{ forceNew: true, fromHistory: true \}\)\s*$/,
    'Back opens the same synchronous draft-first chat as Builder New chat')
  assert.doesNotMatch(opener, /await|newChat\(|resolveNewChatId/,
    'Back never waits on chat creation to choose what is shown')
  const presentation = shell.match(
    /function startUserNewChatPresentation\(\{ forceNew = false, fromHistory = false \} = \{\}\) \{([\s\S]*?)\n  \}\n\n  \/\/ Materialize/,
  )?.[1] || ''
  const beforeMount = presentation.split('flushSync(')[0]
  assert.doesNotMatch(beforeMount, /\bawait\b/,
    'nothing is awaited before the client-minted chat enters the workspace')
  assert.match(presentation,
    /if \(!fromHistory\) recordChatNavigation\(chatId/,
    'Back already owns its history entry, so it records none')
  assert.match(presentation,
    /const touchFocusLeased = !fromHistory && beginTouchComposerFocusLease\(/,
    'a Back press does not summon the touch keyboard')
  assert.match(presentation,
    /if \(!fromHistory\) \{\s*closeDrawer\([^\n]*\n\s*requestComposer\(chatId, \{ focus: true, restoreExistingDraft: true \}\)\s*\}\s*void settleDraftFirstNewChat\(presentation\)/,
    'allocation still starts after a Back, without focusing the composer')
})

test('every outgoing chat-entry surface becomes neutral until the atomic swap', () => {
  assert.match(ruleBody('.shell__chat-view'), /background:\s*var\(--bg\)/,
    'the cover must be opaque so hidden incoming content cannot leak through')
  assert.match(ruleBody('.shell__chat-view'), /isolation:\s*isolate/,
    'chat-owned z-index layers must not escape above shell-owned presentations')
  assert.match(ruleBody('.shell__chat-view--staging'), /visibility:\s*visible/)
  assert.match(ruleBody('.shell__chat-view--staging'), /z-index:\s*1/)
  assert.match(ruleBody('.shell__chat-view--held'), /visibility:\s*visible/)
  assert.match(ruleBody('.shell__chat-view--held'), /z-index:\s*2/,
    'the neutral cover must stay above the staging mount')
  assert.match(ruleBody('.shell__chat-view--held > .chat'), /visibility:\s*hidden/,
    'the outgoing transcript must disappear as soon as selection begins')
  assert.match(
    shellCss,
    /\.shell__app-view--held > \*,\s*\.shell__chat-view--held > \.chat\s*\{[\s\S]*?visibility:\s*hidden/,
    'an outgoing app must follow the same immediate hidden-pixels policy',
  )
  const openingCover = ruleBody('.shell__chat-view--held::after')
  assert.match(openingCover, /content:\s*"Opening chat\\2026"/)
  assert.match(openingCover, /color:\s*transparent;[\s\S]*animation:\s*shell-opening-label 0s linear 400ms forwards/,
    'a quick swap stays a quiet neutral surface; the label appears only when opening is slow')
  assert.match(openingCover, /background:\s*var\(--bg\)/,
    'the selected chat waits behind one opaque neutral surface')
  assert.match(
    shellCss,
    /\.shell__app-view--held::after,\s*\.shell__chat-view--held::after\s*\{/,
    'chat and app handoffs must render the same neutral cover',
  )
})

test('chat selection swaps atomically without flashing or animating text layers', () => {
  const drawerItem = ruleBody('.drawer__item', drawerCss)
  const drawerPress = ruleBody('.drawer__item:not(.drawer__item--active, [data-menu-open]):active', drawerCss)
  assert.equal(
    drawerItem.match(/transition:\s*([^;]+);/)?.[1],
    'background-color 0.12s',
    'the selected title color must snap instead of tweening its glyphs')
  assert.doesNotMatch(indexCss, /\.drawer__item:active\b/,
    'drawer press feedback must stay out of the global scale contract')
  assert.match(drawerPress, /background-color:\s*var\(--surface\)/,
    'an unselected row should retain quiet press feedback')
  assert.doesNotMatch(drawerPress, /transform:/,
    'drawer press feedback must keep the row geometry fixed')

  assert.doesNotMatch(shellCss, /\.shell__chat-view--staging > \.chat/,
    'the incoming transcript must remain free to prepare beneath the cover')
  assert.match(ruleBody('.shell__chat-view--held > .chat'), /visibility:\s*hidden/,
    'the old transcript must not remain visible while the selected chat prepares')
  assert.doesNotMatch(ruleBody('.shell__chat-view--held'), /opacity:/,
    'the outgoing transcript must remain opaque until the atomic swap')
  assert.match(drawerCss,
    /@media \(prefers-reduced-motion: reduce\)[\s\S]*?\.drawer__item \{\s*transition:\s*none;/,
    'the drawer background wash should disappear under reduced motion')
})

test('cold activation keeps one composer visible but refuses sends until runtime truth', () => {
  assert.doesNotMatch(chatView, /earlyReveal(?:Ready|ChatId)/,
    'the composer must not have a second early-reveal readiness owner')
  assert.match(chatView,
    /const activationPhase = activationState\.chatId === activationIdentity[\s\S]*: 'pending'[\s\S]*const activationFailed = activationPhase === 'error'/,
    'a retained destination remains pending until its own detail read, then has an explicit cold phase')
  assert.match(chatView,
    /setActivationPhase\('cold'\)/,
    'authoritative detail may expose the single composer early')
  assert.match(chatView, /setActivationPhase\('ready'\)/,
    'only runtime settlement enables the composer')
  assert.match(chatView,
    /setActivationPhase\('error'\)/,
    'a failed activation stays non-sendable instead of treating cached history as runtime proof')
  assert.doesNotMatch(chatView, /Preparing this chat…/,
    'a cold activation stays quiet: the composer shows no loading note')
  assert.match(chatView,
    /const retryActivation = useCallback\(\(\) => \{[\s\S]{0,500}clearTimeout\(activationRecoveryRef\.current\.timer\)[\s\S]{0,200}setLoadNonce\(nonce => nonce \+ 1\)[\s\S]*activationRetryDelay\(\s*err,[\s\S]*setActivationRetrying\(!cacheIsSafeFallback && retry != null\)[\s\S]*activationRecoveryRef\.current\.timer = setTimeout\(retryActivation, retry\)/,
    'transient activation failures get bounded quiet retries at the activation owner, and retrying now replaces a scheduled retry')
  assert.equal(
    (chatView.match(/onClick=\{retryActivation\}/g) || []).length,
    1,
    'only the uncached load-error frame keeps a Retry button',
  )
  assert.doesNotMatch(chatView, /chat__activation-retry|Chat activation (?:still )?needs a retry/,
    'a failed activation never adds a warning above the composer')
  assert.match(chatView,
    /function handleSubmit\(e[^)]*\) \{[\s\S]{0,900}if \(!activationSettled\) \{\s*if \(activationFailed\) retryActivation\(\)\s*return\s*\}/,
    'after a failed activation, Send retries it now and never sends before runtime truth')
  assert.match(chatView,
    /submissionBlocked=\{\s*\(!activationSettled && !activationFailed\)/,
    'Send stays usable after a failed activation so the owner always has a way to recover')
  assert.match(chatView,
    /const activationCacheReusable = \(\s*activationCacheEntryState === 'paintable'[\s\S]*activationCacheEntryState === 'stream-catchup'/,
    'only a classifier-approved complete cache may enter runtime reuse or fallback')
  assert.match(chatView,
    /cacheIsSafeFallback = \(\s*\(activationCacheReusable && cacheCoversSavedAnchor\) \|\| latestCacheReadableOffline\s*\)[\s\S]{0,200}err\?\.message !== 'CHAT_NOT_FOUND'/,
    'an explicit missing resource dominates stale cache history and remains non-sendable')
  assert.match(chatView,
    /const latestCacheReadableOffline = opensOfflineLatestFrame\(\{\s*error: err, searchActivation, latestCacheState: activationLatestCacheState,\s*\}\)/,
    'only an unreachable server lets the cached latest window open in place of an unresolved saved address')
  assert.match(chatView,
    /chatId: String\(activationIdentity\), attempts: 0, timer: null,\s*\}\s*offlineLatestFallbackRef\.current = null/,
    'another chat never inherits an offline frame')
  assert.match(chatView,
    /const keepsOfflineFrame = activationKeepsOfflineFrame\(\{\s*offlineFrameShown: returnedFrameShown\s*\|\| offlineLatestFallbackRef\.current === String\(activationIdentity\),\s*searchActivation,\s*cacheState: activationCacheEntryState,\s*latestCacheState: activationLatestCacheState,\s*\}\)/,
    'a retry recognises the offline frame its failed activation opened, but a reveal never inherits it')
  assert.match(chatView,
    /setLoading\(activationShownCacheState === 'missing'\)[\s\S]{0,600}keepsOfflineFrame \|\| \(activationEntryPhase === 'cache-validating' && current === 'cached'\)\s*\? current/,
    'a retry keeps that frame visible instead of reclosing its entry gate')
  assert.match(chatView,
    /if \(activationShownCacheState !== 'missing' && !anchorRetired\) \{\s*startTransition/,
    'the server answer replaces a kept frame in one commit, not cold slices')
  assert.match(chatView,
    /if \(activationCacheReusable && typeof activationCache\?\.updated_at === 'string'\)/,
    'a kept frame never satisfies runtime-only reuse: the retry still reads the saved position')
  assert.match(chatView,
    /if \(offlineLatestFallbackRef\.current === String\(activationIdentity\)\) \{[\s\S]{0,400}offlineLatestFallbackRef\.current = null\s*if \(!searchActivation\) reenterSavedLocation\(\)/,
    'a matching reading entry restores the saved position the offline frame could not show; a reveal does not')
})

test('only a loaded transcript lets runtime evidence attach a stream or reread history', () => {
  // After a restart the light runtime read can succeed while the history read
  // times out; attaching from runtime alone showed the resumed reply as the
  // whole chat.
  assert.match(chatView,
    /if \(turnPhaseRef\.current !== 'idle' && !force\) return[\s\S]{0,300}if \(!activationSettledRef\.current\) return\n/,
    'history refreshes wait for activation without reporting the ambiguous failure callers attach on')
  assert.match(chatView,
    /jsonOrThrow\(res, 'Runtime refresh failed'\)[\s\S]{0,400}if \(!activationSettledRef\.current\) return null/,
    'runtime refreshes never attach before activation')
  assert.match(chatView,
    /const signalPending = \(\) => \([\s\S]{0,80}&& activationSettledRef\.current[\s\S]{0,120}\)\s*if \(externalReconcileInFlightRef\.current\) return[\s\S]*while \(signalPending\(\)\) \{\s*const previous = processedExternalSignalRef\.current[\s\S]*if \(signalPending\(\)\) queueMicrotask\(reconcileExternalActivity\)/,
    'run signals stay unprocessed, without spinning, until activation settles')
  assert.match(chatView,
    /reconcileExternalActivity\(\)\s*\}, \[\s*activationSettled,\s*effectiveRunSignal\.seq,/,
    'a run start activation did not observe still attaches once it settles')
  assert.match(chatView,
    /const run = \(\{ recovery = false \} = \{\}\) => \{[\s\S]*?if \(\s*recovery\s*&& !hiddenRef\.current\s*&& activationPhaseRef\.current === 'error'\s*\) \{\s*retryActivation\(\)/,
    'the server coming back restarts a failed activation at once, whether a quiet retry is pending or they ran out')
  assert.match(chatView,
    /applyMessagesToView\(\[\], 0\)[\s\S]{0,300}disconnect\(\{ clearStreaming: true \}\)/,
    'a load that shows nothing also detaches any live stream')
})

test('peer activity handover observes fetched source identity, not live projection churn', () => {
  const peerTimeline = readFileSync(new URL('../../ChatView/PeerTimeline.jsx', import.meta.url), 'utf8')
  assert.match(peerTimeline, /const events = useMemo\([\s\S]*\[pages\]\)/,
    'activity source identity stays stable across streaming projection frames')
  assert.match(peerTimeline, /activityEvents: events/)
  assert.match(chatView,
    /useLayoutEffect\(\(\) => \{\s*reapplyActiveMode\(\)\s*\}, \[catchUpCommitSeq, transcriptReconcileSeq, peerTimeline\.activityEvents, reapplyActiveMode\]\)/,
    'one pre-paint source handover excludes streamItems and the whole projected timeline')
})
