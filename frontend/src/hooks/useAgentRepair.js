import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  errorRecoveryFingerprint,
  readErrorRecoveryAttempt,
  runAgentRepair,
  writeRefreshedRecoveryAttempt,
} from '../lib/errorRecovery.js'

/**
 * "Ask the agent to fix it" for one failure of one surface: owns that
 * failure's entry in the shared recovery ledger, runs at most one repair at a
 * time, and hands the repair chat to its opener on success (by default
 * navigating to it).
 *
 * `fingerprint` names the failure. A crash surface passes the one it derived
 * from the error (null while nothing has failed: repair is then a no-op); a
 * surface with no crash to fingerprint (a degraded fallback) omits it and is
 * keyed by the surface alone. A new fingerprint reads its own
 * ledger entry. A bfcache restore re-reads it and drops any repair still in
 * flight: the navigation that repair was waiting on has been undone.
 * `markRefreshed` records a manual refresh so a still-broken reload escalates
 * to the agent.
 */
const passiveRetryStorage = {
  getItem: key => globalThis.sessionStorage.getItem(key),
  removeItem() {}, // Observing a blocker must not change another attempt.
}

export default function useAgentRepair({
  surfaceKey,
  fingerprint = errorRecoveryFingerprint(surfaceKey, surfaceKey, ''),
  prompt,
  repairTransport,
  admissionPending = false,
  legacySurfaceKey,
  legacyFingerprint = fingerprint,
}) {
  const readAttempt = useCallback(() => {
    if (!fingerprint) return null
    if (!legacySurfaceKey) return readErrorRecoveryAttempt({ surfaceKey, fingerprint })
    const storage = passiveRetryStorage
    return readErrorRecoveryAttempt({ storage, surfaceKey, fingerprint })
      || (legacyFingerprint ? readErrorRecoveryAttempt({ storage, surfaceKey: legacySurfaceKey, fingerprint: legacyFingerprint }) : null)
  }, [fingerprint, legacyFingerprint, legacySurfaceKey, surfaceKey])
  const stored = useMemo(() => readAttempt(), [readAttempt, admissionPending])
  // What the ledger holds for this failure since that read: the attempt a
  // running repair persisted, or the re-read after a bfcache restore.
  const [live, setLive] = useState(null)
  const attempt = live?.fingerprint === fingerprint ? live.attempt : stored
  const [repairActive, setRepairActive] = useState(false)
  const [startupError, setStartupError] = useState(null)
  const activeRunRef = useRef(null)
  const mountedRef = useRef(true)

  const cancel = useCallback(() => {
    const run = activeRunRef.current
    activeRunRef.current = null
    run?.controller.abort()
  }, [])

  // The explicitly opted-in admission may finish when its pane unmounts.
  // Never start from a detached action or hand a response back to its UI.
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      if (activeRunRef.current?.detachedAdmission) activeRunRef.current = null
      else cancel()
    }
  }, [cancel])

  useEffect(() => {
    if (!fingerprint) return undefined
    const onPageShow = (event) => {
      if (!event.persisted) return
      cancel()
      setLive({
        fingerprint, attempt: readAttempt(),
      })
      setRepairActive(false)
    }
    window.addEventListener('pageshow', onPageShow)
    return () => window.removeEventListener('pageshow', onPageShow)
  }, [cancel, fingerprint, readAttempt])

  const repair = useCallback(async ({ agent, archiveOnGoalComplete = false, settingsUpdateRepair = false, admission, onRepairReady } = {}) => {
    if (!mountedRef.current || !fingerprint || activeRunRef.current) {
      admission?.finish()
      return
    }
    const controller = new AbortController()
    const run = { controller, detachedAdmission: !!admission }
    activeRunRef.current = run
    setRepairActive(true)
    setStartupError(null)
    try {
      let client
      let base
      if (repairTransport) {
        ({ client, base } = repairTransport())
      } else {
        const module = await import('../api/client.js')
        client = module.api
        base = module.BASE
      }
      if (admission && !admission.isCurrent()) return
      // Creating the chat and sending its goal are separate network steps.
      // Status can change again before the second write is dispatched.
      const guarded = method => (...args) => {
        if (!admission.isCurrent()) throw new DOMException('The repair is no longer current.', 'AbortError')
        return client.chats[method](...args)
      }
      const result = await runAgentRepair({
        client: admission ? { chats: { create: guarded('create'), send: guarded('send') } } : client,
        base,
        surfaceKey,
        fingerprint,
        previousAttempt: admission ? readAttempt() || attempt : attempt,
        signal: controller.signal,
        onAttempt: next => {
          if (activeRunRef.current === run) setLive({ fingerprint, attempt: next })
        },
        prompt,
        agent,
        archiveOnGoalComplete,
        settingsUpdateRepair,
      })
      if (controller.signal.aborted) return
      const accepted = admission?.accept(result.chatId, fingerprint)
      if (accepted !== false && activeRunRef.current === run) {
        if (onRepairReady) onRepairReady(result.chatId, fingerprint)
        else window.location.assign(result.href)
      }
    } catch (error) {
      // Loading the client can fail before the shared runner records an attempt.
      if (activeRunRef.current === run && !controller.signal.aborted && error?.name !== 'AbortError') {
        setStartupError({ fingerprint, message: 'Couldn’t open the chat. Try again.' })
      }
    } finally {
      admission?.finish()
      if (activeRunRef.current === run) {
        activeRunRef.current = null
        setRepairActive(false)
      }
    }
  }, [attempt, fingerprint, prompt, readAttempt, repairTransport, surfaceKey])

  const markRefreshed = useCallback(() => {
    if (fingerprint) writeRefreshedRecoveryAttempt({ surfaceKey, fingerprint })
  }, [fingerprint, surfaceKey])

  return { attempt, repairActive, repair, markRefreshed, error: startupError?.fingerprint === fingerprint ? startupError.message : '' }
}
