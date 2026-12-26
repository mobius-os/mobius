// One request that the shell answers with a sheet of its own, drawn outside
// this frame. The frame only asks: `moebius:<name>` goes up with a request id,
// the shell acks a request it accepts, and `moebius:<name>-result` settles it.
//
// A shell tab that predates the request never answers it, and the promise would
// never settle. Only the wait for the ack is short; once acked, the owner may
// take as long as they like.
const ACK_TIMEOUT_MS = 3000
const UNANSWERED = 'Möbius did not answer. Reload Möbius, then try again.'

/** `{ ask(fields), _destroy() }`. `ask` resolves true when the owner finished
 *  the sheet and false when it was cancelled or taken away. */
export function makeShellSheet({ name, unansweredCode, failure }) {
  const pending = new Map()
  function settleWith(requestId, finish) {
    const settle = pending.get(requestId)
    if (!settle) return
    pending.delete(requestId)
    clearTimeout(settle.timer)
    finish(settle)
  }
  function onMessage(event) {
    if (event.source !== window.parent || event.origin !== window.location.origin) return
    const message = event.data
    if (message?.type === `moebius:${name}-ack`) {
      clearTimeout(pending.get(message.requestId)?.timer)
      return
    }
    if (message?.type !== `moebius:${name}-result`) return
    settleWith(message.requestId, (settle) => {
      if (message.ok) settle.resolve(true)
      else if (message.cancelled) settle.resolve(false)
      else settle.reject(Object.assign(new Error(message.error || failure),
        message.code ? { code: message.code } : {}))
    })
  }
  window.addEventListener('message', onMessage)
  return {
    ask(fields = {}) {
      const requestId = globalThis.crypto?.randomUUID?.()
        || `${name}-${Date.now()}-${Math.random().toString(36).slice(2)}`
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => settleWith(requestId, () => reject(
          Object.assign(new Error(UNANSWERED), { code: unansweredCode }))), ACK_TIMEOUT_MS)
        pending.set(requestId, { resolve, reject, timer })
        try {
          window.parent.postMessage({ ...fields, type: `moebius:${name}`, requestId }, '*')
        } catch (error) {
          settleWith(requestId, () => reject(error))
        }
      })
    },
    _destroy() {
      window.removeEventListener('message', onMessage)
      for (const settle of pending.values()) {
        clearTimeout(settle.timer)
        settle.resolve(false)
      }
      pending.clear()
    },
  }
}
