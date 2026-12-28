/**
 * A controller that also aborts, with their reason, when any of `signals`
 * does. Missing signals are skipped; `release` stops following them, so a
 * long-lived signal keeps no listener. Not AbortSignal.any: iOS has it only
 * from 17.4.
 */
export function followAborts(signals) {
  const controller = new AbortController()
  const releases = signals.filter(Boolean).map(signal => {
    const relay = () => controller.abort(signal.reason)
    if (signal.aborted) relay()
    signal.addEventListener('abort', relay)
    return () => signal.removeEventListener('abort', relay)
  })
  return { controller, release: () => releases.forEach(stop => stop()) }
}
