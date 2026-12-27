import { deferredFileMetadata } from '../chatAttachmentPayload.js'
import { useState, useRef, useCallback, useLayoutEffect } from 'react'
import { listIntents, outboxUploadedAttachments, retireIntent, subscribeOutboxChanges } from '../chatOutbox.js'
import { cidOf } from '../messageIdentity.js'

/**
 * Owns the per-chat pending-message projection and its UI mutations. Server
 * acceptance belongs to the chat queue; unsent intent and recoverable
 * rejection belong to chatOutbox. Encapsulates the setState/ref-mirror dance
 * that previously lived inline in ChatView.jsx at several call sites,
 * the natural drift between which is the bug class this hook exists
 * to prevent.
 *
 * @template {object} PendingMsg
 *
 * Pending message shape (persisted to the server as
 * {role, content, ts, cid, attachments?}):
 *   - role:        always 'user'
 *   - content:     string
 *   - cid:         string — the STABLE identity, minted once at compose
 *                  time (or `legacy-<ts>` for a pre-cid row). Never
 *                  changes across the optimistic→confirm display-ts
 *                  update, so QueuedMessages keeps the row's expanded
 *                  state instead of remounting under a new key. React
 *                  key, DOM pin target, queue cancel key, steer selection.
 *   - ts:          number (epoch ms) — DISPLAY/ORDERING metadata only.
 *                  Optimistic Date.now() until the POST acks, then the
 *                  server's canonical ts. Identity does NOT ride on it.
 *   - queued:      true (marker)
 *   - serverTs:    boolean — true once the server has confirmed the row
 *                  (a confirmQueued ack or a hydrate). An optimistic add
 *                  starts false. ChatView may show steer immediately, but it
 *                  waits for confirmation before force-steering the row.
 *   - position?:   number (server-assigned)
 *   - attachments?: array
 *
 * Critical contract: pendingMessagesRef.current MUST update
 * SYNCHRONOUSLY on every mutation: doSend and the natural onStreamEnd
 * handler read it in the same task as a mutation.
 *
 * Reconcile contract: hydrate() is a MERGE, not a wholesale replace.
 * It must never drop an optimistic-only entry whose own persistence
 * POST has not yet committed — that write is racing the reconcile
 * read, so the server simply hasn't seen the entry yet, and dropping
 * it is the persist-but-vanish clobber race. Each optimistic entry is
 * tracked in-flight (inFlightCidsRef) from its add() until its
 * round-trip resolves (confirm, cancel, promote, or clear); hydrate
 * preserves an in-flight entry the server list omits. Durable locally queued
 * intents survive even after a failed POST finishes. Delivery acknowledgement
 * ends replay, while an exact pending/transcript cid owns presentation handoff. Identity matching is now BY
 * CID — the server row carries the same cid the client minted, so
 * hydrate reconciles directly with no content-heuristic guessing.
 *
 * Ordering contract: the server advances `pending_revision` with every queue
 * write and sends it with every queue list and acknowledgement. The hook keeps
 * the newest revision it has seen, from a list or from a write it applied
 * (a confirmed queue write, a cancel, a steer cut, a promotion), and
 * hydrate() ignores a whole list read at an older revision: that list
 * predates a write this view already shows.
 *
 * The `setPendingMessages` setter is intentionally NOT exposed — the
 * named operations cover every call site and forcing them through the
 * API is the encapsulation.
 *
 * @returns {{
 *   pendingMessages: PendingMsg[],
 *   pendingMessagesRef: React.MutableRefObject<PendingMsg[]>,
 *   visiblePendingMessages: PendingMsg[],
 *   steerReservedMessages: PendingMsg[],
 *   getSteerCandidates: () => PendingMsg[],
 *   reserveForSteer: (cidList: string[]) => void,
 *   releaseSteerReservation: (cidList: string[]) => void,
 *   add: (msg: PendingMsg, opts?: {inFlight?: boolean}) => void,
 *   confirmQueued: (cid: string, patch?: {ts?: number, position?: number, serverMsg?: object, revision?: number}) => void,
 *   promoteByCid: (cid: string) => PendingMsg | null,
 *   promoteAll: (cid?: string, opts?: {revision?: number}) => PendingMsg | null,
 *   promoteManyByCid: (cidList: string[], opts?: {revision?: number}) => PendingMsg | null,
 *   cancelByCid: (cid: string, opts?: {revision?: number}) => void,
 *   completeByCid: (cidList: string[], opts?: {revision?: number}) => void,
 *   restoreByCid: (msg: PendingMsg, index: number) => void,
 *   hydrate: (serverList: Array<{ts: number, content: string, cid?: string, role?: string, attachments?: Array, position?: number}>, opts: {revision: number, preserveMissing?: boolean, completedCids?: string[]}) => void,
 *   hydrateFromTranscript: (serverList: object[], authoritativeMessages: object[], revision: number) => void,
 *   confirmedQueue: (cachedRevision?: number) => {pending_messages: PendingMsg[], pending_revision: number} | null,
 *   completeFromTranscript: (authoritativeMessages: object[]) => void,
 *   releaseHolds: () => void,
 *   markInFlight: (cid: string) => void,
 *   clearInFlight: (cid: string) => void,
 * }}
 */

// Mirrors the server: starting a message with positive owner proof releases
// the rows a Stop held, so they follow it (continuations.releases_holds). The
// server stamps that proof (`_owner_input_at`) on the owner's send; a row this
// device just typed is the owner's own send too. An app's, a guest's or an
// agent's row, or a hidden carrier, leaves them held.
function _releasesHolds(row, typedHere) {
  return !!row && !row.hidden && !row.held
    && row._initiated_by_app_id == null && row._browser_grant_id == null
    && (row._owner_input_at != null || typedHere)
}

// Owner rows a server transcript proves committed, including the queue rows a
// combined continuation consumed.
function _transcriptCompletedCids(authoritativeMessages) {
  return (authoritativeMessages || [])
    .filter(message => message?.role === 'user' && !message.optimistic)
    .flatMap(message => [cidOf(message), ...(message._consumed_cids || [])])
    .filter(Boolean)
}

function _fromServerList(serverList) {
  return (serverList || []).map(m => ({
    ...m,
    cid: cidOf(m),
    queued: true,
    serverTs: true,
  }))
}

// Combine a promoted group into the single provider-facing continuation row
// (mirrors backend _combine_pending_messages): single-newline join + first-
// occurrence attachment dedup, keeping the head row's identity/ts.
function _combinePromoted(promotedGroup) {
  const first = promotedGroup[0]
  const attachments = []
  const seenAttachments = new Set()
  for (const msg of promotedGroup) {
    for (const att of msg.attachments || []) {
      const key = JSON.stringify([
        att.name || att.filename || '',
        att.url || att.path || '',
        att.size || 0,
        att.mime_type || att.type || '',
      ])
      if (seenAttachments.has(key)) continue
      seenAttachments.add(key)
      attachments.push(att)
    }
  }
  const promoted = {
    ...first,
    content: promotedGroup.map(m => m.content || '').filter(Boolean).join('\n'),
    ts: first.ts,
  }
  if (attachments.length > 0) promoted.attachments = attachments
  else delete promoted.attachments
  return promoted
}

export default function usePendingQueue(initialServerList = [], {
  chatId, principalKey, initialRevision = 0,
} = {}) {
  const initialPending = _fromServerList(initialServerList)
  const [pendingMessages, setPendingMessages] = useState(initialPending)
  const pendingMessagesRef = useRef(initialPending)
  // The newest server queue revision this view has seen (ordering contract).
  const revisionRef = useRef(initialRevision)
  // Rows accepted for an explicit steer stay durably pending until the
  // provider publishes the transcript cut. They are no longer actionable
  // queue items during that window, though, so keep their presentation state
  // separate from the persisted queue. This prevents the tray from
  // disappearing for the request, reappearing for a deferred cut, then
  // disappearing again at the cut.
  const [steerReservedCids, setSteerReservedCids] = useState(() => new Set())
  const steerReservedCidsRef = useRef(steerReservedCids)
  // Cids of optimistic entries whose persistence POST is still in flight
  // (added locally, server ts not yet confirmed). hydrate() consults this so a
  // reconcile-fetch that lands while the POST is unresolved does NOT wipe the
  // entry: an optimistic-only message whose own POST hasn't committed must
  // survive a hydrate, because the server simply hasn't seen it yet — dropping
  // it is the reconcile-clobber race. `add({inFlight:true})` enters a cid here;
  // every path that resolves the optimistic round-trip — confirm, cancel,
  // promote, or a wholesale clear — removes it. An entry NOT in this set is
  // eligible for removal unless the durable outbox still owns its local queue
  // lifetime (a failed POST is not proof that the owner intent is gone).
  // This is orthogonal to identity — it guards the POST-vs-reconcile race, not the ts-swap.
  const inFlightCidsRef = useRef(new Set())
  // A failed POST does not end local ownership; nor does a delivered receipt
  // until the same cid is observed in authoritative queue/transcript state.
  const localMessageCidsRef = useRef(new Set())
  const intentDispositionsRef = useRef(new Map(initialPending.map(msg => [cidOf(msg), 'accepted'])))
  const acknowledgedQuestionIdsRef = useRef(new Set())
  // These observations fence only the initial asynchronous disk read; they
  // are discarded when that read settles, not accumulated for the whole chat.
  const initialReadPendingRef = useRef(false)
  const observedCidsRef = useRef(new Set(initialPending.map(cidOf)))
  const [localAnswerIntents, setLocalAnswerIntents] = useState([])
  const scopeRef = useRef({ chatId, principalKey })

  // Exact queue/transcript identities acknowledge the intent, not a render or
  // a successful fetch alone. One disposition map also fences local removal;
  // cancellation must never masquerade as proof of server acceptance.
  const acknowledgeServerIntent = useCallback(cid => {
    if (intentDispositionsRef.current.get(cid) !== 'completed') {
      intentDispositionsRef.current.set(cid, 'accepted')
    }
    if (pendingMessagesRef.current.some(row => cidOf(row) === cid && row.recoveryAvailable)) {
      void retireIntent(cid, { ...scopeRef.current, outcome: 'delivered' })
    }
  }, [])

  const observeRevision = useCallback((revision) => {
    if (Number.isSafeInteger(revision) && revision > revisionRef.current) {
      revisionRef.current = revision
    }
  }, [])

  const applySteerReservations = useCallback((updater) => {
    const next = typeof updater === 'function'
      ? updater(steerReservedCidsRef.current)
      : updater
    steerReservedCidsRef.current = next
    setSteerReservedCids(next)
  }, [])

  const reserveForSteer = useCallback((cidList) => {
    const cids = (cidList || []).filter(cid => cid != null)
    if (cids.length === 0) return
    applySteerReservations(prev => {
      const next = new Set(prev)
      for (const cid of cids) next.add(cid)
      return next
    })
  }, [applySteerReservations])

  const releaseSteerReservation = useCallback((cidList) => {
    const cids = (cidList || []).filter(cid => cid != null)
    if (cids.length === 0) return
    applySteerReservations(prev => {
      const next = new Set(prev)
      for (const cid of cids) next.delete(cid)
      return next
    })
  }, [applySteerReservations])

  // Recovery copies stay readable in the tray but are not pending server work.
  // Optimistic queued rows remain candidates; dispatch separately awaits proof.
  const getSteerCandidates = useCallback(
    () => pendingMessagesRef.current.filter(
      msg => !msg.hidden && !msg.recoveryAvailable && !steerReservedCidsRef.current.has(cidOf(msg)),
    ),
    [],
  )
  const visiblePendingMessages = pendingMessages.filter(
    msg => !msg.hidden && !steerReservedCids.has(cidOf(msg)),
  )
  // A reserved steer is no longer an actionable queue item, but it is still
  // owner-authored content and must never disappear while the provider control
  // call settles. ChatView renders these rows immediately after the active
  // assistant surface, then the authoritative cut moves them into history.
  const steerReservedMessages = pendingMessages.filter(
    msg => !msg.hidden && steerReservedCids.has(cidOf(msg)),
  )

  // Internal helper: synchronously update both the ref and React state. Every
  // public operation funnels through this so the "ref updates before render"
  // contract holds in one place.
  const apply = useCallback((updater) => {
    const next = typeof updater === 'function'
      ? updater(pendingMessagesRef.current)
      : updater
    pendingMessagesRef.current = next
    setPendingMessages(next)
  }, [])

  // add(msg, {inFlight}) — inFlight guards ONLY an optimistic entry whose POST
  // is racing the reconcile read. The optimistic queue path passes
  // inFlight:true; the fresh-send-becomes-queued path (already server-
  // confirmed) passes inFlight:false so a later hydrate that legitimately drops
  // the row (the server cleared the queue) cannot resurrect a phantom.
  const add = useCallback((msg, { inFlight = false } = {}) => {
    const cid = cidOf(msg)
    if (intentDispositionsRef.current.get(cid) === 'completed') return
    if (inFlight && cid != null) inFlightCidsRef.current.add(cid)
    apply(prev => {
      const existing = prev.find(m => cidOf(m) === cid)
      const next = {
        ...existing,
        ...msg,
        cid: cid ?? msg.cid,
        position: msg.position ?? prev.length + 1,
        // serverTs marks an entry whose ts is the SERVER's, not an optimistic
        // Date.now(). An optimistic add starts unconfirmed; confirmQueued flips
        // it once the POST acks. The steer action reads this after awaiting
        // an optimistic row's queue write.
        serverTs: msg.serverTs === true || existing?.serverTs === true,
      }
      return existing
        ? prev.map(m => cidOf(m) === cid ? next : m)
        : [...prev, next]
    })
  }, [apply])

  // confirmQueued(cid, {ts, position, serverMsg}) — the POST acked. Update the
  // DISPLAY fields (ts, position, canonical serverMsg content) on the row
  // matched BY CID; identity never changes, so there is no swap, no twin-
  // collapse, no reissued-ts guard. Clear the in-flight mark.
  const confirmQueued = useCallback((cid, { ts, position, serverMsg, revision } = {}) => {
    observeRevision(revision)
    inFlightCidsRef.current.delete(cid)
    localMessageCidsRef.current.delete(cid)
    if (initialReadPendingRef.current) observedCidsRef.current.add(cid)
    acknowledgeServerIntent(cid)
    apply(prev => prev.map(m => {
      if (cidOf(m) !== cid) return m
      const next = {
        ...m,
        // The server row is whole: it leaves `attachments` out once the last
        // file is removed, so the local list must not survive the merge.
        ...(serverMsg && typeof serverMsg === 'object'
          ? { ...serverMsg, attachments: serverMsg.attachments } : {}),
        cid,
        queued: true,
        localOnly: false,
        recoveryAvailable: false,
        ts: ts ?? serverMsg?.ts ?? m.ts,
        serverTs: true,
      }
      if (position !== undefined) next.position = position
      return next
    }))
  }, [acknowledgeServerIntent, apply, observeRevision])

  const promoteByCid = useCallback((cid) => {
    const current = pendingMessagesRef.current
    const idx = cid != null
      ? current.findIndex(m => cidOf(m) === cid)
      : (current.length > 0 ? 0 : -1)
    if (idx < 0) return null
    const promoted = current[idx]
    if (promoted.cid != null) {
      inFlightCidsRef.current.delete(promoted.cid)
      localMessageCidsRef.current.delete(promoted.cid)
      if (initialReadPendingRef.current) observedCidsRef.current.add(promoted.cid)
      acknowledgeServerIntent(promoted.cid)
    }
    const rest = current.filter((_, i) => i !== idx)
    pendingMessagesRef.current = rest
    setPendingMessages(rest)
    releaseSteerReservation([cidOf(promoted)])
    return promoted
  }, [acknowledgeServerIntent, releaseSteerReservation])

  const promoteAll = useCallback((cid, { revision } = {}) => {
    observeRevision(revision)
    const current = pendingMessagesRef.current
    if (current.length === 0) return null
    const idx = cid != null ? current.findIndex(m => cidOf(m) === cid) : 0
    if (idx < 0) return null
    const promotedGroup = current.slice(idx)
    const kept = current.slice(0, idx)
    for (const m of promotedGroup) {
      if (m.cid != null) {
        inFlightCidsRef.current.delete(m.cid)
        localMessageCidsRef.current.delete(m.cid)
        if (initialReadPendingRef.current) observedCidsRef.current.add(m.cid)
        acknowledgeServerIntent(m.cid)
      }
    }
    const promoted = _combinePromoted(promotedGroup)
    pendingMessagesRef.current = kept
    setPendingMessages(kept)
    releaseSteerReservation(promotedGroup.map(m => cidOf(m)))
    return promoted
  }, [acknowledgeServerIntent, observeRevision, releaseSteerReservation])

  const promoteManyByCid = useCallback((cidList, { revision } = {}) => {
    observeRevision(revision)
    const wanted = new Set((cidList || []).filter(c => c != null))
    if (wanted.size === 0) return null
    const current = pendingMessagesRef.current
    const promotedGroup = current.filter(m => wanted.has(cidOf(m)))
    if (promotedGroup.length === 0) return null
    const remaining = current.filter(m => !wanted.has(cidOf(m)))
    const typedHere = m => inFlightCidsRef.current.has(m.cid) || localMessageCidsRef.current.has(m.cid)
    const kept = promotedGroup.some(m => _releasesHolds(m, typedHere(m)))
      ? remaining.map(m => (m.held ? { ...m, held: false } : m))
      : remaining
    for (const m of promotedGroup) {
      if (m.cid != null) {
        inFlightCidsRef.current.delete(m.cid)
        localMessageCidsRef.current.delete(m.cid)
        if (initialReadPendingRef.current) observedCidsRef.current.add(m.cid)
        acknowledgeServerIntent(m.cid)
      }
    }
    const promoted = _combinePromoted(promotedGroup)
    pendingMessagesRef.current = kept
    setPendingMessages(kept)
    releaseSteerReservation(promotedGroup.map(m => cidOf(m)))
    return promoted
  }, [acknowledgeServerIntent, observeRevision, releaseSteerReservation])

  // The owner's empty Send released every hold on the server.
  const releaseHolds = useCallback(() => {
    apply(prev => (prev.some(m => m.held)
      ? prev.map(m => (m.held ? { ...m, held: false } : m))
      : prev))
  }, [apply])

  // Called once optimistically and again, with the revision, when the server
  // confirms the cancel; the repeat also retires a row an older list put back
  // while the DELETE was in flight.
  const cancelByCid = useCallback((cid, { revision } = {}) => {
    observeRevision(revision)
    // A cancelled entry is genuinely gone; drop its in-flight mark so it
    // cannot resurrect on the next hydrate.
    inFlightCidsRef.current.delete(cid)
    localMessageCidsRef.current.delete(cid)
    if (initialReadPendingRef.current) observedCidsRef.current.add(cid)
    if (intentDispositionsRef.current.get(cid) !== 'completed') {
      intentDispositionsRef.current.set(cid, 'cancelled')
    }
    apply(prev => prev.filter(m => cidOf(m) !== cid))
    releaseSteerReservation([cid])
  }, [apply, observeRevision, releaseSteerReservation])

  // Only an authoritative transcript cut may complete these queue identities.
  // Unlike hydration this says nothing about siblings still being sent or
  // retained locally after failure; their ownership and flags stay untouched.
  const completeByCid = useCallback((cidList, { revision } = {}) => {
    observeRevision(revision)
    const cids = new Set((cidList || []).filter(cid => cid != null))
    for (const cid of cids) {
      inFlightCidsRef.current.delete(cid)
      localMessageCidsRef.current.delete(cid)
      acknowledgeServerIntent(cid)
      intentDispositionsRef.current.set(cid, 'completed')
      if (initialReadPendingRef.current) observedCidsRef.current.add(cid)
    }
    apply(prev => prev.filter(row => !cids.has(cidOf(row))))
    releaseSteerReservation([...cids])
  }, [acknowledgeServerIntent, apply, observeRevision, releaseSteerReservation])

  // Restore one optimistically-cancelled row after both the DELETE and its
  // authoritative fallback read fail. Reinsert into the CURRENT queue rather
  // than hydrating a stale full snapshot: other rows may have been promoted,
  // cancelled, or appended while those network requests were pending.
  const restoreByCid = useCallback((msg, index) => {
    if (!msg) return
    const cid = cidOf(msg)
    if (cid == null || intentDispositionsRef.current.get(cid) === 'completed'
        || pendingMessagesRef.current.some(row => cidOf(row) === cid)) return
    if (msg.serverTs !== true) inFlightCidsRef.current.add(cid)
    apply(current => {
      const next = [...current]
      const insertionIndex = Math.max(0, Math.min(Number(index) || 0, next.length))
      next.splice(insertionIndex, 0, msg)
      return next
    })
  }, [apply])

  // Reconcile the queue against authoritative server state WITHOUT clobbering
  // an optimistic entry whose own POST is still in flight.
  //
  // The server list is authoritative for everything it has SEEN, but an
  // optimistic-only entry whose persistence POST has not yet committed is
  // invisible to the server precisely because its write is racing this read —
  // it is not "removed", it is "not yet there". Replacing the tray wholesale
  // would drop it (persist-but-vanish). So we keep any local entry that is
  // (a) still in flight OR awaiting an exact local-intent handoff, and (b)
  // absent from the server list, appending it after reconciled server entries.
  //
  // Identity matching is BY CID: the server row carries the same cid the client
  // minted (or a legacy-<ts> derivation), so a server row reuses that exact
  // identity. No content-identity heuristic is needed anymore.
  //
  // A list older than the newest revision seen is ignored whole (ordering
  // contract): it could bring back a cancelled or steered row and drop a row
  // whose queue write was already confirmed.
  const hydrate = useCallback((serverList, opts = {}) => {
    // Only exact transcript identities prove that a delivered local intent
    // completed its queue-to-history handoff. Empty runtime snapshots may have
    // been read before delivery; they do not prove that the intent disappeared.
    const completedCids = new Set(opts.completedCids || [])
    // A committed transcript identity is terminal for this mounted chat's
    // queue. A list still containing it was read before that cut, even when
    // its revision is not older than one seen here: the transcript proving
    // the cut carries no queue revision (a detail read takes its queue
    // before its transcript), so this view may not have seen the cut's.
    if (completedCids.size) completeByCid([...completedCids])
    const staleQueue = (serverList || []).some(row => (
      intentDispositionsRef.current.get(cidOf(row)) === 'completed'
    ))
    if (staleQueue || !(opts.revision >= revisionRef.current)) return
    revisionRef.current = opts.revision
    const local = pendingMessagesRef.current || []
    const serverRows = serverList || []
    const serverCidSet = new Set(serverRows.map(m => cidOf(m)))

    const reconciled = serverRows.map(m => {
      const cid = cidOf(m)
      // The server has now seen this row, so its optimistic round-trip is
      // resolved — clear any lingering in-flight mark for its cid.
      if (cid != null) {
        inFlightCidsRef.current.delete(cid)
        localMessageCidsRef.current.delete(cid)
        if (initialReadPendingRef.current) observedCidsRef.current.add(cid)
        acknowledgeServerIntent(cid)
      }
      return { ...m, cid, queued: true, serverTs: true, localOnly: false }
    })
    const preservedInFlight = local.filter(m => {
      const cid = cidOf(m)
      return cid != null
        && (inFlightCidsRef.current.has(cid) || localMessageCidsRef.current.has(cid))
        && !serverCidSet.has(cid)
    })
    const preservedCidSet = new Set(preservedInFlight.map(m => cidOf(m)))
    const preservedMissing = opts.preserveMissing
      ? local
          .filter(m => m && !serverCidSet.has(cidOf(m)) && !preservedCidSet.has(cidOf(m)))
          .map(m => ({
            // The server omitted this row during an active-turn/runtime
            // reconcile. Keep the human-visible text, but downgrade the row so
            // fast-forward cannot force-steer using a server ts the backend no
            // longer confirms. A later hydrate that includes the row re-confirms.
            ...m,
            serverTs: false,
            missingFromServer: true,
          }))
      : []
    const next = [...reconciled, ...preservedInFlight, ...preservedMissing]
    pendingMessagesRef.current = next
    setPendingMessages(next)
    // A held row is in flight to no turn (a Stop ended the steer it was
    // reserved for), so it shows in the tray again.
    const nextCidSet = new Set(next.filter(m => !m.held).map(m => cidOf(m)))
    applySteerReservations(prev => {
      const kept = new Set([...prev].filter(cid => nextCidSet.has(cid)))
      return kept.size === prev.size ? prev : kept
    })
  }, [acknowledgeServerIntent, applySteerReservations, completeByCid])

  // A runtime-only empty queue cannot end a local intent's lifetime. A
  // version-matched authoritative transcript can: its exact user identities
  // own the handoff, including when the initial outbox read settles later.
  // Never use the mounted optimistic suffix as acceptance evidence.
  const hydrateFromTranscript = useCallback((serverList, authoritativeMessages, revision) => {
    hydrate(serverList, {
      revision,
      completedCids: _transcriptCompletedCids(authoritativeMessages),
    })
  }, [hydrate])

  // The server-confirmed queue as this view knows it, in the runtime cache's
  // shape, for the chat's other mounted view; null when the cache already holds
  // a newer one. Unsent rows travel by the outbox.
  const confirmedQueue = useCallback(cachedRevision => (
    cachedRevision > revisionRef.current ? null : {
      pending_messages: pendingMessagesRef.current.filter(row => row.serverTs),
      pending_revision: revisionRef.current,
    }
  ), [])

  // A refresh that keeps the local live turn skips the queue list (it may
  // predate this tab's own writes), but its transcript still proves which
  // owner rows committed. Retire exactly those, so a steer whose cut was only
  // replayed (reconnect catch-up) cannot stay reserved while its transcript
  // row also renders: both are keyed by the same cid.
  const completeFromTranscript = useCallback((authoritativeMessages) => {
    const cids = _transcriptCompletedCids(authoritativeMessages)
    if (cids.length) completeByCid(cids)
  }, [completeByCid])

  // A chat or principal switch starts from an empty queue.
  const clear = useCallback(() => {
    if (initialReadPendingRef.current) {
      for (const row of pendingMessagesRef.current) observedCidsRef.current.add(cidOf(row))
    }
    localMessageCidsRef.current.clear()
    inFlightCidsRef.current.clear()
    revisionRef.current = 0
    pendingMessagesRef.current = []
    setPendingMessages([])
    applySteerReservations(new Set())
  }, [applySteerReservations])

  // Explicit in-flight controls. add() already marks an optimistic entry
  // in-flight and the standard resolve paths clear it, so most callers never
  // touch these. clearInFlight has one production caller: doSend's queue-path
  // fallthrough, which resolves the flag for a terminal streamSend status
  // (e.g. `not_steered`) that no confirm or cancel covers.
  const markInFlight = useCallback((cid) => {
    if (cid != null) inFlightCidsRef.current.add(cid)
  }, [])

  const clearInFlight = useCallback((cid) => {
    inFlightCidsRef.current.delete(cid)
  }, [])

  const acknowledgeLocalAnswers = useCallback((questionIds) => {
    for (const id of questionIds || []) acknowledgedQuestionIdsRef.current.add(String(id))
    setLocalAnswerIntents(current => {
      const next = current.filter(record => (
        !acknowledgedQuestionIdsRef.current.has(String(record.body.question_id))
      ))
      return next.length === current.length ? current : next
    })
  }, [])

  useLayoutEffect(() => {
    let active = true
    let initialReadValid = true
    initialReadPendingRef.current = true
    const previous = scopeRef.current
    if (previous.chatId !== chatId || previous.principalKey !== principalKey) {
      scopeRef.current = { chatId, principalKey }
      clear()
      observedCidsRef.current.clear()
      intentDispositionsRef.current.clear()
      acknowledgedQuestionIdsRef.current.clear()
      setLocalAnswerIntents([])
    }
    if (!chatId || !principalKey) {
      initialReadPendingRef.current = false
      return undefined
    }
    const owns = record => record?.principalKey === principalKey
      && String(record.chatId) === String(chatId)
    const project = record => {
      const cid = String(record.cid)
      if (record.type === 'answer' || record.body.question_id != null) {
        if (acknowledgedQuestionIdsRef.current.has(String(record.body.question_id))) return
        setLocalAnswerIntents(current => [
          ...current.filter(item => item.cid !== record.cid), record,
        ])
      } else if (!record.body.hidden) {
        // A late failed POST cannot undo a newer authoritative queue/cut.
        if (intentDispositionsRef.current.has(cid)) {
          if (['accepted', 'completed'].includes(intentDispositionsRef.current.get(cid)) && record.recovery === 'rejected') {
            void retireIntent(cid, { chatId, principalKey, outcome: 'delivered' })
          }
          return
        }
        localMessageCidsRef.current.add(cid)
        add({
          role: 'user', content: record.body.content,
          attachments: record.files?.length
            ? [...outboxUploadedAttachments(record), ...deferredFileMetadata(record.files)]
            : record.body.attachments,
          cid, ts: record.createdAt,
          queued: true, localOnly: true, serverTs: false,
          dispatchStarted: record.dispatchStarted,
          recoveryAvailable: record.recovery === 'rejected',
        })
      }
    }
    // Subscribe before reading: a late initial read must not resurrect an
    // intent acknowledged or cancelled while IndexedDB was busy.
    const unsubscribe = subscribeOutboxChanges(change => {
      if (!active) return
      if (change.kind === 'clear') {
        initialReadValid = false
        for (const row of pendingMessagesRef.current) {
          if (row.localOnly) cancelByCid(cidOf(row))
        }
        localMessageCidsRef.current.clear()
        setLocalAnswerIntents([])
        return
      }
      const record = change.record
      if (!owns(record)) return
      const cid = String(record.cid)
      if (initialReadPendingRef.current) observedCidsRef.current.add(cid)
      if (change.kind === 'enqueue') {
        if (record.locallyQueued) project(record)
        return
      }
      inFlightCidsRef.current.delete(cid)
      if (change.outcome === 'delivered') {
        // Retirement ends replay, not presentation. Keep rows/cards through
        // the receipt-to-authoritative-refresh gap.
        setLocalAnswerIntents(current => current.map(item => item.cid === record.cid
          ? { ...item, deliveryOutcome: 'delivered' } : item))
      } else {
        cancelByCid(cid)
        setLocalAnswerIntents(current => current.filter(item => item.cid !== record.cid))
      }
    })
    void listIntents(principalKey).then(records => {
      if (!active || !initialReadValid) return
      for (const record of records) {
        if (owns(record) && !observedCidsRef.current.has(String(record.cid))) {
          // After remount no interactive POST owner remains. Every retained
          // intent needs local ownership until server confirmation.
          project(record)
        }
      }
    }).finally(() => {
      if (active) {
        initialReadPendingRef.current = false
        observedCidsRef.current.clear()
      }
    })
    return () => { active = false; unsubscribe() }
  }, [chatId, principalKey, add, cancelByCid, clear])

  return {
    pendingMessages,
    pendingMessagesRef,
    localAnswerIntents,
    acknowledgeLocalAnswers,
    visiblePendingMessages,
    steerReservedMessages,
    getSteerCandidates,
    reserveForSteer,
    releaseSteerReservation,
    add,
    confirmQueued,
    promoteByCid,
    promoteAll,
    promoteManyByCid,
    cancelByCid,
    completeByCid,
    restoreByCid,
    hydrate,
    hydrateFromTranscript,
    confirmedQueue,
    completeFromTranscript,
    releaseHolds,
    markInFlight,
    clearInFlight,
  }
}
