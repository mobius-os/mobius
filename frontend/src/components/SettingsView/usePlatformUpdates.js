/** Owns update requests and reconnects; durable rebuild state stays with its controller. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { platformStatusQueries, platformVersionQueries, versionQueries } from '../../hooks/queries.js'
import { rebuildIsActive, rebuildRequestOutcome } from '../../lib/containerRebuild.js'
import { isCurrentApplyProgress, observedApplyResult, waitForApplyOutcome } from '../../lib/platformApplyObservation.js'
import { platformStatusFromApply, platformStatusUnavailable } from '../../lib/platformUpdateState.js'
import { restartCanReload, restartPollDecision } from '../../lib/restartReadiness.js'
import { inspectShellUpdate, releaseWaitingShellUpdate } from '../../lib/shellUpdate.js'

async function responseBody(response) {
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = body?.detail
    const error = new Error(body?.error || detail?.message || (typeof detail === 'string' && detail)
      || body?.message || 'Möbius could not complete this request. Try again.')
    error.code = detail?.code || ''
    error.reason = detail?.reason || ''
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

export default function usePlatformUpdates({ active, refreshToken, onOpenChat, chooseAgent }) {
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
  const [phase, setPhase] = useState('idle')
  const [error, setError] = useState('')
  const [errorCode, setErrorCode] = useState('')
  const [checkResult, setCheckResult] = useState('')
  // What a still-running request is doing after its reply was lost. It is
  // progress, never a failure: error is what offers repair.
  const [notice, setNotice] = useState('')
  const [progress, setProgress] = useState(null)
  const [reconnect, setReconnect] = useState(null)
  const [slow, setSlow] = useState(false)
  const pending = useRef(false)
  // The Apply this hook started: its plan and the progress timestamp read just
  // before it was sent (undefined until that read returns). Progress shown in
  // the row must be this run's, never an earlier run's record.
  const applyRun = useRef(null)
  const busy = phase !== 'idle' || rebuildIsActive(rebuild) || !!reconnect

  // An attempt's error lasts while the update stays in the state it was reported
  // in: the first status read after it. Once a later read finds other work moved
  // the update on, it would sit under a reason it no longer explains. Failing to
  // read, or finding nothing changed, keeps it.
  const errorState = useRef(null)
  useEffect(() => { errorState.current = null }, [error, errorCode])

  const refreshPlatform = useCallback(async ({ preserveCurrentOnFailure = false } = {}) => {
    try {
      const body = await responseBody(await api.platform.status())
      if (!body || typeof body.state !== 'string') throw new Error('Unreadable update status')
      setPlatform(body)
      cachePlatform(body)
      const state = JSON.stringify([
        body.state, body.contained_upstream_sha, body.unfinished_update?.target_sha,
      ])
      if (errorState.current === null) errorState.current = state
      else if (errorState.current !== state && !pending.current) { setError(''); setErrorCode('') }
      return body
    } catch (cause) {
      if (!preserveCurrentOnFailure) {
        setPlatform(current => platformStatusUnavailable(current, { code: cause?.code || '', message: cause?.message || '' }))
      }
      return null
    }
  }, [cachePlatform])

  const refreshRebuild = useCallback(async () => {
    try {
      const body = await responseBody(await api.admin.rebuildStatus())
      if (!body || typeof body.state !== 'string') throw new Error('Unreadable container status')
      setRebuild(body)
      return body
    } catch {
      // Keep the durable job visible during the expected cutover disconnect.
      setRebuild(current => ({ ...current, status_unavailable: true }))
      return null
    }
  }, [])

  useEffect(() => {
    if (!active) return
    refreshPlatform()
    refreshRebuild()
  }, [active, refreshToken, refreshPlatform, refreshRebuild])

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
    function settled() { setReconnect(null); setNotice(''); setPhase('idle'); refreshPlatform() }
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
        const run = applyRun.current
        if (!cancelled && run?.after !== undefined && isCurrentApplyProgress(body, run)) setProgress(body)
      } catch { /* Explanatory progress never replaces the mutation's outcome. */ }
      if (!cancelled) timer = window.setTimeout(poll, 500)
    }
    poll()
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [phase])

  async function check() {
    if (pending.current || busy) return
    pending.current = true
    setPhase('checking'); setError(''); setErrorCode(''); setNotice(''); setCheckResult('')
    const results = await Promise.allSettled([
      (async () => {
        const body = await responseBody(await api.platform.check())
        setPlatform(body)
        cachePlatform(body)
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
      const cause = results[0].reason
      setPlatform(current => platformStatusUnavailable(current, { code: cause?.code || '', message: cause?.message || '' }))
    }
    void platformVersionQueries.checked(queryClient)
    const failure = results.find(result => result.status === 'rejected')
    setCheckResult(failure ? 'Couldn’t finish checking. Try again.' : 'Checked just now')
    await refreshRebuild()
    pending.current = false
    setPhase('idle')
    return results[0].status === 'fulfilled' ? results[0].value : null
  }

  async function execute(plan, kind) {
    // The review has already closed, so the row says why nothing started.
    if (pending.current || busy) {
      setNotice('This update did not start because another update action is still running. Review it again once that finishes.')
      return { ok: false }
    }
    pending.current = true
    applyRun.current = kind === 'apply' ? { planId: plan.plan_id, after: undefined } : null
    setPhase(kind === 'rebuild' ? 'rebuilding' : 'applying')
    setError(''); setErrorCode(''); setNotice(''); setProgress(null); setCheckResult('')
    const requestedAt = Date.now()
    const previousOperationId = rebuild?.operation_id
    const before = kind === 'rebuild' ? await health() : null
    const progressBefore = kind === 'apply' ? await readUpdateProgress().catch(() => null) : null
    if (kind === 'apply') applyRun.current = { planId: plan.plan_id, after: progressBefore?.updated_at ?? null }
    try {
      const body = await responseBody(await (kind === 'rebuild'
        ? api.platform.rebuild(plan) : api.platform.apply(plan)))
      if (kind === 'rebuild' && body?.state !== 'conflict' && (body?.state !== 'rolled_back' || body?.supported !== undefined)) {
        setRebuild(body)
        const outcome = rebuildRequestOutcome(body, { reviewedUpdate: true })
        if (outcome.cutoverAccepted) setReconnect({ kind: 'rebuild', bootId: before.bootId, plan, requestedAt, previousOperationId })
        if (outcome.alreadyCurrent) await refreshPlatform()
        if (!outcome.accepted) setError(body?.error || body?.message || 'The update could not finish.')
        return { ok: outcome.accepted, state: body?.state }
      }
      const state = body?.state
      if (['restart_needed', 'activation_needed', 'up_to_date', 'conflict', 'rolled_back'].includes(state)) {
        setPlatform(current => platformStatusFromApply(current, body))
        await refreshPlatform({ preserveCurrentOnFailure: true })
        if (state === 'conflict' || state === 'rolled_back') {
          if (body?.error) setError(body.error)
          return { ok: false, state }
        }
        return { ok: true, state }
      }
      setError('The update returned an unexpected result. Check its status before trying again.')
      return { ok: false, state }
    } catch (cause) {
      if (!cause.definitive && kind === 'apply') {
        return await settleObservedApply(plan, progressBefore?.updated_at ?? null)
      }
      if (!cause.definitive) {
        setReconnect({ kind, plan, bootId: before?.bootId || '', requestedAt, previousOperationId })
        setNotice('The connection was interrupted. Checking whether your update started; no second request will be sent.')
        return { ok: false }
      }
      setError(cause.message || 'The update could not be confirmed.')
      setErrorCode(cause.code || '')
      await Promise.all([
        refreshPlatform({ preserveCurrentOnFailure: true }),
        refreshRebuild(),
      ])
      return { ok: false }
    } finally {
      pending.current = false
      setPhase('idle')
    }
  }

  // The Apply reply was lost, but the server finishes an admitted update anyway:
  // follow its progress record and return the same outcome the reply would have.
  async function settleObservedApply(plan, after) {
    setNotice('The connection was interrupted. Following the update on the server; no second request will be sent.')
    const outcome = await waitForApplyOutcome({
      planId: plan.plan_id, after, readProgress: readUpdateProgress, sleep: delay,
    })
    // Without the reply nothing projects this outcome onto Settings, so a failed
    // read must not leave the pre-Apply status (and its update action) in place.
    const status = await refreshPlatform()
    const result = observedApplyResult(outcome, status)
    setNotice('')
    setError(result.error)
    setErrorCode(result.errorCode)
    setCheckResult(result.notice)
    return { ok: result.ok, state: result.state }
  }

  async function restart() {
    if (pending.current || busy) return
    pending.current = true
    setPhase('restarting'); setError(''); setErrorCode(''); setSlow(false)
    const before = await health()
    try {
      await responseBody(await api.admin.restart())
      setReconnect({ kind: 'restart', bootId: before.bootId })
    } catch (cause) {
      setError(cause.message || 'The restart could not be confirmed. Check its status before trying again.')
      // The refusal's reason (``platform_source_off_main``) names which
      // refusal Settings may show word for word beside the repair action.
      setErrorCode(cause.reason || cause.code || '')
      if (!cause.definitive) setReconnect({ kind: 'restart', bootId: before.bootId })
      else setPhase('idle')
    } finally { pending.current = false }
  }

  // Return the confirmed chat to the caller; refreshing status must not
  // delay showing a chat that already exists. A Settings that cannot open a
  // chat does not start a repair it could never show.
  async function resolve(selectedAgent) {
    if (pending.current || busy || !onOpenChat) return null
    if (platform?.conflict_chat_id) return platform.conflict_chat_id
    pending.current = true
    try {
      const agent = selectedAgent?.model ? selectedAgent : await chooseAgent()
      if (!agent) return null
      setPhase('resolving'); setError('')
      const body = await responseBody(await api.platform.conflictResolverChat({ agent }))
      void refreshPlatform({ preserveCurrentOnFailure: true })
      if (body?.chat_id) return body.chat_id
      setError('Möbius did not return a repair chat. Check the update status before trying again.')
    } catch (cause) { setError(cause.message || 'Could not open the repair chat.') }
    finally { pending.current = false; setPhase('idle') }
    return null
  }

  // A stalled resolver gets a new turn in its chat, or a new chat when it is gone.
  async function resume() {
    if (pending.current || busy) return null
    pending.current = true
    try {
      // An existing update keeps its owning chat and agent across recovery.
      const agent = platform?.conflict_chat_id ? null : await chooseAgent()
      if (!platform?.conflict_chat_id && !agent) return null
      setPhase('resolving'); setError('')
      const body = await responseBody(await api.platform.conflictResolverChat({ resume: true, ...(agent ? { agent } : {}) }))
      void refreshPlatform({ preserveCurrentOnFailure: true })
      if (body?.chat_id) return body.chat_id
      setError('Möbius did not return a repair chat. Check the update status before trying again.')
    } catch (cause) { setError(cause.message || 'Could not resume this update.') }
    finally { pending.current = false; setPhase('idle') }
    return null
  }

  // Until an update is swapped in the live source is untouched, so dropping it
  // is always safe; it is the exit from a resolver that cannot finish.
  async function cancel() {
    if (pending.current || busy) return false
    pending.current = true
    setPhase('cancelling'); setError('')
    try {
      await responseBody(await api.platform.cancelUnfinishedUpdate())
      await refreshPlatform()
      return true
    } catch (cause) { setError(cause.message || 'Could not cancel this update.'); return false }
    finally { pending.current = false; setPhase('idle') }
  }

  // The owner's decision to keep a new container whose replacement can no
  // longer be confirmed; the server allows it only while that container runs
  // the update.
  async function keepSettling() {
    if (pending.current || busy) return
    pending.current = true
    setPhase('cancelling'); setError('')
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
    setPhase('cancelling'); setError(''); setErrorCode('')
    try {
      const body = await responseBody(await api.admin.withdrawRebuildRequest())
      if (body && typeof body.state === 'string') setRebuild(body)
      await refreshPlatform()
    } catch (cause) { setError(cause.message || 'Could not withdraw this request.') }
    finally { pending.current = false; setPhase('idle') }
  }

  // A new review or restart leaves the last attempt's message behind.
  const clearError = useCallback(() => { setError(''); setErrorCode(''); setNotice('') }, [])

  return {
    platform, cachedPlatform, rebuild, version: versionQuery.data, phase, busy, error, errorCode, notice, checkResult,
    progress, reconnecting: !!reconnect, slow, check, execute, restart, resolve, resume, cancel,
    withdrawHostRequest, keepSettling, clearError, chooseAgent, refreshStatus: refreshPlatform,
  }
}
