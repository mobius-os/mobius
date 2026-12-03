/** Owns update requests and reconnects; durable rebuild state stays with its controller. */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api, apiFetch } from '../../api/client.js'
import { platformStatusQueries, versionQueries } from '../../hooks/queries.js'
import { rebuildIsActive, rebuildRequestOutcome } from '../../lib/containerRebuild.js'
import { observedApplyResult, waitForApplyOutcome } from '../../lib/platformApplyObservation.js'
import { platformStatusFromApply, platformStatusUnavailable, requiresAgentActivation } from '../../lib/platformUpdateState.js'
import { restartCanReload, restartPollDecision } from '../../lib/restartReadiness.js'
import { inspectShellUpdate, releaseWaitingShellUpdate } from '../../lib/shellUpdate.js'
import { subscribeChatRun } from '../../lib/chatRunEvents.js'

async function responseBody(response) {
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = body?.detail
    const error = new Error(body?.error || detail?.message || (typeof detail === 'string' && detail)
      || body?.message || 'Möbius could not complete this request. Try again.')
    error.code = detail?.code || ''
    error.applyNotStarted = detail?.apply_not_started === true
    error.definitive = response.status >= 400 && response.status < 500
    throw error
  }
  return body
}

async function readUpdateProgress() {
  return responseBody(await api.platform.updateProgress())
}

function delay(ms) {
  return new Promise(resolve => window.setTimeout(resolve, ms))
}

async function health() {
  try {
    const response = await fetch('/api/health', { cache: 'no-store', credentials: 'same-origin' })
    const body = await response.json()
    return { ok: response.ok, bootId: body?.boot_id || '' }
  } catch { return { ok: false, bootId: '' } }
}

async function reloadShell() {
  try {
    const response = await fetch('/shell/', {
      cache: 'no-store', credentials: 'same-origin', headers: { Accept: 'text/html' },
    })
    if (!response.ok || !response.headers.get('content-type')?.includes('text/html')) return false
    try {
      const { registration } = await inspectShellUpdate({ serviceWorker: navigator.serviceWorker })
      releaseWaitingShellUpdate(registration)
    } catch { /* Online document navigation owns freshness, not the offline cache. */ }
    try { sessionStorage.setItem('mobius:return-view', 'settings') } catch {}
    window.location.reload()
    return true
  } catch { return false }
}

const REPAIR_LINK_KEY = 'mobius:platform-update-repair-link'
const repairAdmissions = new Set()
const pendingRepairAdmissions = new Set()

function publishRepairAdmissions(accepted) {
  const pending = new Set(pendingRepairAdmissions)
  for (const receive of repairAdmissions) receive(pending, accepted)
}
let issuedAdmission = 0
let latestConfirmation = 0

function readRepairLink() {
  try {
    const link = JSON.parse(sessionStorage.getItem(REPAIR_LINK_KEY))
    if (typeof link?.chatId === 'string'
      && (typeof link.targetSha === 'string' || typeof link.replacement?.key === 'string')) return link
  } catch { /* Settings still works without session storage. */ }
  return null
}

function saveRepairLink(repair) {
  try {
    if (!repair?.targetSha && !repair?.replacement?.key) sessionStorage.removeItem(REPAIR_LINK_KEY)
    else {
      const { chatId, fingerprint, targetSha, operation, kind, unavailable, replacement } = repair
      sessionStorage.setItem(REPAIR_LINK_KEY, JSON.stringify({ chatId, fingerprint, targetSha, operation, kind, unavailable, replacement }))
    }
  } catch { /* The current mounted view still has the link. */ }
}

// A parked or rolled-back target takes priority over a release waiting
// behind it. A finish review instead falls back to the installed release.
function installedActivationTarget(platform) {
  return !platform?.status_unavailable && requiresAgentActivation(platform?.activation)
    ? platform.installed_release_sha : null
}

function currentReviewTarget(platform, operation) {
  return platform?.unfinished_update?.target_sha
    || (platform?.state === 'rolled_back' ? platform.rollback_target_sha : null)
    || (operation === 'finish' ? platform?.installed_release_sha : platform?.checked_target_sha)
}

export function replacementRepairIdentity(rebuild) {
  if (!['needs_recovery', 'failed', 'rolled_back'].includes(rebuild?.state)) return null
  return {
    targetSha: rebuild.expected_sha || null,
    key: rebuild.request_nonce ? `host:${rebuild.request_nonce}`
      : rebuild.operation_id ? `operation:${rebuild.operation_id}` : null,
  }
}

function sameReplacement(rebuild, selected) {
  const current = replacementRepairIdentity(rebuild)
  return !!(!rebuild?.status_unavailable && selected && current && current.targetSha === selected.targetSha && current.key === selected.key)
}

export function observedTarget(platform, rebuild, operation) {
  if (operation === 'restart-diagnosis') return null
  if (operation === 'replacement') return replacementRepairIdentity(rebuild)?.targetSha
  if (platform?.status_unavailable) return null
  if (operation === 'activation') return installedActivationTarget(platform)
  if (operation === 'rollback') return platform?.state === 'rolled_back' ? platform.rollback_target_sha : null
  return currentReviewTarget(platform, operation)
}

// A release can keep the same SHA while advancing beyond the blocker the
// owner chose. Compare the observed stage as well as the release.
export function updateRepairStage(platform) {
  if (!platform || platform.status_unavailable) return null
  const unfinished = platform.unfinished_update
  return JSON.stringify([platform.state, unfinished?.stage, unfinished?.action,
    [...(platform.activation?.required_actions || [])].sort(), platform.restart_blocker ?? null])
}

function resolverTarget(platform) {
  return platform?.unfinished_update?.target_sha || platform?.checked_target_sha
}

function resolverEpisode(platform) {
  const update = platform?.unfinished_update
  return update?.stage === 'resolve' && update.resolver_episode && update.resolver_target_sha
    ? { target_sha: update.resolver_target_sha, resolver_episode: update.resolver_episode } : null
}

function sameResolverEpisode(left, right) {
  return !!left && !!right && left.target_sha === right.target_sha && left.resolver_episode === right.resolver_episode
}

function resolverIsCurrent(selected, observed, chatId, previousId) {
  if (!observed || observed.status_unavailable) return false
  if (observed === selected) return true
  if (observed.state !== 'conflict' || resolverTarget(observed) !== resolverTarget(selected)) return false
  if (chatId && observed.conflict_chat_id === chatId) return true
  if (resolverEpisode(observed)?.resolver_episode !== resolverEpisode(selected)?.resolver_episode) return false
  return !observed.conflict_chat_id || observed.conflict_chat_id === previousId
}

function keepProvisionalResolver(confirmed, status) {
  return confirmed?.previousId && status.state === 'conflict'
    && resolverTarget(status) === confirmed.target && status.conflict_chat_id === confirmed.previousId
    && resolverEpisode(status)?.resolver_episode === confirmed.episode
    ? confirmed : null
}

// Asynchronous admissions read the controller's newest observation even if
// React has not painted it yet.
function useStatusObservation(setStatus) {
  const observation = useRef(null)
  const publish = useCallback(next => {
    observation.current = typeof next === 'function' ? next(observation.current) : next
    setStatus(observation.current)
  }, [setStatus])
  return [publish, observation]
}

export default function usePlatformUpdates({ active, refreshToken, chooseAgent }) {
  const queryClient = useQueryClient()
  const versionQuery = versionQueries.current.useQuery()
  // Persisted status is display provenance only. Update actions continue to
  // derive from this mount's live response, so an old cache entry cannot
  // briefly revive a stale update or activation action.
  const cachedPlatformQuery = platformStatusQueries.current.useQuery({ enabled: false })
  const cachedPlatform = cachedPlatformQuery.data || null
  const cachePlatform = useCallback(
    body => queryClient.setQueryData(platformStatusQueries.current.key, body),
    [queryClient],
  )
  const [platform, setPlatform] = useState(null)
  const [rebuild, setRebuild] = useState(null)
  const [publishPlatform, latestPlatform] = useStatusObservation(setPlatform)
  const [publishRebuild, latestRebuild] = useStatusObservation(setRebuild)
  const [phase, setPhase] = useState('idle')
  const [failure, setFailure] = useState(null)
  const [publishFailure, latestFailure] = useStatusObservation(setFailure)
  const error = failure?.error || ''
  const errorCode = failure?.errorCode || ''
  const setError = useCallback(error => publishFailure(current => ({ ...current, error })), [publishFailure])
  const setErrorCode = useCallback(errorCode => publishFailure(current => ({ ...current, errorCode })), [publishFailure])
  const [checkResult, setCheckResult] = useState('')
  const [progress, setProgress] = useState(null)
  const [reconnect, setReconnect] = useState(null)
  const [slow, setSlow] = useState(false)
  const [failedUpdate, setFailedUpdate] = useState(null)
  const [refusedRestartEpisode, setRefusedRestartEpisode] = useState(null)
  const [repair, setRepair] = useState(readRepairLink)
  const [pendingRepairs, setPendingRepairs] = useState(() => new Set(pendingRepairAdmissions))
  const [unavailableChatId, setUnavailableChatId] = useState(null)
  const [confirmedResolver, setConfirmedResolver] = useState(null)
  const [repairStatusUnverified, setRepairStatusUnverified] = useState(false)
  // Each visible lifetime owns new repair writes, not already-sent replies.
  const activeScope = useRef(null)
  const verifiedPlatformScope = useRef(null)
  const verifiedRebuildScope = useRef(null)
  const sourceVerified = useCallback(() => !!activeScope.current
    && verifiedPlatformScope.current === activeScope.current && !latestPlatform.current?.status_unavailable, [latestPlatform])
  const deploymentVerified = useCallback(() => !!activeScope.current
    && verifiedRebuildScope.current === activeScope.current && !latestRebuild.current?.status_unavailable, [latestRebuild])
  const captureReviewStage = useCallback(() => updateRepairStage(latestPlatform.current), [latestPlatform])
  useLayoutEffect(() => {
    activeScope.current = active ? {} : null
    return () => { activeScope.current = null }
  }, [active])
  const pending = useRef(false)
  // Reads and confirmed action results share a sequence. A passive request
  // can be in flight when Check, Apply, or a replacement commits newer state.
  const platformRead = useRef(0)
  const observedPlatformRead = useRef(0)
  const rebuildRead = useRef(0)
  const busy = phase !== 'idle' || rebuildIsActive(rebuild) || !!reconnect
  const clearError = useCallback(() => {
    publishFailure(null); setFailedUpdate(null); setRefusedRestartEpisode(null)
  }, [publishFailure])

  const refreshPlatform = useCallback(async ({ preserveCurrentOnFailure = false } = {}) => {
    const read = ++platformRead.current
    const scope = activeScope.current
    try {
      const body = await responseBody(await api.platform.status())
      if (!body || typeof body.state !== 'string') throw new Error('Unreadable update status')
      // Only the latest read may paint, but a recovery waiter still needs
      // the successful response it requested, rather than a false outage.
      if (read === platformRead.current) {
        observedPlatformRead.current = read
        // A current server observation supersedes the admitted resolver
        // reply; stale reads and outages do not.
        setConfirmedResolver(confirmed => keepProvisionalResolver(confirmed, body))
        setRepairStatusUnverified(false)
        verifiedPlatformScope.current = scope
        publishPlatform(body)
        cachePlatform(body)
      }
      return body
    } catch {
      if (read !== platformRead.current) return null
      observedPlatformRead.current = read
      // An unavailable read is not evidence to auto-open a new preview,
      // even if recovery keeps an admitted result visible on the card.
      latestPlatform.current = platformStatusUnavailable(latestPlatform.current)
      setRepairStatusUnverified(true)
      if (!preserveCurrentOnFailure) setPlatform(current => platformStatusUnavailable(current))
      return null
    }
  }, [cachePlatform, latestPlatform, publishPlatform])

  const refreshRebuild = useCallback(async () => {
    const read = ++rebuildRead.current
    const scope = activeScope.current
    try {
      const body = await responseBody(await api.admin.rebuildStatus())
      if (!body || typeof body.state !== 'string') throw new Error('Unreadable container status')
      if (read !== rebuildRead.current) return null
      verifiedRebuildScope.current = scope
      publishRebuild(body)
      return body
    } catch {
      // Keep the durable job visible during the expected cutover disconnect.
      if (read === rebuildRead.current) publishRebuild(current => ({ ...current, status_unavailable: true }))
      return null
    }
  }, [publishRebuild])

  const refreshUpdateStatus = useCallback(options => {
    // A slow deployment status request must not block source recovery.
    // The settling effect reconciles specifically matching completion.
    void refreshRebuild()
    return refreshPlatform(options)
  }, [refreshPlatform, refreshRebuild])

  const canContinueReview = useCallback(() => latestRebuild.current?.state !== 'needs_recovery', [latestRebuild])
  const recheckRepairStatus = useCallback(() => refreshUpdateStatus({ preserveCurrentOnFailure: true }), [refreshUpdateStatus])
  const repairAdmissionBlock = useCallback(context => {
    const source = latestPlatform.current
    const replacement = latestRebuild.current
    // Source and deployment reads stay independent, but a deployment
    // outage cannot prove that source repair is safe to start.
    if (!deploymentVerified()) return 'unverified'
    if (rebuildIsActive(replacement)) return 'changed'
    if ((!canContinueReview()) !== Boolean(context?.replacementRecovery)) return 'changed'
    if (context?.replacementRecovery) {
      // Recovery owns an exact deployment operation, not a source release
      // lookup. Losing source status cannot revoke that verified blocker.
      return context.operation === 'replacement' && context.replacement?.key
        && sameReplacement(replacement, context.replacement) ? null : 'changed'
    }
    if (!sourceVerified()) return 'unverified'
    if (context?.operation === 'replacement') return sameReplacement(replacement, context.replacement) ? null : 'changed'
    if (context?.reviewOnly && source?.state === 'up_to_date' && !source.unfinished_update
      && !source.activation?.required_actions?.length
      && context.targetSha && [source.installed_release_sha, source.contained_upstream_sha].includes(context.targetSha)) return 'changed'
    if (context?.failure && context.failure !== latestFailure.current) return 'changed'
    if (context?.restartEpisode && context.restartEpisode !== source?.unfinished_update?.restart_episode) return 'changed'
    if (context?.stage !== undefined && (!context.stage || context.stage !== updateRepairStage(source))) return 'changed'
    if (context?.targetSha && observedTarget(source, replacement, context.operation) !== context.targetSha) return 'changed'
    return null
  }, [canContinueReview, deploymentVerified, latestFailure, latestPlatform, latestRebuild, sourceVerified])
  // A response to an already-sent goal can be recorded after its pane closes,
  // but no new writes or automatic preview belong to that closed visit.
  const beginRepairAdmission = useCallback((fingerprint, context = null) => {
    const scope = activeScope.current
    const selected = context && !context.targetSha ? {
      ...context, targetSha: observedTarget(latestPlatform.current, latestRebuild.current, context.operation),
    } : context
    const isCurrent = () => scope && scope === activeScope.current && !repairAdmissionBlock(selected)
    // The agent picker may have been open while status selected another
    // blocker. Validate before either creating a chat or sending its goal.
    if (!isCurrent() || !fingerprint || pendingRepairAdmissions.has(fingerprint)) return null
    pendingRepairAdmissions.add(fingerprint)
    const sequence = ++issuedAdmission
    publishRepairAdmissions()
    return {
      isCurrent,
      finish() {
        if (pendingRepairAdmissions.delete(fingerprint)) publishRepairAdmissions()
      },
      accept(chatId, fingerprint = null) {
        // The request can be accepted, but an older response must not
        // replace the newer link or reopen the superseded preview.
        if (sequence < latestConfirmation) return false
        latestConfirmation = sequence
        const { preview, targetSha, operation, kind } = context || {}
        const accepted = { chatId, fingerprint, preview, targetSha, operation, kind, replacement: context?.replacement }
        if (targetSha || accepted.replacement?.key) saveRepairLink(accepted)
        publishRepairAdmissions(accepted)
        // Admission remains recorded even when the owner moved to another
        // blocker. Only its automatic preview requires the current match.
        return isCurrent()
      },
    }
  }, [repairAdmissionBlock, latestPlatform, latestRebuild])
  useEffect(() => {
    const receive = (pending, accepted) => {
      setPendingRepairs(pending)
      if (!accepted) return
      setRepair(accepted)
      // The run can start before this view subscribes to it.
      void refreshUpdateStatus()
    }
    repairAdmissions.add(receive)
    return () => { repairAdmissions.delete(receive) }
  }, [refreshUpdateStatus])
  const forgetRepairChat = useCallback(chatId => {
    setUnavailableChatId(chatId)
    const saved = readRepairLink()
    if (saved?.chatId === chatId) saveRepairLink({ ...saved, unavailable: true })
    setRepair(previous => previous?.chatId === chatId && !previous.unavailable
      ? { ...previous, unavailable: true } : previous)
  }, [])
  // A saved link is not evidence that the same release is still current.
  const activationTarget = installedActivationTarget(platform)
  const observedRepairTarget = observedTarget(platform, rebuild, repair?.operation)
  const repairMatches = repair?.operation === 'replacement'
    ? sameReplacement(rebuild, repair.replacement)
    : !repair?.targetSha || observedRepairTarget === repair.targetSha
  const currentRepair = repairMatches ? repair : null
  // Hide the link while status is unknown, but keep listening: the stream
  // reconnect or finishing run can be what restores authoritative status.
  const repairChatId = repair?.unavailable || (observedRepairTarget && !currentRepair) ? null : repair?.chatId
  const repairPreview = failedUpdate?.preview || repair?.preview
  const boundResolverId = confirmedResolver?.id || platform?.conflict_chat_id
  const resolverChatMissing = !!(boundResolverId && boundResolverId === unavailableChatId)
  const resolverChatId = resolverChatMissing ? null : boundResolverId
  const resolverStatusUnverified = repairStatusUnverified || !sourceVerified()
  function appliedResolverBlock(expected) {
    if (!expected) return 'missing'
    if (resolverStatusUnverified) return 'unverified'
    if (!sameResolverEpisode(expected, resolverEpisode(platform))) return 'changed'
    if (!deploymentVerified() && (!platform?.conflict_chat_id || platform.conflict_chat_id === unavailableChatId)) return 'unverified'
    return null
  }
  const resolverWriteNeedsRecheck = resolverStatusUnverified || !deploymentVerified() || !resolverEpisode(platform)
  const resolverNeedsRecheck = resolverWriteNeedsRecheck && !resolverChatId
  useEffect(() => {
    if (!active) return undefined
    // Follow the server-bound resolver even if its preview was never opened.
    // Generic repairs have their own confirmed chat and can overlap it.
    const chatIds = new Set([resolverChatId, repairChatId].filter(Boolean))
    const unsubscribe = [...chatIds].map(id => subscribeChatRun(id, refreshUpdateStatus))
    return () => unsubscribe.forEach(stop => stop())
  }, [active, resolverChatId, repairChatId, refreshUpdateStatus])

  useEffect(() => {
    // A chat event only prompts a read. Settle each operation against its
    // own completion evidence, even if an Apply failed beside a replacement.
    if (busy || platform?.status_unavailable || platform?.state !== 'up_to_date'
      || platform.unfinished_update || platform.activation?.required_actions?.length
      || rebuild?.state === 'needs_recovery') return
    const completed = (target, kind) => target && platform.contained_upstream_sha === target
      && (kind !== 'rebuild' || (!rebuild?.status_unavailable && rebuild?.state === 'succeeded' && rebuild.expected_sha === target))
    if (completed(failedUpdate?.preview.target_sha, failedUpdate?.kind)) clearError()
    if (completed(repair?.targetSha, repair?.kind)) {
      if (readRepairLink()?.chatId === repair.chatId) saveRepairLink(null)
      setRepair(previous => previous === repair ? null : previous)
    }
  }, [busy, clearError, failedUpdate, platform, rebuild, repair])

  useEffect(() => {
    if (!active) return
    refreshPlatform()
    refreshRebuild()
  }, [active, refreshToken, refreshPlatform, refreshRebuild])

  // First paint reads both controllers independently. If the rebuild read
  // completed reconciliation after the platform snapshot was taken, the
  // matching settling state needs one authoritative read, not a poll.
  const settlingTarget = !platform?.status_unavailable && platform?.unfinished_update?.stage === 'settling'
    ? platform.unfinished_update.target_sha : null
  const completedRebuild = !rebuild?.status_unavailable && rebuild?.state === 'succeeded' && rebuild.expected_sha
  useEffect(() => {
    if (active && settlingTarget && completedRebuild === settlingTarget) void refreshPlatform()
  }, [active, settlingTarget, completedRebuild, refreshPlatform])

  useEffect(() => {
    if (!active || !rebuildIsActive({ state: rebuild?.state }) || reconnect) return
    let cancelled = false
    let timer
    const poll = async () => {
      const body = await refreshRebuild()
      if (cancelled) return
      if (!body || rebuildIsActive(body)) timer = window.setTimeout(poll, 1500)
      else refreshPlatform()
    }
    timer = window.setTimeout(poll, 1500)
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [active, rebuild?.state, reconnect, refreshPlatform, refreshRebuild])

  // Rebuild and restart replies can be lost to the cutover itself; this loop
  // owns them (a lost Apply reply follows its progress in settleObservedApply).
  // It only reads: a lost response must never turn into an automatic second mutation.
  useEffect(() => {
    if (!reconnect) return
    let cancelled = false
    let timer
    let attempts = 0
    let sawUnavailable = false
    let freshServerSeen = false
    const started = Date.now()
    function settled() { setReconnect(null); setPhase('idle'); refreshPlatform() }
    const poll = async () => {
      attempts += 1
      if (reconnect.kind === 'rebuild') {
        const result = await refreshRebuild()
        if (cancelled) return
        const currentOperation = result && result.expected_sha === reconnect.plan.target_sha && (
          (result.operation_id && result.operation_id !== reconnect.previousOperationId)
          || Date.parse(result.updated_at || '') >= reconnect.requestedAt
        )
        if (currentOperation && ['failed', 'rolled_back', 'needs_recovery', 'no_change'].includes(result.state)) {
          setError(result.error || result.message || '')
          settled()
          return
        }
      }
      const current = await health()
      if (cancelled) return
      if (!current.ok) sawUnavailable = true
      else if (restartCanReload({
        previousBootId: reconnect.bootId, currentBootId: current.bootId,
        sawUnavailable, elapsedMs: Date.now() - started,
      })) {
        freshServerSeen = true
        if (await reloadShell()) return
      }
      if (cancelled) return
      const next = restartPollDecision(attempts)
      setSlow(next.slow)
      if (next.timedOut) {
        settled()
        setError(freshServerSeen
          ? 'Möbius restarted, but the page could not refresh. Refresh this page.'
          : 'The request could not be confirmed. Check the current status and review again before retrying.')
        setErrorCode('update_plan_stale')
      } else timer = window.setTimeout(poll, next.delayMs)
    }
    timer = window.setTimeout(poll, restartPollDecision(0).delayMs)
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [reconnect, refreshPlatform, refreshRebuild])

  useEffect(() => {
    if (phase !== 'applying') return
    let cancelled = false
    let timer
    const poll = async () => {
      try {
        const body = await readUpdateProgress()
        if (!cancelled) setProgress(body)
      } catch { /* Explanatory progress never replaces the mutation's outcome. */ }
      if (!cancelled) timer = window.setTimeout(poll, 500)
    }
    poll()
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [phase])

  async function check() {
    if (pending.current || busy) return
    pending.current = true
    const scope = activeScope.current
    setPhase('checking'); setCheckResult('')
    void refreshRebuild()
    const results = await Promise.allSettled([
      (async () => {
        const body = await responseBody(await api.platform.check())
        observedPlatformRead.current = ++platformRead.current
        setConfirmedResolver(confirmed => keepProvisionalResolver(confirmed, body))
        setRepairStatusUnverified(false)
        verifiedPlatformScope.current = scope
        publishPlatform(body)
        cachePlatform(body)
        const finish = body?.unfinished_update
        if (!refusedRestartEpisode || finish?.stage !== 'finish' || finish.action !== 'restart'
          || finish.restart_episode !== refusedRestartEpisode || body.restart_blocker === null) clearError()
        // A clear package check restores the explicit retry, not proof the
        // source startup preflight will pass; Restart still runs that check.
        return body
      })(),
      (async () => {
        await inspectShellUpdate({ serviceWorker: navigator.serviceWorker })
        await versionQueries.current.invalidate(queryClient)
        const result = await versionQuery.refetch()
        if (result.isError) throw result.error
      })(),
    ])
    if (results[0].status === 'rejected') {
      observedPlatformRead.current = ++platformRead.current
      publishPlatform(current => platformStatusUnavailable(current))
    }
    const failure = results.find(result => result.status === 'rejected')
    setCheckResult(failure ? 'Couldn’t finish checking. Try again.'
      : results[0].value?.release_discovery_unavailable ? '' : 'Checked just now')
    pending.current = false
    setPhase('idle')
    return results[0].status === 'fulfilled' ? results[0].value : null
  }

  async function execute({ preview, ...plan }, kind) {
    const scope = activeScope.current
    if (!scope || pending.current || busy || !canContinueReview()) return { ok: false }
    pending.current = true
    setPhase(kind === 'rebuild' ? 'rebuilding' : 'applying')
    clearError()
    // Keep the reviewed evidence across opening and closing the preview. The
    // Settings card and review dialog must retry the same blocker, not create
    // separate repair attempts from two different summaries.
    if (preview) setFailedUpdate({ kind, preview })
    setProgress(null); setCheckResult('')
    const requestedAt = Date.now()
    const previousOperationId = rebuild?.operation_id
    const before = kind === 'rebuild' ? await health() : null
    const progressBefore = kind === 'apply' ? await readUpdateProgress().catch(() => null) : null
    try {
      if (scope !== activeScope.current || !canContinueReview() || rebuildIsActive(latestRebuild.current)) {
        setError('The deployment changed before the update started. Return to Updates and check its current status.')
        setErrorCode('activation_changed')
        return { ok: false }
      }
      const body = await responseBody(await (kind === 'rebuild'
        ? api.platform.rebuild(plan) : api.platform.apply(plan)))
      if (kind === 'rebuild' && body?.state !== 'conflict' && (body?.state !== 'rolled_back' || body?.supported !== undefined)) {
        ++rebuildRead.current
        publishRebuild(body)
        const outcome = rebuildRequestOutcome(body, { reviewedUpdate: true })
        if (outcome.cutoverAccepted) setReconnect({ kind: 'rebuild', bootId: before.bootId, plan, requestedAt, previousOperationId })
        if (outcome.alreadyCurrent) await refreshPlatform()
        if (!outcome.accepted) setError(body?.error || body?.message || 'The update could not finish.')
        return { ok: outcome.accepted, state: body?.state }
      }
      const state = body?.state
      if (['restart_needed', 'activation_needed', 'up_to_date', 'conflict', 'rolled_back'].includes(state)) {
        observedPlatformRead.current = ++platformRead.current
        latestPlatform.current = platformStatusFromApply(latestPlatform.current, body)
        setPlatform(current => platformStatusFromApply(current, body))
        await refreshPlatform({ preserveCurrentOnFailure: true })
        if (state === 'conflict' || state === 'rolled_back') {
          if (body?.error) setError(body.error)
          const resolver = state === 'conflict' && body.resolver_target_sha === plan.target_sha && body.resolver_episode
            ? { target_sha: body.resolver_target_sha, resolver_episode: body.resolver_episode } : null
          return { ok: false, state, resolver }
        }
        return { ok: true, state }
      }
      setError('The update returned an unexpected result. Check its status before trying again.')
      return { ok: false, state }
    } catch (cause) {
      setError(cause.message || 'The update could not be confirmed.')
      setErrorCode(cause.code || '')
      const refused = cause.definitive || (kind === 'apply' && cause.applyNotStarted)
      if (!refused && kind === 'apply') {
        return await settleObservedApply(plan, progressBefore?.updated_at ?? null)
      }
      if (!refused) {
        setReconnect({ kind, plan, bootId: before?.bootId || '', requestedAt, previousOperationId })
        setError('The connection was interrupted. Checking whether your update started; no second request will be sent.')
      } else await refreshUpdateStatus({ preserveCurrentOnFailure: true })
      return { ok: false }
    } finally {
      pending.current = false
      setPhase('idle')
    }
  }

  // The Apply reply was lost, but the server finishes an admitted update anyway:
  // follow its progress record and return the same outcome the reply would have.
  async function settleObservedApply(plan, after) {
    setError('The connection was interrupted. Following the update on the server; no second request will be sent.')
    setErrorCode('')
    const outcome = await waitForApplyOutcome({
      planId: plan.plan_id, after, readProgress: readUpdateProgress, sleep: delay,
    })
    // Without the reply nothing projects this outcome onto Settings, so a failed
    // read must not leave the pre-Apply status (and its update action) in place.
    const status = await refreshPlatform()
    const result = observedApplyResult(outcome, status)
    setError(result.error)
    setErrorCode(result.errorCode)
    setCheckResult(result.notice)
    return { ok: result.ok, state: result.state }
  }

  async function restart(episode) {
    if (pending.current || busy) return
    pending.current = true
    setPhase('restarting'); clearError(); setSlow(false)
    const before = await health()
    try {
      await responseBody(await (episode ? api.platform.restart(episode) : api.admin.restart()))
      setReconnect({ kind: 'restart', bootId: before.bootId })
    } catch (cause) {
      publishFailure({
        error: cause.message || 'The restart could not be confirmed. Check its status before trying again.',
        kind: episode ? 'update-restart' : 'maintenance-restart',
      })
      if (!cause.definitive) setReconnect({ kind: 'restart', bootId: before.bootId })
      else if (cause.code === 'update_plan_stale' || cause.code === 'platform_update_in_progress'
        || cause.code === 'reviewed_restart_in_progress') {
        setErrorCode(cause.code)
        await refreshPlatform()
        setPhase('idle')
      } else {
        const finish = platform?.unfinished_update
        if (episode && finish?.restart_episode === episode) setRefusedRestartEpisode(episode)
        setPhase('idle')
      }
    } finally { pending.current = false }
  }

  // Open a known resolver without a write. Starting or resuming is a separate
  // explicit click, including when a preview proved the bound chat was deleted.
  function captureParkRequest(preview) {
    const scope = activeScope.current
    const context = {
      stage: preview.selectedRepairStage === undefined ? captureReviewStage() : preview.selectedRepairStage,
      reviewOnly: true, targetSha: preview.target_sha, operation: preview.operation,
    }
    return async () => {
      if (!scope || scope !== activeScope.current || pending.current || repairAdmissionBlock(context)) {
        throw new Error('The update or Settings visit changed. Recheck status before starting a resolver.')
      }
      const parkRequest = { scope, read: platformRead.current }
      const parked = await responseBody(await api.platform.parkForAgent({
        plan_id: preview.plan_id, current_sha: preview.current_sha,
        target_sha: preview.target_sha, image_digest: preview.image_digest,
      }))
      if (parked?.stage !== 'resolve' || parked.target_sha !== preview.target_sha
        || parked.resolver_target_sha !== preview.target_sha || !parked.resolver_episode) {
        throw new Error('Möbius didn’t confirm the reviewed update. Recheck before starting a resolver.')
      }
      return { parked, parkRequest }
    }
  }

  async function openResolver({ resume = false, selectedAgent, parked, parkRequest, expectedResolver } = {}) {
    if (pending.current || busy) return null
    const scope = activeScope.current
    if (!scope || (!parked && !canContinueReview())) return null
    let parkedResolverId
    if (parked) {
      if (parkRequest?.scope !== scope) return null
      if (observedPlatformRead.current > parkRequest.read) {
        const matchesPark = () => {
          const observed = latestPlatform.current
          return sourceVerified() && observed?.state === 'conflict'
            && observed.unfinished_update?.target_sha === parked.target_sha
            && sameResolverEpisode(resolverEpisode(observed), {
              target_sha: parked.resolver_target_sha, resolver_episode: parked.resolver_episode,
            })
        }
        // A GET may have started after Park was sent but read before it
        // committed. Resolve the disagreement with a read after its reply.
        if (!matchesPark()) await refreshPlatform({ preserveCurrentOnFailure: true })
        if (scope !== activeScope.current || pending.current || !matchesPark()) return null
        parkedResolverId = latestPlatform.current.conflict_chat_id
      } else {
        // Reads already in flight when Park began cannot describe the
        // accepted transition; invalidate them before continuing.
        observedPlatformRead.current = ++platformRead.current
        setConfirmedResolver(null)
        setRepairStatusUnverified(false)
        verifiedPlatformScope.current = scope
        publishPlatform(current => ({ ...current, state: 'conflict', available: false,
          conflict_chat_id: null, status_unavailable: false, unfinished_update: parked }))
      }
    }
    const selected = latestPlatform.current
    const fromCard = !parked && expectedResolver === undefined
    // A card click refers to the episode and chat from its render, even when
    // a status read has already published a different conflict to the ref.
    // Park uses its confirmed transition; an Apply dialog supplies its own pin.
    const expected = parked ? resolverEpisode(selected)
      : fromCard ? resolverEpisode(platform) : expectedResolver
    if (!fromCard && !parked
      && (!sourceVerified() || !sameResolverEpisode(expected, resolverEpisode(selected)))) return null
    const chatId = parked ? parkedResolverId : fromCard ? boundResolverId : selected.conflict_chat_id
    const previousId = chatId === unavailableChatId ? chatId : null
    const existing = !previousId && chatId
    if (existing && !resume) return existing
    const canWrite = () => {
      const current = latestPlatform.current
      return scope === activeScope.current && sourceVerified() && deploymentVerified()
        && canContinueReview() && !rebuildIsActive(latestRebuild.current)
        && sameResolverEpisode(expected, resolverEpisode(current))
        && (chatId ?? null) === (current?.conflict_chat_id ?? null)
    }
    if (!canWrite()) return null
    pending.current = true
    try {
      const agent = existing ? null : selectedAgent?.model ? selectedAgent : await chooseAgent()
      if ((!existing && !agent) || !canWrite()) return null
      setPhase('resolving'); clearError()
      try {
        const body = await responseBody(await api.platform.conflictResolverChat({
          ...expected,
          ...(resume ? { resume: true } : {}), ...(agent ? { agent } : {}),
        }))
        if (body?.chat_id) {
          if (scope !== activeScope.current || !resolverIsCurrent(selected, latestPlatform.current, body.chat_id, previousId)) return null
          // The POST itself confirmed a binding. Reopen it without writing
          // while waiting for the follow-up status, invalidating older GETs.
          ++platformRead.current
          setConfirmedResolver({ id: body.chat_id, previousId, target: resolverTarget(selected), episode: expected.resolver_episode })
          return body.chat_id
        }
        setError('Möbius did not return a repair chat. Check the update status before trying again.')
      } finally {
        // Even a refused or incomplete reply may mean the server's state
        // moved. Only read it; never automatically repeat the request.
        void refreshPlatform({ preserveCurrentOnFailure: true })
      }
    } catch (cause) {
      setError(cause.message || (resume ? 'Could not resume this update.' : 'Could not open the repair chat.'))
    } finally { pending.current = false; setPhase('idle') }
    return null
  }
  const resolve = options => openResolver(options)
  const resume = () => openResolver({ resume: true })

  async function clearLegacyConflict(episode) {
    if (pending.current || busy || !episode || !sourceVerified()
      || episode !== latestPlatform.current?.clearable_legacy_episode) return
    pending.current = true
    setPhase('cancelling'); clearError()
    try {
      await responseBody(await apiFetch(`/platform/unfinished-update?legacy_episode=${encodeURIComponent(episode)}`, { method: 'DELETE' }))
    } catch (cause) {
      setError(cause.message || 'Could not clear this old update record.')
    } finally {
      await refreshPlatform()
      pending.current = false; setPhase('idle')
    }
  }

  // Cancel the candidate displayed at the click, not whichever one the
  // server or a concurrent status refresh sees next.
  async function cancel(episode) {
    if (pending.current || busy) return false
    pending.current = true
    setPhase('cancelling'); clearError()
    try {
      if (!episode || !sourceVerified()
        || latestPlatform.current?.unfinished_update?.cancel_episode !== episode
        || !latestPlatform.current.unfinished_update.cancellable) {
        setError('The update waiting to finish could not be verified. Check its status before cancelling.')
        return false
      }
      const response = await api.platform.cancelUnfinishedUpdate(episode)
      if (!response.ok) await responseBody(response)
      if (response.status !== 204) {
        throw new Error('Could not confirm cancellation. Check the update status before trying again.')
      }
      // The reply proves only this episode was discarded, not what followed
      // it. Retire its controls even if the status refresh is unavailable,
      // and never paint an older in-flight read over the confirmed discard.
      if (latestPlatform.current?.unfinished_update?.cancel_episode === episode) {
        observedPlatformRead.current = ++platformRead.current
        setConfirmedResolver(null)
        setRepairStatusUnverified(true)
        publishPlatform(platformStatusUnavailable({
          ...latestPlatform.current,
          unfinished_update: null,
          conflict_chat_id: null,
          newer_updates_available: false,
        }))
      }
      return true
    } catch (cause) {
      setError(cause.message || 'Could not cancel this update.')
      return false
    } finally {
      await refreshPlatform()
      pending.current = false; setPhase('idle')
    }
  }

  // The owner's decision to keep a new container whose replacement can no
  // longer be confirmed; the server allows it only while that container runs
  // the update.
  async function keepSettling() {
    if (pending.current || busy) return
    pending.current = true
    setPhase('cancelling'); clearError()
    try {
      await responseBody(await api.platform.keepSettlingUpdate())
      await refreshPlatform()
    } catch (cause) { setError(cause.message || 'Could not keep this version.') }
    finally { pending.current = false; setPhase('idle') }
  }

  // Withdraw a queued host request the replacement helper never claimed. The
  // helper renames request.json before acting, so this never interrupts an
  // in-flight replacement; it clears the block that refuses a retry.
  async function withdrawHostRequest() {
    if (pending.current) return
    pending.current = true
    setPhase('cancelling'); clearError()
    try {
      const body = await responseBody(await api.admin.withdrawRebuildRequest())
      if (body && typeof body.state === 'string') {
        ++rebuildRead.current
        publishRebuild(body)
      }
      await refreshPlatform()
    } catch (cause) { setError(cause.message || 'Could not withdraw this request.') }
    finally { pending.current = false; setPhase('idle') }
  }

  const currentTarget = currentReviewTarget(platform, repairPreview?.operation)
  const finish = platform?.unfinished_update
  // Once this exact Apply target is installed and the server is offering
  // replacement, the old Apply error no longer describes the next step.
  // Leave replacement errors and the live rebuild status independent.
  const appliedBeforeReplacement = failedUpdate?.kind === 'apply' && !platform?.status_unavailable
    && finish?.stage === 'finish' && finish.action === 'replace'
    && finish.target_sha === failedUpdate.preview.target_sha
    && platform.installed_release_sha === finish.target_sha
  const currentRepairPreview = !appliedBeforeReplacement && repairPreview?.target_sha
    && currentTarget === repairPreview.target_sha ? repairPreview : null
  const restartRefused = !!(refusedRestartEpisode && finish?.stage === 'finish'
    && finish.action === 'restart' && finish.restart_episode === refusedRestartEpisode)
  const obsoleteReviewError = appliedBeforeReplacement
    || !!(refusedRestartEpisode && !restartRefused)
    || !!(failedUpdate && currentTarget && currentTarget !== failedUpdate.preview.target_sha)

  return {
    platform, cachedPlatform, rebuild, version: versionQuery.data, phase, busy, error, errorCode, failure, checkResult,
    progress, reconnecting: !!reconnect, slow, check, execute, restart, resolve, resume, cancel,
    withdrawHostRequest, keepSettling, clearError, chooseAgent, refreshUpdateStatus,
    recheckRepairStatus, repairAdmissionBlock, appliedResolverBlock, resolverNeedsRecheck, resolverWriteNeedsRecheck, resolverStatusUnverified, captureParkRequest, captureReviewStage, clearLegacyConflict,
    beginRepairAdmission, pendingRepairs, canContinueReview, forgetRepairChat, repairPreview: currentRepairPreview, repair: currentRepair, obsoleteReviewError, restartRefused, resolverChatMissing, boundResolverId, unavailableChatId, activationTarget,
  }
}
