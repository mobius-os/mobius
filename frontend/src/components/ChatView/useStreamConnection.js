import { questionAnswerPatch } from './questionSubmission.js'
import { useState, useEffect, useLayoutEffect, useRef, useCallback } from 'react'
import { getAuthHeaders, getToken, apiUrl, chatPath } from '../../api/client.js'
import {
  isChatStreamSystemEvent,
  shouldForwardChatStreamSystemEvent,
} from './chatSystemEvents.js'
import { questionKey, lastQuestionKey } from './questionKey.js'
import {
  questionResponseActivityChanged,
  questionResponseBaselineSnapshot,
} from './questionResponseActivity.js'
import {
  upsertQuestionItem,
  attachToolOutput,
  closeToolLifecycle,
  upsertTerminalErrorItem,
  appendThinkingChunk,
  replaceThinkingContent,
  anchorReplayedThinking,
  attachToolSources,
  attachViewedImage,
  attachGeneratedFile,
  reconcileStreamItems,
  applyTaskEvent,
  applyCompactionEvent,
  applyWorkEvent,
  appendTextItem,
  discardTextItem,
  replaceTextItem,
  startToolLifecycle,
  applySkillLoaded,
  attachToolInput,
} from './streamReducers.js'
import {
  readStoredStreamSnapshot,
  writeStoredStreamSnapshot,
  retireStoredStreamSnapshot,
  clearStoredStreamSnapshot,
} from './streamSnapshotCache.js'
import { mintSendCid } from './sendAttemptIdentity.js'
import { BEFORE_SHELL_RELOAD_EVENT } from '../../lib/shellReloadEvents.js'
import { agentViewport } from '../../lib/agentViewport.js'
import { togetherPicks } from '../../lib/ownAgentPicks.js'
import { ChatTransportError, chatHttpError } from './sendErrors.js'
import {
  classifyReplayOutcome,
  claimIntentDispatch,
  holdInteractiveDispatch,
  enqueueIntent,
  markIntentLocallyQueued,
  outboxPrincipalKey,
  retireIntent,
} from './chatOutbox.js'
import {
  getRecoverySnapshot,
  getDeliveryReadySnapshot,
  reportNetworkReachable,
  subscribeRecovery,
  verifyConnectivity,
} from '../../lib/connectivityStore.js'
import { sendWithAmbiguityRecovery } from './sendTransportRecovery.js'
import {
  TEXT_REVEAL_MIN_COMMIT_MS,
  textRevealBudget,
  TextRevealPacer,
} from './streamCadence.js'
import {
  QUICK_WAKE_HIDDEN_MS,
  BROADCAST_REGISTRATION_WINDOW_MS,
} from './streamTiming.js'

// Local comparison token, not a server identity. Reuse the send attempt's
// LAN-compatible mint so a missing secure-context randomUUID cannot crash mount.
const newStreamTurnOwner = mintSendCid

// Hard cap on the send POST. It normally returns 202 immediately. Keep this
// above every bounded backend wait: aborting at 20s while a request was still
// queued behind SQLAlchemy's former 30s pool checkout produced an ambiguous
// outcome — ChatView restored the draft as "failed", then the server accepted
// the already-arrived request and the same text appeared in the transcript.
// SQLite no longer has that fixed checkout ceiling, but 45s keeps rolling
// deployments / slower external DBs on the safe side of the same contract.
export const SEND_POST_TIMEOUT_MS = 45000

export function streamCatchUpOwnerMatches(owner, current) {
  return owner?.generation === current?.generation
    && String(owner?.chatId ?? '') === String(current?.chatId ?? '')
}

export async function retireInteractiveIntent({
  cid,
  chatId,
  outcome,
  outboxRetained,
  retire = retireIntent,
}) {
  const retired = await retire(cid, { chatId, outcome })
  return retired ? false : outboxRetained
}

// chats_stream.py sends keepalive SSE comments every 30s. Two missed
// keepalives plus grace means a socket is no longer demonstrably healthy
// and the long-standing frozen-tab reconnect defense should take over.
const FRESH_SSE_READ_MS = 70000

// One server keepalive interval plus grace, deliberately shorter than the
// broad freshness window above. A quick wake may keep a socket because it
// read recently, but if that exact controller produces no later read by this
// deadline, treat it as silently dead and replace it: the user did not
// initiate anything, and a baseline comparison makes still-flowing keepalives
// a no-op.
const KEPT_SOCKET_DEADMAN_MS = 40000

/**
 * Hook that manages an SSE connection to /api/chats/{chatId}/stream.
 *
 * Text tokens are buffered and released character-by-character via
 * requestAnimationFrame for a smooth typewriter effect. Tool events
 * and non-text events are applied immediately.
 *
 * SSE event vocabulary — what the backend producers (see
 * `backend/app/chat.py` + runners) send, and how this hook handles
 * each. Adding a new event type requires editing BOTH the backend
 * emitter AND the dispatch switch below in this file.
 *
 *   stream_snapshot       Server-reduced assistant items at the exact
 *                         subscription boundary
 *                         { items, assistant_message_id }. Seeds reconnect
 *                         catch-up so prior deltas need not be replayed.
 *   assistant_identity    Replay-safe row identity for a subscriber that
 *                         attached before the sink could seed a snapshot.
 *   text                  Streamed assistant token chunk
 *                         { content }. Buffered + drained by rAF.
 *   text_boundary         Next text starts a fresh assistant block.
 *                         Used when the provider starts a new assistant
 *                         message item without a visible tool between them.
 *   tool_start            Tool invocation began
 *                         { tool, input? }. Appends a tool block
 *                         with status='running'.
 *   tool_input            Backfill summary (assistant block arrived
 *                         after start). { input }.
 *   tool_output           Tool finished, here's its result
 *                         { content }. Attaches to running block.
 *   tool_sources          WebSearch source metadata
 *                         { sources }. Stamps source chips onto block.
 *   tool_end              Marks the running tool done (status flip).
 *   viewed_image          A finished ViewImage's chat snapshot, bound at
 *                         turn end { tool_use_id, viewed_image_media }.
 *   skill_loaded          Agent loaded a skill { skill }. Adds a receipt to
 *                         the running tool; the transcript derives a quiet,
 *                         standalone skill-read activity from it.
 *   task_start            A delegating turn spawned a background helper
 *                         { task_id, description, task_type, tool_use_id }.
 *                         Upserts a live subagent chip (SubagentChips).
 *   task_progress         Helper tick { task_id, usage, last_tool_name,
 *                         tool_use_id }. Refreshes the chip's activity line.
 *   task_done             Helper finished { task_id, status, summary,
 *                         tool_use_id }. Freezes the chip's terminal state.
 *   question              AskUserQuestion fired
 *                         { question_id, questions: [...] }. Renders a
 *                         card, absorbing the call's own tool_start
 *                         block in place (see streamReducers.js).
 *   secure_input_request  Trusted one-use input card. Prompt labels and status
 *                         persist; submitted values never ride SSE or chat.
 *   work                  Someone else's agent began a run of steps, which
 *                         only its owner is sent (backend reply_view.py).
 *                         { minor? }: true while it only thinks or keeps
 *                         its own records. Stands in for all of them.
 *   context_compacting    Provider started condensing its native context
 *                         window. Appends a quiet, standalone timeline
 *                         marker, running; this is not tool activity or a
 *                         handoff summary.
 *   context_compacted     It finished: settles that marker, or appends a
 *                         settled one when only the end was reported.
 *   queued_turn_starting  Backend about to promote a queued message
 *                         { ts }. Notifies caller via callback.
 *   steered_into_turn     THE CUT. The transcript split has committed: the
 *                         pre-steer assistant segment is sealed and the
 *                         steered user row(s) are in the transcript
 *                         { messages }. Published by the live
 *                         provider handle at its durable seal. Notifies caller
 *                         so it promotes the live stream into its own message,
 *                         re-bases streamItems for the continuation, and
 *                         renders the row inline as content growth. There is
 *                         no separate "accepted" event. During deferred
 *                         settlement an existing queued-row conversion
 *                         remains in the tray until the cut; a direct composer
 *                         steer has no tray row and keeps its durable reserve
 *                         hidden until either the cut or a queued fallback.
 *   steer_delivery_failed Provider delivery did not settle before the turn
 *                         ended. The named cids remain durably queued; release
 *                         their temporary steer reservation and reconcile.
 *   catch_up_done         Replay burst finished; live events follow.
 *   error                 { message }. Surfaced inline.
 *   done                  Turn complete; SSE closes.
 *
 * System events such as theme_updated and app_updated are forwarded to
 * `onSystemEvent` instead of touching `streamItems` — they aren't chat
 * content. Shell rebuild events are forwarded only when they are live, not
 * during chat catch-up replay, because an old replayed `shell_rebuilt` would
 * otherwise re-arm the shell refresh badge every time the user switches chats.
 *
 * @param {string} chatId
 * @param {object} callbacks
 * @param {(info?: {continues: boolean, promotedTs: number|null}) => void} [callbacks.onStreamEnd]
 *   Fired after pending text has finished revealing; promotion and stream
 *   shutdown share the same commit so the final row never flashes.
 * @param {() => void} [callbacks.onConnectionLost]
 *   Fired when this browser exhausts its reconnect attempts but the backend
 *   turn may still be running. Callers may preserve the last-good payload,
 *   but must not treat this as a terminal run boundary.
 * @param {(nextAssistantMessageId: string) => void} [callbacks.onReplyReplaced]
 *   Fired before a catch-up that belongs to another reply replaces the one on
 *   screen, whose end this socket never saw. Callers keep that reply until the
 *   authoritative read this asks for brings its saved row.
 * @param {(event: object) => void} [callbacks.onSystemEvent]
 *   Fired for non-chat SSE events (theme/app/shell). Not buffered.
 * @param {(opts?: object) => object|null|Promise<object|null>} [callbacks.onNeedsRefresh]
 *   Fired when the stream returns 204 outside the post-send race
 *   window — caller should refetch persisted DB state. A terminal refresh
 *   supplies isCurrent and onReconciled: check ownership after each await,
 *   then call onReconciled(runtime) in the same synchronous commit that
 *   installs the authoritative transcript. Failed refreshes must not call it.
 * @param {() => void} [callbacks.onCatchUpSettled]
 *   Fired after subscribe-time replay commits, or after its terminal /
 *   disconnected fallback refresh settles.
 * @param {(info: {ts: number|null, message: object|null}) => void} [callbacks.onQueuedTurnStarting]
 *   Fired when the backend is about to promote queued follow-ups; `ts`
 *   identifies the first pending entry in the promoted group and `message`
 *   is the backend-authoritative combined user message when available.
 * @param {(info: {messages: Array<object>, assistantMessageId: string|null, sealedItems: Array<object>|null, nextAssistantMessageId: string|null, items: Array<object>, pendingRevision?: number}) => void} [callbacks.onSteeredIntoTurn]
 *   Fired when the steer's transcript split has COMMITTED. The caller seals the
 *   live stream into its own message, drops the queued-tray entry, and renders
 *   the steered message inline.
 * @param {(questionId: string|null) => void} [callbacks.onLiveQuestion]
 *   Fired when the stream shows the currently-live AskUserQuestion card.
 * @param {(requests: Array<object>) => void} [callbacks.onOwnerRequests]
 *   Fired with the chat's whole current `owner_requests` projection
 *   (`owner_requests_changed`), once the reply text above it has revealed.
 * @param {(questionKey: string) => void} [callbacks.onQuestionResponseStart]
 *   Fired in the same React commit as the first renderable assistant activity
 *   after an answer (a card's, or an owner-requests answer's started turn:
 *   attachStartedTurn's `responseKey`). The answer patch itself is not
 *   response activity.
 * @param {boolean} [callbacks.transportActive=true] Whether this ChatView is
 *   the painted pane runtime. A hidden retained owner keeps state but cannot
 *   attach a socket.
 *
 * @returns {{
 *   streamItems: Array<
 *     | {type: 'text', content: string}
 *     | {type: 'tool', tool: string, input: string, output: string,
 *        status: 'running' | 'done'}
 *     | {type: 'question', questions: Array<object>,
 *        question_id?: string, answers?: object, absorbedTool?: string}
 *     | {type: 'error', message: string}
 *   >,
 *   latestItemsRef: React.MutableRefObject<Array<object>>,
 *   streamAssistantMessageId: string | null,
 *   latestAssistantMessageIdRef: React.MutableRefObject<string | null>,
 *   isStreaming: boolean,
 *   isStreamingRef: React.MutableRefObject<boolean>,
 *   connectionError: string | null,
 *   catchUpCommitSeq: number,
 *   sendMessage: (text: string, attachments?: Array<object>,
 *                 opts?: {hidden?: boolean, queueOnly?: boolean, cid?: string,
 *                         forceSteer?: boolean, directSteer?: boolean,
 *                         continuation?: 'manual',
 *                         consumePendingCids?: string[], answers?: object})
 *                 => Promise<object>,
 *   connectToStream: () => void,
 *   retry: () => void,
 *   disconnect: (opts?: {clearStreaming?: boolean}) => void,
 *   clearStreamItems: () => void,
 *   retireStaleStreamFrame: () => void,
 * }}
 *
 * `isStreamingRef` is the synchronous mirror of `isStreaming`. It
 * exists because ChatView's `handleStop` reads it from a closure
 * that crosses a render boundary (after the `/chat/stop` await),
 * and the queue-vs-fresh-send guard in `doSend` reads it from a
 * callback fired while the turn's state commits. Both paths
 * need the latest value RIGHT NOW, not the value captured at last
 * render — so the ref is load-bearing, not a convenience.
 */
export default function useStreamConnection(chatId, {
  onStreamEnd,
  onConnectionLost,
  onReplyReplaced,
  onSystemEvent,
  onNeedsRefresh,
  onCatchUpSettled,
  onQueuedTurnStarting,
  onSteeredIntoTurn,
  onSteerDeliveryFailed,
  onLiveQuestion,
  onOwnerRequests,
  onQuestionResponseStart,
  onContextUsage,
  onOwnerSendAccepted,
  transportActive = true,
}) {
  // ChatView owns pane visibility. A retained, hidden owner keeps its stream
  // snapshot and reconnect intent, but cannot claim a transport until visible.
  // ChatView's activation handshake reconciles runtime truth on that return.
  const transportActiveRef = useRef(transportActive)
  transportActiveRef.current = transportActive
  // sessionStorage reads and JSON parsing are synchronous. Lazy initialization
  // keeps them off every frame-paced render while a reply is revealing.
  const initialStreamSnapshotRef = useRef(null)
  if (initialStreamSnapshotRef.current === null) {
    initialStreamSnapshotRef.current = readStoredStreamSnapshot(chatId)
  }
  const [streamItems, _setStreamItems] = useState(
    () => initialStreamSnapshotRef.current.items,
  )
  const [streamAssistantMessageId, _setStreamAssistantMessageId] = useState(
    () => initialStreamSnapshotRef.current.assistantMessageId,
  )
  const latestItemsRef = useRef(streamItems)
  const latestAssistantMessageIdRef = useRef(streamAssistantMessageId)
  // A local turn owns its frame before the backend has allocated an assistant
  // id. Keep this identity through first attachment, catch-up, and hiding.
  const streamTurnOwnerRef = useRef(null)
  if (streamTurnOwnerRef.current === null) streamTurnOwnerRef.current = newStreamTurnOwner()
  // Snapshot of the last non-empty latestItemsRef value. Written every
  // time items become non-empty; never cleared by a reconnect reset.
  // On retry exhaustion we promote from this ref so the user sees the
  // partial response instead of a blank screen.
  //
  // CONTRACT: updated before any reconnect changes latestItemsRef.
  // Reconnect no longer wipes the visible stream while catch-up is in flight;
  // the snapshot is still the fallback if replay fails before catch_up_done.
  const lastGoodItemsRef = useRef(streamItems)
  // Set to true from the first event of a catch-up burst on a new
  // connection. The previous visible snapshot remains intact until the
  // catch-up commits; if replay stalls on a tool-only pause or drops before
  // catch_up_done, the user still sees the last real stream state.
  const catchUpStartedRef = useRef(false)
  // Monotonic counter bumped on every atomic catch-up commit. useScrollMode
  // reads it to cloak the first post-reconnect commit (lever 3): after a real
  // reconnect the reconcile can still re-settle heights, so the scroll machine
  // re-holds the reading position once the commit lands. A quick-wake kept
  // socket never reconnects, so it produces no commit and no bump — the shade
  // glance can't blink the chat.
  const [catchUpCommitSeq, setCatchUpCommitSeq] = useState(0)
  const onQuestionResponseStartRef = useRef(onQuestionResponseStart)
  onQuestionResponseStartRef.current = onQuestionResponseStart
  // An answered card stays anchored until the assistant surface actually
  // changes. Capture its renderable baseline at submission instead of asking
  // each wire event to declare whether it counts: the comparison covers live
  // deltas and atomic reconnect snapshots through one owning path.
  const pendingQuestionResponseRef = useRef(null)
  const respondedQuestionKeysRef = useRef(new Set())

  // Wrapper that keeps latestItemsRef in sync synchronously.
  // This prevents promoteStreamToMessages from reading stale items
  // when called from a requestAnimationFrame that fires before React
  // processes a queued state updater.
  const setStreamItems = useCallback((updater) => {
    const previous = latestItemsRef.current
    const next = typeof updater === 'function' ? updater(previous) : updater
    if (next.length > 0) lastGoodItemsRef.current = next
    latestItemsRef.current = next
    _setStreamItems(next)
    return next !== previous
  }, [])

  const setStreamAssistantMessageId = useCallback((value) => {
    const next = typeof value === 'string' && value ? value : null
    if (next && latestAssistantMessageIdRef.current
        && next !== latestAssistantMessageIdRef.current) {
      streamTurnOwnerRef.current = newStreamTurnOwner()
    }
    latestAssistantMessageIdRef.current = next
    _setStreamAssistantMessageId(next)
  }, [])

  const publishQuestionResponseStart = useCallback((questionResponseKey) => {
    if (!questionResponseKey) return
    onQuestionResponseStartRef.current?.(questionResponseKey)
  }, [])

  const armQuestionResponse = useCallback((questionResponseKey, items, { answer_turn } = {}) => {
    if (questionResponseKey && answer_turn === 'none') {
      // An answered control can settle without producing agent output. Retire
      // only its response baseline, including one armed by an earlier replay.
      respondedQuestionKeysRef.current.add(questionResponseKey)
      if (pendingQuestionResponseRef.current?.questionKey === questionResponseKey) {
        pendingQuestionResponseRef.current = null
      }
      return
    }
    if (!questionResponseKey
        || respondedQuestionKeysRef.current.has(questionResponseKey)
        || pendingQuestionResponseRef.current?.questionKey === questionResponseKey) {
      return
    }
    const baselineItems = Array.isArray(items)
      ? items
      : (latestItemsRef.current.length > 0
          ? latestItemsRef.current
          : lastGoodItemsRef.current)
    pendingQuestionResponseRef.current = {
      questionKey: questionResponseKey,
      baseline: questionResponseBaselineSnapshot(baselineItems, questionResponseKey),
    }
  }, [])

  const clearQuestionResponseTracking = useCallback(() => {
    pendingQuestionResponseRef.current = null
    respondedQuestionKeysRef.current.clear()
  }, [])

  // Commit renderable stream state first, then publish its answer-boundary
  // identity. ChatView reacts in a layout effect, so the card releases to
  // FOLLOW only after the new response DOM exists and before that frame paints.
  // Answer controls and absorbed question-tool settlement are removed by the
  // render projection, so transport vocabulary cannot accidentally move it.
  const commitRenderableStreamItems = useCallback((updater) => {
    const changed = setStreamItems(updater)
    const pending = pendingQuestionResponseRef.current
    if (changed && pending && questionResponseActivityChanged(
      pending.baseline,
      latestItemsRef.current,
    )) {
      pendingQuestionResponseRef.current = null
      respondedQuestionKeysRef.current.add(pending.questionKey)
      publishQuestionResponseStart(pending.questionKey)
    }
    return changed
  }, [publishQuestionResponseStart, setStreamItems])

  const [isStreaming, _setIsStreaming] = useState(false)
  const isStreamingRef = useRef(false)
  function setIsStreaming(v) { isStreamingRef.current = v; _setIsStreaming(v) }
  // Reconnect intent is deliberately separate from `isStreaming`.
  // `isStreaming` drives UI state and can be disturbed by browser
  // sleep/wake network EOFs. This ref tracks whether the current turn
  // has seen a terminal signal yet. Idle chats only reconnect when
  // this is true; `done`, terminal 204, and Stop retire it.
  const wantsReconnectRef = useRef(false)
  const [connectionError, _setConnectionError] = useState(null)
  const connectionErrorRef = useRef(null)
  function setConnectionError(v) { connectionErrorRef.current = v; _setConnectionError(v) }

  const abortRef = useRef(null)
  // Attachment belongs here, not to each caller that observes a wake. Hidden
  // or offline invalidates the old socket; the first replacement clears it so
  // visible, online, runtime refresh, and recovery can share even a pending GET.
  const connectionStaleRef = useRef(false)
  const connectionGenerationRef = useRef(0)
  const keptSocketDeadmanTimerRef = useRef(null)
  const retryCount = useRef(0)
  const chatIdRef = useRef(chatId)
  // The chat whose live stream is currently responsible for streamItems.
  // Do not derive this from chatIdRef during cleanup: on a route change React
  // renders the new chat before running the old effect cleanup, so the cleanup
  // would otherwise persist the old stream snapshot under the new chat's key.
  const activeStreamChatIdRef = useRef(chatId)
  chatIdRef.current = chatId
  const writeLatestStreamSnapshot = useCallback(() => {
    writeStoredStreamSnapshot(activeStreamChatIdRef.current, {
      items: latestItemsRef.current,
      assistantMessageId: latestAssistantMessageIdRef.current,
      turnOwner: streamTurnOwnerRef.current,
    })
  }, [])
  // Only the painted runtime owner writes the shared per-chat cache. Shell can
  // retain a hidden twin of the same chat in the other workspace world; its
  // frozen frame would overwrite the live owner's newer one, or bring back a
  // turn the live owner's terminal boundary already cleared.
  //
  // Ownership alone is not enough: a twin that becomes painted still shows the
  // frame it parked with, which may predate a boundary the previous owner
  // already cleared. Its frame becomes authoritative again only once the frame
  // the previous owner handed over, its own catch-up, terminal reconcile or
  // stream retirement replaces it.
  //
  // Deletion follows the same authority: a hidden twin may retire its own
  // stale frame locally, but deleting the shared cache would discard the
  // painted owner's newer one. Every cache mutation goes through these two.
  const frameAuthoritativeRef = useRef(transportActive)
  const persistLatestStreamSnapshot = useCallback(() => {
    if (transportActiveRef.current && frameAuthoritativeRef.current) {
      writeLatestStreamSnapshot()
    }
  }, [writeLatestStreamSnapshot])
  const clearSharedStreamSnapshot = useCallback(() => {
    if (transportActiveRef.current) clearStoredStreamSnapshot(activeStreamChatIdRef.current)
  }, [])
  // Stop can confirm after this pane has been hidden. Its local promotion still
  // retires the frame, but the normal painted-owner clear cannot touch storage.
  // Compare the click-time turn owner before evicting: first attachment can
  // assign the assistant id later, and a twin can hand off a newer frame.
  const retireStoppedStreamSnapshot = useCallback((stoppedTurnOwner) => {
    // Neither a late server id nor equal content proves ownership. A painted
    // twin or a replacement turn always has its own owner token.
    retireStoredStreamSnapshot(activeStreamChatIdRef.current, stoppedTurnOwner)
  }, [])

  // Tracks setTimeout handles for reconnect attempts so unmount can
  // cancel them. Without this, a timer scheduled by the SSE loop can
  // fire after unmount and call connectRef.current — which then
  // setState on a dead component (React warning + potential leak).
  const reconnectTimersRef = useRef(new Set())
  function scheduleReconnect(fn, delay) {
    const handle = setTimeout(() => {
      reconnectTimersRef.current.delete(handle)
      fn()
    }, delay)
    reconnectTimersRef.current.add(handle)
    return handle
  }
  function cancelReconnectTimers() {
    for (const h of reconnectTimersRef.current) clearTimeout(h)
    reconnectTimersRef.current.clear()
  }

  function keptSocketDeadmanMs() {
    const override = typeof window !== 'undefined'
      ? window.__MOBIUS_KEPT_SOCKET_DEADMAN_MS
      : undefined
    return Number.isFinite(override) && override >= 0
      ? override
      : KEPT_SOCKET_DEADMAN_MS
  }

  function clearKeptSocketDeadman() {
    if (!keptSocketDeadmanTimerRef.current) return
    clearTimeout(keptSocketDeadmanTimerRef.current)
    keptSocketDeadmanTimerRef.current = null
  }

  function armKeptSocketDeadman(controller, readBaseline) {
    clearKeptSocketDeadman()
    keptSocketDeadmanTimerRef.current = setTimeout(() => {
      keptSocketDeadmanTimerRef.current = null
      if (abortRef.current !== controller) return
      if (lastReadAtRef.current > readBaseline) return
      if (!wantsReconnectRef.current && !isStreamingRef.current) return
      controller.abort()
      if (abortRef.current === controller) abortRef.current = null
      connectRef.current?.(true)
    }, keptSocketDeadmanMs())
  }

  // Timestamp of the most recent sendMessage call. A 204 from /stream
  // shortly after a send means the broadcast hasn't been registered yet
  // — not that the agent already finished. Distinguishing these
  // prevents an onNeedsRefresh → fetchMessages race that wipes the
  // optimistic user message before the DB persists it.
  const justSentAtRef = useRef(0)
  // Last successful body chunk from /stream. Comment-only keepalives count:
  // the invariant is transport liveness, not whether the chunk carried a
  // chat event.
  const lastReadAtRef = useRef(0)
  // Hidden duration is sampled on visibilitychange so a quick hide/show can
  // keep a fresh active socket instead of forcing a catch-up replay.
  const hiddenAtRef = useRef(
    typeof document !== 'undefined' && document.visibilityState === 'hidden'
      ? Date.now()
      : 0
  )
  const lastHiddenDurationRef = useRef(null)
  const lastWakeAtRef = useRef(0)

  // Max innerHeight ever observed for this session. Used as the viewport
  // height sent to the backend (which forwards it to the agent so its
  // screenshots match the partner's framing). interactive-widget=
  // resizes-content shrinks innerHeight when the keyboard opens — and
  // POST /messages typically fires WITH the keyboard open — so the raw
  // value is keyboard-poisoned. Max-tracking is specific to agent screenshot
  // framing; the visible chat spacer intentionally responds to the keyboard.
  const maxInnerHeightRef = useRef(
    typeof window !== 'undefined' ? window.innerHeight : 0
  )

  // Character buffer for smooth text reveal.
  const textBufferRef = useRef('')
  // Provider ownership for the buffered characters. A question can interleave
  // between deltas of one Codex message item, so the drain cannot infer its
  // target from whichever block happens to be last when a frame commits.
  const textBufferItemIdRef = useRef(null)
  const rafRef = useRef(null)
  const drainingRef = useRef(false)
  const lastDrainAtRef = useRef(null)
  const drainCarryRef = useRef(0)
  const revealPacerRef = useRef(null)
  if (revealPacerRef.current === null) revealPacerRef.current = new TextRevealPacer()
  const finishRevealRef = useRef(null)
  // Set by `text_boundary`: the next text chunk must create a new text item
  // instead of appending to the previous text item. This preserves provider
  // assistant-message boundaries even when the separator was hidden/internal
  // work rather than a visible tool block.
  const forceNewTextBlockRef = useRef(false)

  function appendTextChunk(prev, chunk, textItemId = textBufferItemIdRef.current) {
    const updated = appendTextItem(prev, chunk, {
      textItemId,
      forceNew: forceNewTextBlockRef.current,
    })
    forceNewTextBlockRef.current = false
    return updated
  }

  // Apply the authoritative full text carried by a `text_final` event (the
  // SDK's AssistantMessage TextBlock). Item identity can target an earlier
  // block across an interleaved question; legacy replay gets the narrow
  // prefix/question/suffix repair in replaceTextItem.
  function replaceLastText(prev, content, textItemId = null) {
    const updated = replaceTextItem(prev, content, {
      textItemId,
      forceNew: forceNewTextBlockRef.current,
    })
    forceNewTextBlockRef.current = false
    return updated
  }

  // Drain the text buffer character-by-character.
  const startDraining = useCallback(() => {
    if (drainingRef.current) return
    drainingRef.current = true

    function drain(now) {
      const buf = textBufferRef.current
      if (buf.length === 0) {
        drainingRef.current = false
        lastDrainAtRef.current = null
        drainCarryRef.current = 0
        rafRef.current = null
        finishRevealRef.current?.()
        return
      }

      const frameAt = Number.isFinite(now) ? now : performance.now()
      const previousAt = lastDrainAtRef.current
      const elapsedMs = previousAt == null ? 1000 / 60 : frameAt - previousAt
      if (previousAt != null && elapsedMs < TEXT_REVEAL_MIN_COMMIT_MS) {
        rafRef.current = requestAnimationFrame(drain)
        return
      }

      const budget = textRevealBudget({
        elapsedMs,
        carry: drainCarryRef.current,
        bufferLength: buf.length,
        charsPerSecond: revealPacerRef.current.rate(buf.length, elapsedMs, frameAt),
      })
      // Fractional credit must advance even when a slow stream has not earned
      // a full character yet; otherwise a fresh sub-60 chars/sec burst can stall.
      lastDrainAtRef.current = frameAt
      drainCarryRef.current = budget.carry
      if (budget.count === 0) {
        rafRef.current = requestAnimationFrame(drain)
        return
      }

      const chunk = buf.slice(0, budget.count)
      const textItemId = textBufferItemIdRef.current
      textBufferRef.current = buf.slice(budget.count)

      commitRenderableStreamItems(
        prev => appendTextChunk(prev, chunk, textItemId),
      )

      rafRef.current = requestAnimationFrame(drain)
    }

    rafRef.current = requestAnimationFrame(drain)
  }, [commitRenderableStreamItems])

  // Flush all remaining buffer immediately.
  // IMPORTANT: always cancel rAF even if buffer looks empty — the drain
  // loop may have just taken the last chars and its setStreamItems hasn't
  // been processed yet.  Without this, promoteStreamToMessages() in
  // ChatView can read stale state and drop the final characters.
  const flushBuffer = useCallback(() => {
    if (rafRef.current) {
      cancelAnimationFrame(rafRef.current)
      rafRef.current = null
    }
    drainingRef.current = false
    lastDrainAtRef.current = null
    drainCarryRef.current = 0

    const remaining = textBufferRef.current
    if (!remaining) {
      finishRevealRef.current?.()
      return
    }
    const textItemId = textBufferItemIdRef.current
    textBufferRef.current = ''
    textBufferItemIdRef.current = null

    commitRenderableStreamItems(
      prev => appendTextChunk(prev, remaining, textItemId),
    )
    finishRevealRef.current?.()
  }, [commitRenderableStreamItems])

  // Normal completion drains at the same pace as live text. A hidden document
  // cannot run rAF reliably; Stop/chat replacement also settle through flushBuffer.
  const finishTextReveal = useCallback(() => {
    if (!textBufferRef.current) return Promise.resolve()
    if (document.visibilityState === 'hidden') {
      flushBuffer()
      return Promise.resolve()
    }
    return new Promise(resolve => {
      const onVisibility = () => {
        if (document.visibilityState === 'hidden') flushBuffer()
      }
      finishRevealRef.current = () => {
        document.removeEventListener('visibilitychange', onVisibility)
        finishRevealRef.current = null
        resolve()
      }
      document.addEventListener('visibilitychange', onVisibility)
      startDraining()
    })
  }, [flushBuffer, startDraining])

  const disconnect = useCallback(({ clearStreaming = false } = {}) => {
    connectionGenerationRef.current += 1
    clearKeptSocketDeadman()
    // Salvage any text that's in the typewriter buffer but hasn't
    // been drained into streamItems yet. Without this, Stop loses
    // the most recent text chunks (up to ~1 frame of buffered
    // characters) because the drain rAF is cancelled below before it
    // gets to push them. promoteStreamToMessages reads latestItemsRef
    // — if the buffer didn't land, those chars are gone forever.
    //
    // Normal completion waits for the drain instead. Abort/Stop must salvage
    // immediately and release any pending completion before replacing its owner.
    flushBuffer()
    revealPacerRef.current = new TextRevealPacer()
    if (abortRef.current) {
      abortRef.current.abort()
      abortRef.current = null
    }
    drainingRef.current = false
    cancelReconnectTimers()
    if (clearStreaming) {
      wantsReconnectRef.current = false
      clearQuestionResponseTracking()
      setIsStreaming(false)
      setConnectionError(null)
      retryCount.current = 0
      justSentAtRef.current = 0
    }
  }, [clearQuestionResponseTracking, flushBuffer])

  useEffect(() => () => {
    // On chatId change: tear down the old connection AND wipe stream
    // state. Without the wipe, streamItems from the previous chat
    // survive into the new chat's mount: connectToStream(false) passes
    // resetState=false so the catch-up burst appends onto the survivor
    // items, and the user sees ghost content from the previous chat.
    // The bridge-partial bridge logic is NOT affected — useBridgePartial
    // captures its ts from the initial DB fetch, not from streamItems;
    // clearing streamItems here does not interact with that gate.
    disconnect()
    // disconnect() moves any final text reveal into latestItemsRef. Persist that
    // completed old-chat frame before the next effect changes the active id.
    persistLatestStreamSnapshot()
    setStreamItems([])
    setStreamAssistantMessageId(null)
    textBufferRef.current = ''
    textBufferItemIdRef.current = null
    forceNewTextBlockRef.current = false
    lastGoodItemsRef.current = []
    // Answers belong to the chat we're leaving; carrying them into the next
    // chat could re-arm a same-keyed question with a foreign answer.
    answerReceiptsByQuestionKeyRef.current.clear()
    clearQuestionResponseTracking()
  }, [
    chatId,
    clearQuestionResponseTracking,
    disconnect,
    persistLatestStreamSnapshot,
    setStreamAssistantMessageId,
    setStreamItems,
  ])

  const adoptStoredFrame = useCallback((stored) => {
    streamTurnOwnerRef.current = newStreamTurnOwner()
    // A frame read straight from the cache is only as current as the cache.
    frameAuthoritativeRef.current = transportActiveRef.current
    latestItemsRef.current = stored.items
    lastGoodItemsRef.current = stored.items
    latestAssistantMessageIdRef.current = stored.assistantMessageId
    _setStreamItems(stored.items)
    _setStreamAssistantMessageId(stored.assistantMessageId)
  }, [])

  useEffect(() => {
    activeStreamChatIdRef.current = chatId
    adoptStoredFrame(readStoredStreamSnapshot(chatId))
  }, [adoptStoredFrame, chatId])

  // A switch between the workspace worlds hides one copy of this chat and shows
  // its twin in one commit. The copy leaving hands its last frame to the cache
  // and the copy arriving takes it, before that commit paints: waiting for the
  // arriving copy's own catch-up first painted the reply as it stood when that
  // copy was last on screen, then moved the reader. React runs every layout
  // cleanup before any layout setup, so the frame is there to be taken.
  const wasTransportActiveRef = useRef(transportActive)
  useLayoutEffect(() => {
    const returned = transportActive && !wasTransportActiveRef.current
    wasTransportActiveRef.current = transportActive
    if (returned) {
      const stored = readStoredStreamSnapshot(activeStreamChatIdRef.current)
      // Nothing handed over, or this copy's own frame back: keep it as it is.
      if (stored.items.length > 0 && stored.turnOwner !== streamTurnOwnerRef.current) {
        adoptStoredFrame(stored)
      }
    }
    if (!transportActive) return undefined
    return () => {
      // Still active means a chat change or unmount, which the effect above owns.
      if (transportActiveRef.current) return
      // Text still being revealed is part of the frame.
      flushBuffer()
      if (frameAuthoritativeRef.current) writeLatestStreamSnapshot()
      frameAuthoritativeRef.current = false
    }
  }, [adoptStoredFrame, flushBuffer, transportActive, writeLatestStreamSnapshot])

  // Persist only at lifecycle boundaries. Chat switches and unmounts use the
  // cleanup above; document hiding is handled by the existing visibility
  // listener below.
  useEffect(() => {
    window.addEventListener('pagehide', persistLatestStreamSnapshot)
    window.addEventListener(BEFORE_SHELL_RELOAD_EVENT, persistLatestStreamSnapshot)
    return () => {
      window.removeEventListener('pagehide', persistLatestStreamSnapshot)
      window.removeEventListener(BEFORE_SHELL_RELOAD_EVENT, persistLatestStreamSnapshot)
    }
  }, [persistLatestStreamSnapshot])

  useEffect(() => {
    function trackMaxHeight() {
      if (window.innerHeight > maxInnerHeightRef.current) {
        maxInnerHeightRef.current = window.innerHeight
      }
    }
    trackMaxHeight()
    window.addEventListener('resize', trackMaxHeight)
    return () => window.removeEventListener('resize', trackMaxHeight)
  }, [])

  // Use a ref for connectToStream so handleReconnect always
  // calls the latest version (avoids stale closure).
  const connectRef = useRef(null)
  const onStreamEndRef = useRef(onStreamEnd)
  onStreamEndRef.current = onStreamEnd
  const onConnectionLostRef = useRef(onConnectionLost)
  onConnectionLostRef.current = onConnectionLost
  const onSystemEventRef = useRef(onSystemEvent)
  onSystemEventRef.current = onSystemEvent
  const onReplyReplacedRef = useRef(onReplyReplaced)
  onReplyReplacedRef.current = onReplyReplaced
  const onNeedsRefreshRef = useRef(onNeedsRefresh)
  onNeedsRefreshRef.current = onNeedsRefresh
  const onCatchUpSettledRef = useRef(onCatchUpSettled)
  onCatchUpSettledRef.current = onCatchUpSettled
  const onQueuedTurnStartingRef = useRef(onQueuedTurnStarting)
  onQueuedTurnStartingRef.current = onQueuedTurnStarting
  const onSteeredIntoTurnRef = useRef(onSteeredIntoTurn)
  onSteeredIntoTurnRef.current = onSteeredIntoTurn
  const onOwnerSendAcceptedRef = useRef(onOwnerSendAccepted)
  onOwnerSendAcceptedRef.current = onOwnerSendAccepted
  const onSteerDeliveryFailedRef = useRef(onSteerDeliveryFailed)
  onSteerDeliveryFailedRef.current = onSteerDeliveryFailed
  const onLiveQuestionRef = useRef(onLiveQuestion)
  onLiveQuestionRef.current = onLiveQuestion
  const onOwnerRequestsRef = useRef(onOwnerRequests)
  onOwnerRequestsRef.current = onOwnerRequests
  const onContextUsageRef = useRef(onContextUsage)
  onContextUsageRef.current = onContextUsage
  const queuedContinuationRef = useRef(false)
  // Carries the ts of the message the backend just promoted so the
  // frontend can remove the matching pending entry, even if the user
  // canceled or reordered items locally in the meantime.
  const queuedContinuationTsRef = useRef(null)
  const queuedContinuationMessageRef = useRef(null)

  // Answers the user submitted this turn, keyed by questionKey. The SSE
  // catch-up burst re-emits the original `question` event WITHOUT answers
  // (they live in chat.messages, not in the per-turn event stream), and
  // every reconnect path wipes streamItems before that replay — so
  // upsertQuestionItem's prev-item answer-carry has nothing to carry from
  // and the replayed card renders back to PENDING, visibly reverting the
  // user's answer mid-turn. This ref outlives the wipe: patchQuestionAnswers
  // records the answer here, and the `question` handler re-arms each incoming
  // event from it before upserting. Cleared on chatId change and at turn
  // `done` (the answer is durable in the promoted message by then).
  const answerReceiptsByQuestionKeyRef = useRef(new Map())

  // Patch the `answers` field on the matching question item in streamItems.
  // Used by doSendSilent's optimistic update when the question is still live
  // in streamItems (not yet promoted to messages) — without this, the
  // answered state only lands on messages[-1] (which may be the user message,
  // not the assistant), so the card never visually transitions to answered.
  // Stable: it reaches every reply through the submit handler, and a new
  // identity per render redraws each of them.
  const patchQuestionAnswers = useCallback((questionId, answers, disposition) => {
    const key = questionId ? `question_id:${questionId}` : null
    // Record the answer keyed by stable identity BEFORE touching streamItems,
    // so a later reconnect's catch-up replay (which wipes streamItems first)
    // can re-arm the replayed question event instead of reverting the card to
    // pending. When the questionId is known we record under that key directly;
    // an id-less (text-keyed) question is recorded from the matched item below.
    if (key) answerReceiptsByQuestionKeyRef.current.set(key, questionAnswerPatch(answers, disposition))
    const baselineItems = latestItemsRef.current.length > 0
      ? latestItemsRef.current
      : lastGoodItemsRef.current
    // For an id-less (text-keyed) answer, key on the LAST question item so this
    // matches ChatView's submitted questionKey and the catch-up path (all three
    // route through lastQuestionKey). Keying on the first would diverge for a
    // turn with two or more live cards, dropping the response-activity handoff.
    let matchedKey = key || lastQuestionKey(baselineItems)
    if (matchedKey) armQuestionResponse(matchedKey, baselineItems, disposition)
    setStreamItems(prev => {
      return prev.map(it => {
        if (it.type !== 'question') return it
        // When we have a questionId, match by id; otherwise patch every
        // question item and let the last one win the arming key above.
        const itKey = questionKey(it)
        if (key ? itKey === key : true) {
          if (!matchedKey) matchedKey = itKey
          if (!key) answerReceiptsByQuestionKeyRef.current.set(itKey, questionAnswerPatch(answers, disposition))
          return { ...it, ...questionAnswerPatch(answers, disposition) }
        }
        return it
      })
    })
  }, [armQuestionResponse, setStreamItems])

  const connectToStream = useCallback(async (resetState = false) => {
    if (!transportActiveRef.current) return
    if (abortRef.current && !connectionStaleRef.current
        && activeStreamChatIdRef.current === chatIdRef.current) return
    activeStreamChatIdRef.current = chatIdRef.current
    if (connectionErrorRef.current === 'disconnected') retryCount.current = 0
    disconnect()
    wantsReconnectRef.current = true
    connectionStaleRef.current = false
    const catchUpOwner = {
      generation: ++connectionGenerationRef.current,
      chatId: chatIdRef.current,
    }

    if (resetState) {
      // Keep the currently visible stream while a reconnect catch-up is in
      // flight. The catch-up burst is replayed from the beginning; if we wipe
      // visible items here, mobile background/foreground makes the in-progress
      // answer disappear until replay completes (or until a new live token
      // arrives). Instead, rebuild catch-up into a local buffer and replace
      // streamItems atomically at catch_up_done / done.
      catchUpStartedRef.current = false
      textBufferRef.current = ''
      textBufferItemIdRef.current = null
      forceNewTextBlockRef.current = false
    }

    const controller = new AbortController()
    abortRef.current = controller
    lastReadAtRef.current = 0
    // Sharing a pending attachment must not retain a silently hung GET forever.
    // Reuse the existing no-read deadline rather than a second retry owner.
    armKeptSocketDeadman(controller, 0)

    const isCurrent = () => streamCatchUpOwnerMatches(catchUpOwner, {
      generation: connectionGenerationRef.current,
      chatId: chatIdRef.current,
    })
    const settleOwnedCatchUp = () => {
      if (!isCurrent()) return
      onCatchUpSettledRef.current?.()
    }

    const refreshThenSettleCatchUp = (options) => {
      const refresh = onNeedsRefreshRef.current?.(options)
      // Refresh failures already render their own error. Either outcome must
      // release the outgoing chat rather than leave the handoff stranded.
      Promise.resolve(refresh).then(settleOwnedCatchUp, settleOwnedCatchUp)
    }

    try {
      const res = await fetch(
        apiUrl(`/api${chatPath(chatIdRef.current)}/stream`),
        {
          headers: {
            ...getAuthHeaders(),
            'X-Mobius-Stream-Snapshot': '1',
          },
          signal: controller.signal,
        },
      )
      reportNetworkReachable()

      // Stale-connection guard. Between scheduling this fetch and its
      // resolution, the connection we belong to may have been torn down
      // and replaced — disconnect()/Stop aborts the controller and nulls
      // abortRef, and a fresh send (or visibility/online reconnect)
      // installs a NEW controller. The classic case: Stop calls
      // disconnect({clearStreaming:true}) (zeroing justSentAtRef) and
      // ChatView immediately resends via sendMessage → connectToStream
      // with a new controller. If a now-orphaned continuation's fetch
      // resolves here AFTER that, running the 204/terminal-refresh logic
      // below would clobber the freshly-resent turn (e.g. Date.now() -
      // justSentAtRef pushes past the broadcast-registration window and
      // hits the DB-refresh path, wiping the new optimistic message).
      // An aborted fetch normally rejects with AbortError and lands in
      // catch, but the abort can land in the gap between resolution and
      // this line — so bail explicitly whenever we're no longer the
      // active controller.
      if (abortRef.current !== controller) return

      if (res.status === 204) {
        // A 204 within ~1.5s of sendMessage means the broadcast hasn't
        // been registered yet (POST→GET race inside the same event
        // loop), not that the agent already finished. Schedule a
        // reconnect instead of refreshing from the DB — a DB refresh
        // here would overwrite the optimistic user message before the
        // backend has finished persisting it.
        const sinceSend = Date.now() - justSentAtRef.current
        if (sinceSend < BROADCAST_REGISTRATION_WINDOW_MS) {
          abortRef.current = null
          scheduleReconnect(() => connectRef.current?.(false), 300)
          return
        }

        // No broadcast does not prove the logical turn completed: a restart
        // may have parked it. Keep its last visible answer until detail owns
        // the replacement. Retiring first collapses the transcript while the
        // fetch is pending; calling onStreamEnd also fabricates completion.
        let reconciled = false
        try {
          await onNeedsRefreshRef.current?.({
            force: true,
            terminal204: true,
            authoritative: true,
            isCurrent,
            onReconciled: (runtime) => {
              if (!isCurrent()) return
              reconciled = true
              frameAuthoritativeRef.current = true
              abortRef.current = null
              wantsReconnectRef.current = runtime.running && !runtime.pendingQuestionId
              clearSharedStreamSnapshot()
              lastGoodItemsRef.current = []
              setStreamItems([])
              setStreamAssistantMessageId(null)
              clearQuestionResponseTracking()
              answerReceiptsByQuestionKeyRef.current.clear()
              setConnectionError(null)
              retryCount.current = 0
              setIsStreaming(false)
              // The transcript and stream retirement share this synchronous
              // commit; the existing scroll owner holds the reading position.
              setCatchUpCommitSeq(seq => seq + 1)
            },
          })
        } catch {
          // Detail may reject or return null. Neither authorizes discarding
          // the answer; the existing disconnected Retry owns recovery.
        }
        if (!isCurrent()) return
        if (!reconciled) {
          abortRef.current = null
          wantsReconnectRef.current = true
          setConnectionError('disconnected')
          setIsStreaming(false)
        }
        settleOwnedCatchUp()
        return
      }

      if (!res.ok) {
        const error = new Error(`HTTP ${res.status}`)
        error.status = res.status
        throw error
      }

      setIsStreaming(true)
      wantsReconnectRef.current = true
      setConnectionError(null)
      retryCount.current = 0

      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      // The first reader.read() returns the catch-up burst as one chunk.
      // Rebuild catch-up off-screen, then swap it into view atomically. This
      // preserves the last visible stream during mobile resume and avoids a
      // temporary blank/thinking state while a long catch-up replay is parsed.
      let isCatchUp = true
      let catchUpItems = []
      let catchUpAssistantMessageId = null
      let catchUpRefreshRequested = false
      let seededByServerSnapshot = false

      const applyStreamItems = (updater) => {
        if (!isCatchUp) {
          commitRenderableStreamItems(updater)
          return
        }
        catchUpItems = typeof updater === 'function'
          ? updater(catchUpItems)
          : updater
      }

      const commitCatchUp = () => {
        if (!isCatchUp) return
        // The stream now belongs to another reply than the one this tab was
        // showing: that reply ended without this socket seeing its end (for
        // example a restart paused it and the server resumed in a new run).
        // Only the transcript has how it ended; the tab's copy of it is
        // whatever partial it last read, so ask for one authoritative read
        // unless this catch-up already asked for one.
        const previousReplyId = latestAssistantMessageIdRef.current
        const otherReply = !!previousReplyId
          && !!catchUpAssistantMessageId && previousReplyId !== catchUpAssistantMessageId
        const replyReplaced = otherReply && !catchUpRefreshRequested
        // The reply on screen leaves the stream here, so it is kept first.
        if (otherReply) onReplyReplacedRef.current?.(catchUpAssistantMessageId)
        if (catchUpItems.length > 0) {
          // Reconcile-into-existing (lever 2c): merge the replayed items onto
          // the on-screen items by key so unchanged items keep their object +
          // DOM identity through the commit, instead of replacing the whole
          // array with fresh objects (which remounted every ToolBlock, <img>,
          // KaTeX/highlight node in the answer). `prev` is the visible stream —
          // catch-up rebuilt off-screen into catchUpItems, so the snapshot- or
          // live-seeded on-screen items are what we reconcile onto (covers the
          // streamSnapshotCache hand-off: no duplicate append). A steer drop
          // leaves catchUpItems empty and falls to the authoritative branch
          // below, so dropped pre-steer items are never resurrected here.
          commitRenderableStreamItems(
            prev => reconcileStreamItems(prev, catchUpItems),
          )
        } else {
          // Empty replay is authoritative. Do not preserve a stale visible
          // snapshot here: after fast-forward, that snapshot may already be
          // represented by a persisted partial above the inserted user row.
          latestItemsRef.current = []
          lastGoodItemsRef.current = []
          clearSharedStreamSnapshot()
          _setStreamItems([])
        }
        setStreamAssistantMessageId(catchUpAssistantMessageId)
        frameAuthoritativeRef.current = true
        catchUpItems = []
        isCatchUp = false
        catchUpStartedRef.current = false
        // Signal the scroll machine to cloak this commit (lever 3). It only
        // acts once the chat is already revealed (a real reconnect / a Path-A
        // commit after the reveal cap); a pre-reveal mount commit is covered by
        // hide-then-reveal and a kept socket produces no commit at all.
        setCatchUpCommitSeq(s => s + 1)
        if (replyReplaced) refreshThenSettleCatchUp({ force: true, authoritative: true })
        else settleOwnedCatchUp()
      }

      const patchCatchUpQuestionAnswers = (questionId, answers, disposition) => {
        const key = questionId ? `question_id:${questionId}` : null
        if (key) answerReceiptsByQuestionKeyRef.current.set(key, questionAnswerPatch(answers, disposition))
        catchUpItems = catchUpItems.map(it => {
          if (it.type !== 'question') return it
          const itKey = questionKey(it)
          if (key ? itKey === key : true) {
            // An id-less answer patches every live card and records its answer;
            // arming keys on the last one, matching the live and submitted paths.
            if (!key) answerReceiptsByQuestionKeyRef.current.set(itKey, questionAnswerPatch(answers, disposition))
            return { ...it, ...questionAnswerPatch(answers, disposition) }
          }
          return it
        })
        const matchedKey = key || lastQuestionKey(catchUpItems)
        if (matchedKey) armQuestionResponse(matchedKey, catchUpItems, disposition)
      }

      while (true) {
        const { done, value } = await reader.read()
        if (!isCurrent()) return
        if (done) break
        lastReadAtRef.current = Date.now()

        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split('\n')
        buffer = lines.pop() ?? ''

        for (const line of lines) {
          if (!line.startsWith('data: ')) continue
          let event
          try { event = JSON.parse(line.slice(6)) } catch { continue }

          // First real event on this connection: the catch-up burst is
          // delivering content. Do not clear lastGoodItemsRef until catch-up
          // commits; if the connection drops mid-replay, the previous visible
          // stream is still the best snapshot.
          if (!catchUpStartedRef.current) {
            catchUpStartedRef.current = true
          }

          if (isChatStreamSystemEvent(event.type)) {
            if (shouldForwardChatStreamSystemEvent(event)) {
              onSystemEventRef.current?.(event)
            }
            continue
          }

          if (event.type === 'context_usage') {
            // A complete reading of the latest model call's context (the
            // server replays only the newest on reconnect); no stream content.
            onContextUsageRef.current?.(event)
            continue
          }

          // A subscription snapshot normally establishes identity first. The
          // event-level copy closes the smaller race where the broadcast is
          // visible before its sink can seed that snapshot. A different id is
          // never adopted implicitly: only the explicit steer cut below may
          // rotate an already-owned assistant segment.
          if (event.type !== 'stream_snapshot'
              && event.type !== 'steered_into_turn') {
            const eventMessageId = (
              typeof event.assistant_message_id === 'string'
              && event.assistant_message_id
            ) || null
            if (eventMessageId) {
              if (isCatchUp && catchUpAssistantMessageId === null) {
                catchUpAssistantMessageId = eventMessageId
              } else if (!isCatchUp && latestAssistantMessageIdRef.current === null) {
                setStreamAssistantMessageId(eventMessageId)
              }
            }
          }

          if (event.type === 'catch_up_done') {
            catchUpItems = anchorReplayedThinking(
              catchUpItems,
              event.ts,
              Date.now(),
            )
            commitCatchUp()
            continue
          }

          if (event.type === 'stream_snapshot') {
            // ChatEventSink reduced every content event before publishing it,
            // so this is the complete assistant surface at subscribe time.
            // Replace only the off-screen catch-up buffer; live deltas queued
            // after that boundary are still handled by the normal reducers.
            if (isCatchUp) {
              catchUpItems = Array.isArray(event.items)
                ? event.items.filter(Boolean)
                : []
              catchUpAssistantMessageId = (
                typeof event.assistant_message_id === 'string'
                && event.assistant_message_id
              ) || null
              seededByServerSnapshot = true
              textBufferRef.current = ''
              textBufferItemIdRef.current = null
              forceNewTextBlockRef.current = false
            }
          } else if (event.type === 'assistant_identity') {
            // Identity was adopted above; it has no renderable payload.
          } else if (event.type === 'text_boundary') {
            flushBuffer()
            if (event.replace_text_item_id) {
              applyStreamItems(
                prev => discardTextItem(prev, event.replace_text_item_id),
              )
            }
            forceNewTextBlockRef.current = true
          } else if (event.type === 'text') {
            const content = event.content || ''
            const textItemId = event.text_item_id || null
            if (isCatchUp) {
              // Catch-up burst: rebuild into the off-screen catch-up buffer.
              applyStreamItems(
                prev => appendTextChunk(prev, content, textItemId),
              )
            } else {
              // Live streaming: buffer for typewriter reveal.
              if (textBufferRef.current
                  && textBufferItemIdRef.current !== textItemId) {
                flushBuffer()
              }
              if (!textBufferRef.current) {
                textBufferItemIdRef.current = textItemId
              }
              textBufferRef.current += content
              revealPacerRef.current.receive(content.length, performance.now())
              if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) flushBuffer()
              else startDraining()
            }
          } else if (event.type === 'text_final') {
            const content = event.content || ''
            const textItemId = event.text_item_id || null
            const items = latestItemsRef.current
            const trailing = items[items.length - 1]
            const target = forceNewTextBlockRef.current ? null
              : (textItemId && items.findLast(item =>
                item.type === 'text' && item.text_item_id === textItemId))
                || (trailing?.type === 'text'
                  && (!textItemId || !trailing.text_item_id) ? trailing : null)
            const visible = target?.content || ''
            const pending = textBufferRef.current
            const sameBuffer = !pending || textBufferItemIdRef.current === textItemId
            const newItem = forceNewTextBlockRef.current || !items.length
              || (trailing?.type !== 'text' && trailing?.type !== 'question')
              || (textItemId && trailing?.type === 'text'
                && trailing.text_item_id && trailing.text_item_id !== textItemId)
            if (!isCatchUp && content && sameBuffer && (target || newItem)
                && content.startsWith(visible + pending)) {
              // A normal final confirms the prefix already received; reveal its
              // remaining suffix, including providers that deliver only a final.
              textBufferItemIdRef.current = textItemId
              textBufferRef.current = content.slice(visible.length)
              revealPacerRef.current.receive(
                textBufferRef.current.length - pending.length, performance.now(),
              )
              if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) flushBuffer()
              else startDraining()
            } else {
              // Corrections and legacy question interleaves remain authoritative;
              // do not mistake them for append-only text or duplicate a prefix.
              flushBuffer()
              if (content) applyStreamItems(
                prev => replaceLastText(prev, content, textItemId),
              )
            }
          } else if (event.type === 'thinking') {
            // The agent's extended reasoning (Claude thinking_delta /
            // Codex reasoning). Render it as a dim, secondary block so a
            // long silent "thinking" stretch shows live progress instead
            // of motionless dots. Flush any pending typewriter text first
            // so the thinking block lands in emit-order, not after text
            // that was buffered before it.
            const content = event.content || ''
            if (content || event.thinking_deferred) {
              flushBuffer()
              applyStreamItems(
                prev => appendThinkingChunk(
                  prev,
                  content,
                  Date.now(),
                  event.ts,
                  event.segment_id,
                  event,
                ),
              )
            }
          } else if (event.type === 'thinking_final') {
            // The completed thinking block repaired a thought whose streamed
            // preview lost a chunk; show the repaired whole.
            flushBuffer()
            applyStreamItems(
              prev => replaceThinkingContent(
                prev, event.thinking_id, event.thinking_content,
              ),
            )
          } else if (event.type === 'work') {
            flushBuffer()
            applyStreamItems(prev => applyWorkEvent(prev, event))
          } else if (event.type === 'context_compacting' || event.type === 'context_compacted') {
            // A first-class chronology boundary: flush prose so the marker
            // lands exactly where the provider compacted. MsgContent
            // deliberately renders it outside ActivityStretch and MarkerCard.
            flushBuffer()
            applyStreamItems(prev => applyCompactionEvent(prev, event))
          } else if (event.type === 'tool_start') {
            flushBuffer()
            // Codex identifies Memory here; Claude may add the same marker on
            // a later tool_input. One reducer owns the shared live block shape.
            applyStreamItems(
              prev => startToolLifecycle(prev, event),
            )
          } else if (event.type === 'tool_input') {
            // Backfill by stable identity. Older id-less events retain their
            // earliest-input-less fallback; a late id may be adopted only when
            // there is one unambiguous id-less candidate.
            applyStreamItems(prev => attachToolInput(prev, event))
          } else if (event.type === 'tool_output') {
            // Targets the tool's stable identity; legacy id-less events use the
            // last open lifecycle. An absorbed question still swallows its
            // post-answer echo (see streamReducers.js).
            applyStreamItems(prev => attachToolOutput(prev, event.content, event))
          } else if (event.type === 'tool_sources') {
            applyStreamItems(
              prev => attachToolSources(prev, event.sources, event.tool_use_id),
            )
          } else if (event.type === 'viewed_image') {
            applyStreamItems(prev => attachViewedImage(prev, event))
          } else if (event.type === 'generated_file') {
            // Append the turn-owned download block. Idempotent under catch-up
            // replay and identical to the durable reducer's event shape.
            applyStreamItems(prev => attachGeneratedFile(prev, event))
          } else if (event.type === 'tool_end') {
            applyStreamItems(
              prev => closeToolLifecycle(prev, event.tool_use_id),
            )
          } else if (event.type === 'skill_loaded') {
            // One pure reducer owns the live receipt shape; the backend event
            // reducer mirrors it for reloads and transcript compaction.
            applyStreamItems(
              prev => applySkillLoaded(prev, event),
            )
          } else if (
            event.type === 'task_start'
            || event.type === 'task_progress'
            || event.type === 'task_done'
          ) {
            // A delegating turn's background-helper lifecycle. These ENRICH the
            // existing Task/Agent tool block's `.subagent` map (joined by
            // tool_use_id, task_id-first) — the same pattern as skill_loaded.
            // The Task ToolBlock is left intact; its helper metadata rides
            // catch-up reconcile + promotion for free, so live/promoted/reloaded
            // (backend 247) render identically. Idempotent, so a replayed burst
            // can't duplicate a helper.
            applyStreamItems(
              prev => applyTaskEvent(prev, event, Date.now()),
            )
          } else if (event.type === 'question') {
            const questions = event.questions || []
            if (questions.length > 0 && questions[0]?.question) {
              flushBuffer()
              // Coalesce by stable identity (question id, falling back
              // to text) AND absorb the pending tool item for the same
              // call. The runner publishes tool_start(AskUserQuestion)
              // from the assistant tool_use block before can_use_tool
              // fires this event — same tool use, two wire shapes —
              // so appending here rendered the call twice (a running
              // tool block + the card). upsertQuestionItem replaces
              // the tool item in place (card keeps its position) and
              // carries already-patched answers on re-delivery so a
              // catch-up replay can't re-arm an answered card. See
              // streamReducers.js for the full policy; mirrors
              // backend/app/events.py:process_event identity keying.
              const incoming = { type: 'question', questions }
              if (event.response_mode) incoming.response_mode = event.response_mode
              if (event.secure_input) incoming.secure_input = event.secure_input
              if (event.platform_action) incoming.platform_action = event.platform_action
              if (event.key_request) incoming.key_request = event.key_request
              if (event.message) incoming.message = event.message
              if (event.question_id) incoming.question_id = event.question_id
              // Re-arm the replayed event with any answer the user already
              // submitted this turn. After a reconnect wipe upsertQuestionItem
              // has no prior item to carry answers from; this ref does, and it
              // outlived the wipe — so a catch-up replay re-renders the card
              // as ANSWERED instead of reverting it to pending.
              const knownReceipt = answerReceiptsByQuestionKeyRef.current.get(
                questionKey(incoming)
              )
              if (knownReceipt) Object.assign(incoming, knownReceipt)
              onLiveQuestionRef.current?.(event.question_id || null)
              applyStreamItems(
                prev => upsertQuestionItem(prev, incoming),
              )
            }
          } else if (event.type === 'secure_input_request') {
            flushBuffer()
            const incoming = {
              type: 'secure_input',
              request_id: event.request_id,
              mode: event.mode || 'sealed',
              title: event.title || 'Secure input',
              description: event.description || '',
              fields: Array.isArray(event.fields) ? event.fields : [],
              status: 'pending',
            }
            applyStreamItems(
              prev => [
                ...prev.filter(item => !(
                  item.type === 'secure_input'
                  && item.request_id === incoming.request_id
                )),
                incoming,
              ],
            )
          } else if (
            event.type === 'secure_input_filled'
            || event.type === 'secure_input_consuming'
            || event.type === 'secure_input_settled'
          ) {
            const status = event.type === 'secure_input_filled'
              ? 'filled'
              : event.type === 'secure_input_consuming'
                ? 'consuming'
                : (event.status || 'completed')
            applyStreamItems(prev => prev.map(item => (
              item.type === 'secure_input'
              && item.request_id === event.request_id
                ? { ...item, status }
                : item.type === 'question' && item.secure_input
                    && item.question_id === event.request_id && !item.answers
                  ? { ...item, secure_input: { ...item.secure_input, status } }
                  : item
            )))
          } else if (event.type === 'owner_requests_changed') {
            // The panel under the reply appears only once the text above it
            // has finished revealing; later events wait behind it in order,
            // as they do behind done.
            if (!isCatchUp) {
              await finishTextReveal()
              if (!isCurrent()) return
            }
            onOwnerRequestsRef.current?.(Array.isArray(event.requests) ? event.requests : [],
              Boolean(event.hidden), event.block_run_id ?? null, event.requests_version)
          } else if (event.type === 'answers_applied') {
            // The question was answered (by this tab, another tab, or the
            // in-process answer delivery). Patch the in-flight card to
            // answered and record the answer so a later catch-up replay
            // re-arms it instead of reverting to pending. Without this, an
            // already-connected stream — or a navigate-away-and-back — left
            // the card blank even though the DB block carries the answers,
            // because the persisted answered block is suppressed while a
            // same-id streaming card is still in flight.
            if (event.question_id || event.answers) {
              if (isCatchUp) {
                patchCatchUpQuestionAnswers(
                  event.question_id || null, event.answers || {}, event,
                )
              } else {
                patchQuestionAnswers(
                  event.question_id || null, event.answers || {}, event,
                )
              }
            }
          } else if (event.type === 'error') {
            flushBuffer()
            // The live and durable reducers share one presentation contract:
            // terminal errors close open tools, repeated errors coalesce, and
            // a restart pause stays BEFORE a trailing unanswered question.
            // Previously the browser appended that pause after the card while
            // the backend normalized it before the card, so only a refresh
            // restored chronological order after a platform restart.
            applyStreamItems(prev => upsertTerminalErrorItem(prev, event))
          } else if (event.type === 'queued_turn_starting') {
            streamTurnOwnerRef.current = newStreamTurnOwner()
            queuedContinuationRef.current = true
            queuedContinuationTsRef.current = event.ts ?? null
            queuedContinuationMessageRef.current = event.message || null
            onQueuedTurnStartingRef.current?.({
              ts: event.ts ?? null,
              message: event.message || null,
            })
          } else if (event.type === 'steered_into_turn') {
            // The writer committed the selected durable rows and their model
            // use together. HTTP steer acceptance alone can still fail at
            // provider delivery, so refresh only at this exact cut.
            onOwnerSendAcceptedRef.current?.()
            // THE CUT. The backend has committed the split — the pre-steer
            // assistant segment is sealed and the user message is in the
            // transcript — so the caller drops the queued-tray entry and
            // renders it inline as content growth (no send-time spacer/pin).
            // Flush the typewriter buffer FIRST so the pre-steer assistant
            // text is fully in latestItemsRef before the caller promotes it
            // to its own finished message — without this, the last frame of
            // buffered chars would land in the NEXT (post-steer) turn. The
            // post-steer text then streams in as normal `text` deltas.
            flushBuffer()
            if (isCatchUp) {
              // Replay during the catch-up burst (a mid-A2 reconnect or
              // remount): the sealed pre-steer assistant (A1) and the steered
              // user row (Q2) are DB rows now, so promoting the replayed
              // pre-steer text into a fresh message would DUPLICATE A1 and
              // re-inserting Q2 would duplicate the row. Drop the replayed
              // pre-steer segment from streamItems so the post-steer
              // continuation (A2) accumulates fresh and promotes as its own
              // assistant after Q2. Clear the off-screen catch-up buffer; the
              // visible stream is replaced only when catch-up commits.
              //
              // This reconstructs the SERVER's boundary because the cut sits at
              // its true position in the replayed log: the publisher is the seal
              // itself, so every event before it belongs to A1 and every event
              // after it belongs to A2. While the cut was published at HTTP
              // arrival instead, the A1 blocks that followed it survived here
              // and replayed as the head of A2 — the duplication, reproduced on
              // every reconnect.
              // Full-log replay has accumulated A1 before this cut and must
              // drop it. A server snapshot is already reduced *after* every
              // prior cut, so it contains only the current A2 surface; keep
              // that payload while the authoritative DB refresh restores the
              // sealed A1 + user rows this socket may have missed.
              if (!seededByServerSnapshot) {
                catchUpItems = Array.isArray(event.items)
                  ? event.items.filter(Boolean)
                  : []
                catchUpAssistantMessageId = (
                  typeof event.next_assistant_message_id === 'string'
                  && event.next_assistant_message_id
                ) || null
              }
              forceNewTextBlockRef.current = false
              // Dropping the replayed segment only reconstructs the transcript
              // if those DB rows are actually loaded, and this branch is exactly
              // the case where they may not be: a socket that died before the
              // cut arrived live means A1 was never promoted locally and Q2 was
              // never inserted, so discarding the replay here would erase A1
              // from view and leave Q2 sitting in the tray until turn end. The
              // cut cannot be applied on replay (promoting replayed items is
              // the duplication), so the DB is the only place both rows exist —
              // ask for it. One authoritative read at a known boundary; the
              // event log replays the cut once per connection, not on a timer.
              onNeedsRefreshRef.current?.({ force: true })
              catchUpRefreshRequested = true
            } else {
              streamTurnOwnerRef.current = newStreamTurnOwner()
              onSteeredIntoTurnRef.current?.({
                messages: Array.isArray(event.messages) ? event.messages : [],
                assistantMessageId: event.assistant_message_id || null,
                sealedItems: Array.isArray(event.sealed_items)
                  ? event.sealed_items.filter(Boolean)
                  : null,
                nextAssistantMessageId: event.next_assistant_message_id || null,
                items: Array.isArray(event.items)
                  ? event.items.filter(Boolean)
                  : [],
                pendingRevision: event.pending_revision,
              })
              // The callback seals A1 synchronously. Re-base the hook onto the
              // server's A2 snapshot before any later deltas are reduced.
              setStreamAssistantMessageId(
                event.next_assistant_message_id || null,
              )
              setStreamItems(
                Array.isArray(event.items) ? event.items.filter(Boolean) : [],
              )
            }
          } else if (event.type === 'steer_delivery_failed') {
            // Admission succeeded, but the provider control channel never
            // settled it. The rows are still durable in pending_messages; the
            // caller releases their temporary hidden reservation and fetches
            // the authoritative queue.
            onSteerDeliveryFailedRef.current?.({
              consumePendingCids: Array.isArray(event.consume_pending_cids)
                ? event.consume_pending_cids
                : [],
            })
          } else if (event.type === 'done') {
            commitCatchUp()
            clearKeptSocketDeadman()
            await finishTextReveal()
            if (!isCurrent()) return
            // Null the controller so visibility/online handlers know the
            // connection is closed and can trigger a reconnect if the user
            // backgrounds and returns.  Without this, abortRef stays
            // non-null after a normal stream completion and the onVisible
            // guard (!abortRef.current) prevents reconnection.
            abortRef.current = null
            // Close the just-sent race window — the stream completed
            // normally, so any subsequent 204 genuinely means the chat
            // is finished (and should trigger a DB refresh) rather than
            // a POST→GET race needing a retry.
            justSentAtRef.current = 0
            const continues = queuedContinuationRef.current
            const promotedTs = queuedContinuationTsRef.current
            wantsReconnectRef.current = !!continues
            const promotedMessage = queuedContinuationMessageRef.current
            queuedContinuationRef.current = false
            queuedContinuationTsRef.current = null
            queuedContinuationMessageRef.current = null
            setConnectionError(null)
            retryCount.current = 0
            // The turn is done — its answers are durable in the promoted
            // message now, so drop the reconnect-survival cache before the
            // next turn (a queued continuation streams on the same hook and
            // must not inherit a stale answer for a re-used question key).
            answerReceiptsByQuestionKeyRef.current.clear()
            clearQuestionResponseTracking()
            // Promote before flipping `isStreaming` false. The reveal drain,
            // `commitCatchUp()`, and setStreamItems keep latestItemsRef
            // synchronous, so the old rAF delay was unnecessary and created a
            // visible terminal flash: React could paint the stream shutdown
            // before ChatView copied streamItems into the final assistant row.
            // `run_ended_ts`: when the turn's run ended, for the promoted
            // reply's footer (chat detail reads carry the same time).
            onStreamEndRef.current?.({ continues, promotedTs, promotedMessage, runEndedTs: event.run_ended_ts })
            setIsStreaming(false)
            if (continues) {
              scheduleReconnect(() => connectRef.current?.(true), 150)
            }
            return
          } else if (import.meta.env.DEV) {
            // Surface event types the dispatch chain doesn't handle
            // so a new SDK-runner event doesn't get silently dropped
            // during development. Prod stays silent.
            console.debug(
              'useStreamConnection: unknown event type', event.type, event,
            )
          }
        }
      }

      // Stream closed without done event.
      if (abortRef.current !== controller) return
      abortRef.current = null
      flushBuffer()
      if (!wantsReconnectRef.current) {
        // EOF without an explicit done is still terminal here. Promote and
        // clear running state in the same batch so the final live row does not
        // briefly collapse into the generic thinking dots.
        onStreamEndRef.current?.()
        setIsStreaming(false)
        return
      }

      // A bare EOF is not a terminal chat event. Mobile PWAs can see
      // this when the OS freezes or drops the SSE fetch in the
      // background, including before the first event arrives. Keep the
      // turn live so the foreground handler can reattach and replay
      // catch-up instead of hiding the in-progress assistant message.
      setIsStreaming(true)
      if (document.visibilityState === 'visible') {
        setConnectionError('retrying')
        scheduleReconnect(() => connectRef.current?.(true), 300)
      }
    } catch (err) {
      // An abort means this connection was REPLACED (wake handler, Stop,
      // fresh send); the successor connection owns what happens next.
      if (err.name === 'AbortError' || !isCurrent()) return
      abortRef.current = null
      void verifyConnectivity()
      flushBuffer()
      setIsStreaming(false)
      // Retry with exponential backoff.
      // IMPORTANT: reconnect with resetState=true so catch-up rebuilds into an
      // off-screen buffer. Without this, replay would append from the start on
      // top of existing streamItems, duplicating the initial response.
      if (retryCount.current >= 3) {
        setConnectionError('disconnected')
        // Null the stale controller so visibility/online handlers can
        // trigger reconnection after retries exhaust.
        abortRef.current = null
        // Restore the last-good snapshot so promoteStreamToMessages has
        // something to promote. Every reconnect attempt called
        // connectToStream(resetState=true) which wiped latestItemsRef;
        // if no events arrived on any attempt, latestItemsRef is empty
        // and promoteStreamToMessages's early-return (items.length === 0)
        // would silently discard the user's partial response. Restoring
        // from lastGoodItemsRef here lets the caller promote and display
        // whatever the stream produced before the connection collapsed.
        // On a successful reconnect latestItemsRef is non-empty from the
        // committed catch-up, so this no-ops there.
        if (lastGoodItemsRef.current.length > 0 && latestItemsRef.current.length === 0) {
          const saved = lastGoodItemsRef.current
          latestItemsRef.current = saved
          _setStreamItems(saved)
        }
        // Retries are exhausted for THIS browser connection, not necessarily
        // for the backend turn. Preserve any last-good partial through the
        // explicitly non-terminal callback, then force an authoritative DB
        // refresh. A connection failure must never masquerade as a run-end:
        // doing so briefly retired run-owned UI (including the active goal)
        // before the refresh restored `running` from the server.
        requestAnimationFrame(() => {
          onConnectionLostRef.current?.()
          refreshThenSettleCatchUp({ force: true })
        })
      } else {
        setConnectionError('retrying')
        const delay = Math.pow(2, retryCount.current) * 1000
        retryCount.current++
        scheduleReconnect(() => connectRef.current?.(true), delay)
      }
    }
  }, [
    armQuestionResponse,
    clearQuestionResponseTracking,
    clearSharedStreamSnapshot,
    commitRenderableStreamItems,
    disconnect,
    finishTextReveal,
    flushBuffer,
    patchQuestionAnswers,
    setStreamAssistantMessageId,
    setStreamItems,
    startDraining,
  ])

  // Keep ref in sync so retry timeouts call the latest version.
  connectRef.current = connectToStream

  // A retry cap only bounds one unavailable server generation. When the
  // connectivity owner observes recovery after a restart, reopen any stream
  // this pane still owns even if it had reached the terminal "disconnected"
  // latch. This is deliberately a subscription to the shared store rather
  // than another browser online listener or a local polling loop.
  const recoveryReconnectRef = useRef(() => {})
  recoveryReconnectRef.current = () => {
    if (!transportActiveRef.current) return
    retryCount.current = 0
    if (!wantsReconnectRef.current) return
    setConnectionError(null)
    // Reachability recovery can coincide with the visibility handler that
    // already owns an in-flight reattach. It is not stream-settlement evidence,
    // so leave that note to the replacement catch-up/done/error paths.
    setIsStreaming(true)
    // Recovery is reachability evidence, not proof that every socket is stale.
    // The successful GET can itself publish it. Keep that attachment and use
    // the existing read deadline to detect an older silently dead socket.
    if (abortRef.current && !connectionStaleRef.current) {
      armKeptSocketDeadman(abortRef.current, lastReadAtRef.current)
    }
    connectRef.current?.(true)
  }
  useEffect(() => {
    let observedRecoveryGeneration = getRecoverySnapshot()
    return subscribeRecovery(() => {
      const generation = getRecoverySnapshot()
      if (generation === observedRecoveryGeneration) return
      observedRecoveryGeneration = generation
      recoveryReconnectRef.current()
    })
  }, [])

  const retry = useCallback(() => {
    retryCount.current = 0
    setConnectionError(null)
    setIsStreaming(true)
    wantsReconnectRef.current = true
    // Explicit Retry replaces the transport; ordinary attachment requests share it.
    disconnect()
    connectRef.current?.(true)
  }, [disconnect])

  // An accepted answer started a new turn: its stream starts from nothing.
  const resetForStartedTurn = useCallback(() => {
    streamTurnOwnerRef.current = newStreamTurnOwner()
    wantsReconnectRef.current = true
    justSentAtRef.current = Date.now()
    clearSharedStreamSnapshot()
    lastGoodItemsRef.current = []
    setStreamItems([])
    setStreamAssistantMessageId(null)
    textBufferRef.current = ''
    textBufferItemIdRef.current = null
    forceNewTextBlockRef.current = false
    setIsStreaming(true)
    setConnectionError(null)
  }, [clearSharedStreamSnapshot, setStreamAssistantMessageId, setStreamItems])

  // Owner answers sent through their own endpoint (OwnerRequestsPanel) that
  // started a turn attach to it as a recovered card answer's send does.
  // `responseKey` names that answer: the started turn's first renderable
  // activity publishes it through onQuestionResponseStart, as a card answer's
  // does. The turn starts from nothing, so its baseline is the empty surface.
  const attachStartedTurn = useCallback(({ responseKey = null } = {}) => {
    resetForStartedTurn()
    disconnect()
    if (responseKey) armQuestionResponse(responseKey, [])
    connectRef.current?.(true)
  }, [armQuestionResponse, disconnect, resetForStartedTurn])

  const sendMessage = useCallback(async (
    text,
    attachments,
    {
      hidden = false,
      queueOnly = false,
      deferDelivery = false,
      stagedFiles,
      forceSteer = false,
      directSteer = false,
      cid = undefined,
      together = false,
      consumePendingCids = undefined,
      steeredMessages = undefined,
      answers = undefined,
      question_id = undefined,
      selected_options = undefined,
      continuation = undefined,
      resumeRunId = undefined,
      allowLowStorage = false,
      resumeGoalId = undefined,
      resumeGoalRevision = undefined,
    } = {},
  ) => {
    const requestOwner = {
      chatId: chatIdRef.current,
      generation: connectionGenerationRef.current,
    }
    const ownsPresentation = () => streamCatchUpOwnerMatches(requestOwner, {
      chatId: chatIdRef.current,
      generation: connectionGenerationRef.current,
    })
    activeStreamChatIdRef.current = requestOwner.chatId
    // Answer submissions usually ride the EXISTING turn: the runner is
    // paused on the AskUserQuestion future and resumes in place. Wiping
    // streamItems before the POST would erase the question card the user just
    // answered. If the backend reports `started` instead, it recovered a
    // restarted question as a fresh hidden continuation and we reset below.
    const isAnswerSubmission = !!answers
    // Resume and an empty Send of the held queue start a turn only if the
    // server accepts one (it may queue them behind other work instead), so
    // the stream is reset on acceptance, not before the POST.
    const startsOnAcceptance = continuation === 'manual' || continuation === 'queue'
    // force_steer and direct_steer inject into the LIVE turn — neither starts
    // a new turn on the expected path.
    // The fresh-send reset below (setStreamItems([]) + setIsStreaming +
    // wantsReconnect) is for STARTING a turn: wiping streamItems here would
    // discard the pre-steer assistant text the live SSE has already
    // accumulated, and onSteeredIntoTurn's promoteStreamToMessages reads
    // exactly that (latestItemsRef) to seal it as its own message — clearing
    // it first means the pre-steer text is lost and the steered row stacks on
    // an empty assistant block. The backend returns {status:"steered"} and
    // the existing SSE keeps streaming the post-steer continuation inline, so
    // there is no reconnect/replay to set up either. Skip the reset; the live
    // stream stays attached and the steered message renders inline.

    // Only a fresh send from an idle view arms the stream before its POST.
    const armsStream = !queueOnly && !isAnswerSubmission && !startsOnAcceptance && !forceSteer && !directSteer

    let responseData = null
    let outboxCid = null
    let outboxRetained = false
    let releaseDispatchHold = () => {}
    try {
      const body = { content: text }
      if (hidden) body.hidden = true
      if (cid) body.cid = cid
      if (together) body.together = true
      if (forceSteer) body.force_steer = true
      if (directSteer) body.direct_steer = true
      if (consumePendingCids && consumePendingCids.length > 0) {
        body.consume_pending_cids = consumePendingCids
      }
      if (forceSteer && Array.isArray(steeredMessages) && steeredMessages.length > 0) {
        body.steered_messages = steeredMessages
      }
      // AskUserQuestion answers are carried with the hidden submission. The
      // backend either resolves the live future or persists the answer with a
      // recovered hidden continuation.
      if (answers) body.answers = answers
      if (question_id) body.question_id = question_id
      if (selected_options && Object.keys(selected_options).length) body.selected_options = selected_options
      if (continuation) body.continuation = continuation
      if (resumeRunId) body.resume_run_id = resumeRunId
      if (allowLowStorage) body.allow_low_storage = true
      if (resumeGoalId != null) body.resume_goal_id = resumeGoalId
      if (resumeGoalRevision != null) body.resume_goal_revision = resumeGoalRevision
      if (attachments && attachments.length > 0) {
        body.attachments = attachments
      }
      try { body.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone } catch {}
      // Viewport height: prefer the CURRENT visual viewport so the
      // agent's screenshots match the partner's framing right now.
      // Fall back to the max-ever-observed only when current looks
      // keyboard-poisoned (significantly smaller than max — a soft
      // keyboard subtracts ~250-300px on phones, so a >100px gap is
      // the heuristic). Pure max-tracking was wrong: if the user
      // opens the chat with the URL bar collapsed (taller viewport)
      // then re-shows it, the stale max yielded a too-tall screenshot.
      // Pure current was also wrong: POSTs that land before the
      // keyboard fully dismisses get the shrunken height. The blend
      // gets the right value in both cases.
      const cur = (typeof window.visualViewport !== 'undefined' && window.visualViewport)
        ? window.visualViewport.height
        : window.innerHeight
      const maxH = maxInnerHeightRef.current || 0
      const keyboardLikely = maxH > 0 && cur < maxH - 100
      body.viewport = agentViewport(window, keyboardLikely ? maxH : cur)
      // Persist ordinary sends and answers before transport begins. Replays use
      // this same cid, so an acknowledgement lost to sleep/restart is harmless:
      // the backend returns its idempotent duplicate result instead of starting
      // another turn. Steers target one live turn and are never replayable.
      outboxCid = (cid && !forceSteer && !directSteer) ? cid : null
      const deferToOutbox = deferDelivery || stagedFiles?.length > 0 || !getDeliveryReadySnapshot()
      // This send will POST its own intent, so own the cid BEFORE it becomes
      // visible in the outbox. Otherwise the shell drain can list it between
      // enqueue and our claim and dispatch the same cid alongside us. A
      // deferred send hands the intent to that drain instead, so holds nothing.
      if (outboxCid && !deferToOutbox) releaseDispatchHold = holdInteractiveDispatch(outboxCid)
      if (outboxCid) {
        outboxRetained = await enqueueIntent({
          chatId: requestOwner.chatId,
          cid: outboxCid,
          type: answers ? 'answer' : 'message',
          body,
          files: stagedFiles,
          principalKey: outboxPrincipalKey(getToken()),
          locallyQueued: deferToOutbox,
        })
      }
      // Saving an intent and accepting a turn are distinct transitions. During
      // a known interruption, leave presentation with the local queue/card.
      // No POST, stream reset, or optimistic run belongs to that transition.
      if (deferToOutbox || !getDeliveryReadySnapshot()) {
        // Readiness may have dropped since deferToOutbox was read: hand the
        // intent to the drain before it is announced as locally queued.
        releaseDispatchHold()
        if (outboxRetained) {
          if (together) togetherPicks.set(requestOwner.chatId, false)
          await markIntentLocallyQueued(outboxCid, { chatId: requestOwner.chatId, principalKey: outboxPrincipalKey(getToken()) })
          return { status: 'locally_queued', cid: outboxCid }
        }
        throw new Error('Möbius is unavailable and this device could not save the message. Your draft is unchanged.')
      }
      if (armsStream) {
        streamTurnOwnerRef.current = newStreamTurnOwner()
        wantsReconnectRef.current = true
        clearQuestionResponseTracking()
        justSentAtRef.current = Date.now()
        clearSharedStreamSnapshot()
        lastGoodItemsRef.current = []
        setStreamItems([])
        setStreamAssistantMessageId(null)
        textBufferRef.current = ''
        textBufferItemIdRef.current = null
        setIsStreaming(true)
        setConnectionError(null)
      }
      // Time-box the send POST. It normally returns 202 immediately (the turn
      // runs as a background task), so a hang means a dead socket (mobile
      // sleep, lost network) or a wedged backend — without this the await
      // never settles, leaving the composer optimistically locked in Stop mode
      // forever (its catch below resets streaming state on the abort). No
      // in-flight guard needed here: doSend already gates re-entry.
      let res
      const sendOnce = async () => {
        // Ambiguity recovery may prove reachable but still not ready. It may
        // retry this exact cid only after the same delivery gate reopens.
        if (!getDeliveryReadySnapshot()) {
          throw new ChatTransportError(new Error('Möbius is not ready to receive messages.'))
        }
        let dispatchBody = body
        if (outboxRetained) {
          const claimed = await claimIntentDispatch(outboxCid, {
            chatId: requestOwner.chatId, principalKey: outboxPrincipalKey(getToken()),
          })
          if (claimed.status === 'absent' || claimed.status === 'retired') {
            const settled = new Error('The local intent was already settled.')
            settled.code = 'OUTBOX_SETTLED'
            throw settled
          }
          if (claimed.status !== 'claimed') throw new Error('Could not confirm this device’s queued message for delivery.')
          dispatchBody = claimed.record.body
        }
        // Each ambiguity retry needs a fresh controller. Reusing the aborted
        // first attempt's signal would make the idempotent replay fail before
        // it reached the server.
        const sendCtrl = new AbortController()
        const sendTimer = setTimeout(() => sendCtrl.abort(), SEND_POST_TIMEOUT_MS)
        try {
          return await fetch(
            apiUrl(`/api/chats/${encodeURIComponent(String(requestOwner.chatId))}/messages`),
            {
              method: 'POST',
              headers: getAuthHeaders({ 'Content-Type': 'application/json' }),
              body: JSON.stringify(dispatchBody),
              signal: sendCtrl.signal,
            },
          )
        } catch (error) {
          if (error?.name === 'AbortError') throw error
          throw new ChatTransportError(error)
        } finally {
          clearTimeout(sendTimer)
        }
      }
      res = await sendWithAmbiguityRecovery({
        send: sendOnce,
        verifyReachability: verifyConnectivity,
        reportReachable: reportNetworkReachable,
        isAmbiguousError: error => (
          error?.name === 'ChatTransportError'
          || error?.name === 'AbortError'
        ),
      })
      if (!res.ok) {
        const replayOutcome = classifyReplayOutcome({ ok: false, status: res.status })
        // An authoritative client rejection means the interactive path will
        // restore the draft; silently sending it later would be wrong. Keep
        // only transport/server/rate and auth outcomes for a later replay.
        if (outboxCid && replayOutcome !== 'retry' && replayOutcome !== 'auth') {
          outboxRetained = await retireInteractiveIntent({
            cid: outboxCid,
            chatId: requestOwner.chatId,
            outcome: replayOutcome,
            outboxRetained,
          })
        }
        throw await chatHttpError(res)
      }
      const data = await res.json()
      responseData = data
      if (together) togetherPicks.set(requestOwner.chatId, false)
      if (!hidden && !forceSteer && !answers && !selected_options
        && continuation !== 'manual' && continuation !== 'queue'
        && (data.status === 'started' || data.started === true)) {
        onOwnerSendAcceptedRef.current?.()
      }
      // Any parsed 2xx response is authoritative acceptance (including
      // duplicate/queued/answer-delivered). A lost response instead leaves the
      // record in place for the shell-wide reconnect drain.
      if (outboxCid) {
        outboxRetained = await retireInteractiveIntent({
          cid: outboxCid,
          chatId: requestOwner.chatId,
          outcome: 'delivered',
          outboxRetained,
        })
      }
      // Acceptance still retires the original chat's durable intent, but an
      // acknowledgement cannot attach or alter a replacement view/connection.
      if (!ownsPresentation()) return data
      // Trust the backend's actual status, not the frontend's queueOnly
      // hint. The frontend's `sending` flag can be stale (turn finished
      // between the doSend check and the POST landing), so a request
      // sent with queueOnly:true can come back as "started". Always
      // connect to the stream when the backend says it started.
      // A saved close option records an answer without creating any agent
      // activity. Preserve the existing stream and transcript ownership even
      // when the card's original publisher is still finishing its turn.
      if (data.answer_turn === 'none') return data
      const waitsInQueue = data.status === 'queued' && !data.started
      if (waitsInQueue && !armsStream) return data
      if (data.status === 'steered') return data
      if (data.status === 'not_steered') return data
      if (data.status === 'duplicate' || waitsInQueue) {
        // This POST started no turn: the original committed but its
        // acknowledgement was lost, or a send from an idle view went into the
        // queue (behind a provider-limit pause, say). If another turn is
        // active, preserve (or restore) its stream; otherwise undo the
        // optimistic stream state armed above and let ChatView reconcile the
        // durable row.
        const running = data.running === true
        wantsReconnectRef.current = running
        setIsStreaming(running)
        if (running && !queueOnly) connectRef.current?.(true)
        return data
      }
      // AskUserQuestion answer was delivered in-process to the parked
      // future — the runner resumes the EXISTING turn with the answer.
      // The response also declares `answer_turn: "same"`; ChatView consumes
      // that semantic field for row ownership instead of inferring it from
      // this transport/status branch.
      // No new stream connection needed; the existing SSE keeps
      // streaming whatever the runner emits next. Returning here
      // prevents a redundant reconnect that would close the live
      // stream and replay the full catch-up burst.
      if (data.status === 'answer_delivered') {
        // A cold entry on a parked question intentionally skips replaying the
        // settled pre-question event log. The answer releases that barrier, so
        // attach now before the runner can publish its continuation. Existing
        // live viewers retain their socket and avoid a redundant full replay.
        if (!isStreamingRef.current) {
          wantsReconnectRef.current = true
          connectRef.current?.(true)
        }
        return data
      }
      // A recovered AskUserQuestion answer (the process restarted after
      // persisting the question block) starts a fresh hidden continuation.
      // Its response declares `answer_turn: "new"` for ChatView's bridge
      // decision; status still owns the transport reconnect below.
      // That is a NEW stream, unlike the in-process answer_delivered path
      // above, so initialize the same reconnect state a visible fresh send
      // would use.
      if (isAnswerSubmission && data.status === 'started') resetForStartedTurn()
      // Resume acknowledges an existing interrupted turn, not a new message.
      // Retain its visible answer until the successor catch-up can replace it.
      if (startsOnAcceptance && data.status === 'started') {
        wantsReconnectRef.current = true
        justSentAtRef.current = Date.now()
        setIsStreaming(true)
        setConnectionError(null)
      }
      // Started: ensure streaming state is set even if the caller
      // passed queueOnly:true expecting it would be queued.
      if (
        queueOnly
        || data.status === 'queued'
        || (directSteer && data.status === 'started')
      ) {
        streamTurnOwnerRef.current = newStreamTurnOwner()
        wantsReconnectRef.current = true
        justSentAtRef.current = Date.now()
        clearSharedStreamSnapshot()
        lastGoodItemsRef.current = []
        setStreamItems([])
        setStreamAssistantMessageId(null)
        textBufferRef.current = ''
        textBufferItemIdRef.current = null
        forceNewTextBlockRef.current = false
        setIsStreaming(true)
        setConnectionError(null)
      }
    } catch (err) {
      // A failed or ambiguous POST leaves the record for the shell drain; release
      // ownership before markIntentLocallyQueued asks that drain to take it.
      releaseDispatchHold()
      if (err?.code === 'OUTBOX_SETTLED') {
        // A concurrent local cancellation or another tab's receipt owns this
        // cid now. Neither absence nor retirement authorizes another POST.
        if (!queueOnly && !isAnswerSubmission && !startsOnAcceptance) {
          wantsReconnectRef.current = false
          setIsStreaming(false)
        }
        return { status: 'locally_settled', cid: outboxCid }
      }
      if (outboxRetained && err && typeof err === 'object') {
        // ChatView owns the copy and draft rollback; this transport fact keeps
        // that copy honest when IndexedDB was unavailable or quota-blocked.
        await markIntentLocallyQueued(outboxCid, { chatId: requestOwner.chatId, principalKey: outboxPrincipalKey(getToken()) })
        err.outboxRetained = true
        // Recheck service readiness once after interactive failure. The drain
        // itself never manufactures a readiness edge from its own retry.
        if (Number(err.status) >= 500) void verifyConnectivity()
      }
      // Reset streaming state on POST failure. The earlier
      // `if (!queueOnly)` guard left the UI stuck on "thinking" dots
      // when a queueOnly send raced the server's `status: 'started'`
      // branch and then the POST itself failed mid-flight.
      //
      // EXCEPT requests that inject into an existing turn. force_steer,
      // direct_steer, Resume, and AskUserQuestion answers do not start the live turn
      // they target, so their POST failures must not tear down that turn's
      // stream. The caller keeps the queued/direct-steer fallback or retryable
      // question intact while the existing connection remains authoritative.
      if (ownsPresentation() && !forceSteer && !directSteer && !isAnswerSubmission && !startsOnAcceptance) {
        wantsReconnectRef.current = false
        setIsStreaming(false)
      }
      throw err
    } finally {
      releaseDispatchHold()
    }

    // No delay needed: chats_stream.py's POST handler calls
    // create_broadcast(chat_id) synchronously BEFORE returning 202,
    // so by the time this code resumes after `await apiFetch(...)`
    // the broadcast is registered. The GET /stream we're about to
    // make can find it. (The previous 50ms wait was a patch around
    // a misdiagnosed race; verified deterministic by inspecting
    // backend/app/routes/chats_stream.py:121-131.)
    if (ownsPresentation()) {
      // A newly accepted turn may have a different broadcast. Unlike a wake,
      // this is an explicit replacement boundary, not an attachment nudge.
      disconnect()
      connectRef.current?.(true)
    }
    return responseData || { status: 'started' }
  }, [
    clearQuestionResponseTracking,
    clearSharedStreamSnapshot,
    disconnect,
    resetForStartedTurn,
    setStreamAssistantMessageId,
    setStreamItems,
  ])

  // Reconnect on visibility change or network recovery, but ONLY
  // when we believe a stream is active (isStreamingRef). Idle chats
  // are left alone — no pointless 204 + DB refetch on every tab
  // switch.
  //
  // Two cases on wake while streaming:
  // (a) Connection cleanly closed while backgrounded (abortRef is
  //     null, isStreaming still true) → reconnect with reset.
  // (b) Connection died silently — TCP dropped during sleep, no
  //     error event fired, abortRef still non-null. We abort stale
  //     controllers and reconnect; the catch-up burst replays
  //     everything the client missed. A controller is stale only when
  //     it is no longer demonstrably healthy: server keepalive comments
  //     arrive every 30s, so a read inside 70s after a short hide means
  //     the existing socket is still alive and should not be replaced.
  //
  // Without this, the UI shows frozen "thinking" dots forever
  // after screen-lock during streaming.
  useEffect(() => {
    function shouldKeepActiveConnection(now, hiddenDuration) {
      return abortRef.current
        && hiddenDuration !== null
        && hiddenDuration < QUICK_WAKE_HIDDEN_MS
        && lastReadAtRef.current > 0
        && now - lastReadAtRef.current < FRESH_SSE_READ_MS
    }

    function keepActiveConnectionWithDeadman() {
      connectionStaleRef.current = false
      armKeptSocketDeadman(abortRef.current, lastReadAtRef.current)
    }

    function onVisible() {
      const now = Date.now()
      if (document.visibilityState === 'hidden') {
        // visibilitychange is the last reliable lifecycle signal before a
        // mobile browser freezes or discards the page.
        persistLatestStreamSnapshot()
        connectionStaleRef.current = true
        hiddenAtRef.current = now
        lastHiddenDurationRef.current = null
        lastWakeAtRef.current = 0
        return
      }
      if (document.visibilityState !== 'visible') return
      if (!wantsReconnectRef.current && !isStreamingRef.current) return
      const hiddenDuration = hiddenAtRef.current
        ? Math.max(0, now - hiddenAtRef.current)
        : null
      hiddenAtRef.current = 0
      lastHiddenDurationRef.current = hiddenDuration
      lastWakeAtRef.current = now
      if (shouldKeepActiveConnection(now, hiddenDuration)) {
        keepActiveConnectionWithDeadman()
        return
      }
      connectRef.current?.(true)
    }

    function onOnline() {
      if (!wantsReconnectRef.current && !isStreamingRef.current && !connectionErrorRef.current) return
      const now = Date.now()
      const hiddenDuration = document.visibilityState === 'hidden'
        ? (hiddenAtRef.current ? Math.max(0, now - hiddenAtRef.current) : null)
        : (lastWakeAtRef.current && now - lastWakeAtRef.current < QUICK_WAKE_HIDDEN_MS
            ? lastHiddenDurationRef.current
            : null)
      if (shouldKeepActiveConnection(now, hiddenDuration)) {
        keepActiveConnectionWithDeadman()
        return
      }
      connectRef.current?.(true)
    }

    const onOffline = () => { connectionStaleRef.current = true }
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('online', onOnline)
    window.addEventListener('offline', onOffline)

    return () => {
      document.removeEventListener('visibilitychange', onVisible)
      window.removeEventListener('online', onOnline)
      window.removeEventListener('offline', onOffline)
    }
  }, [persistLatestStreamSnapshot])

  const resetStreamFrame = useCallback(() => {
    streamTurnOwnerRef.current = newStreamTurnOwner()
    // Semantic boundary: ChatView just copied the stream into `messages`
    // or retired the turn. Do not keep the last-good fallback alive, or a
    // later reconnect can restore already-promoted assistant text below a
    // fast-forwarded queued message.
    lastGoodItemsRef.current = []
    setStreamItems([])
    setStreamAssistantMessageId(null)
    textBufferRef.current = ''
    textBufferItemIdRef.current = null
    forceNewTextBlockRef.current = false
  }, [setStreamAssistantMessageId, setStreamItems])

  // Exposed so ChatView's promoteStreamToMessages can wipe the live
  // streamItems right after copying them into `messages`. Without this,
  // the conditional `<li>` rendering `streamItems` (gated on `sending`,
  // which stays true through a queued continuation) double-renders the
  // just-promoted content for ~150ms until reconnect calls
  // setStreamItems([]) — the user sees a duplicate of the assistant
  // message that flashes and disappears.
  const clearStreamItems = useCallback(() => {
    clearSharedStreamSnapshot()
    frameAuthoritativeRef.current = transportActiveRef.current
    resetStreamFrame()
  }, [clearSharedStreamSnapshot, resetStreamFrame])

  // Retire a frame ChatView proved stale from this owner's frame alone (a
  // restored prefix lacking the durable question). That proof speaks for the
  // shared cache only while this frame is the one the cache mirrors. A newly
  // painted twin still shows the frame it parked with, older than the frame
  // its predecessor just handed off, so it retires locally: no eviction, and
  // no write authority until its own catch-up.
  const retireStaleStreamFrame = useCallback(() => {
    if (frameAuthoritativeRef.current) {
      clearStreamItems()
      return
    }
    resetStreamFrame()
  }, [clearStreamItems, resetStreamFrame])

  return {
    streamItems,
    latestItemsRef,
    streamAssistantMessageId,
    latestAssistantMessageIdRef,
    streamTurnOwnerRef,
    isStreaming,
    isStreamingRef,
    connectionError,
    catchUpCommitSeq,
    sendMessage,
    connectToStream,
    retry,
    disconnect,
    clearStreamItems,
    retireStoppedStreamSnapshot,
    retireStaleStreamFrame,
    patchQuestionAnswers,
    attachStartedTurn,
    lastReadAtRef,
  }
}
