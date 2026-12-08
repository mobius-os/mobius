/* A connected service's permission card (a saved question card the server marks
   with `sign_in`): the owner's Allow opens the provider's sign-in for that
   permission. The window opens inside the Submit click, so the browser allows it,
   and goes to the sign-in once the answer is saved. */
import { api } from '../api/client.js'

const SIGN_IN = 'sign_in'
const ALLOW = 'Allow'

/** The sign-in id of a permission card, or null for any other card. */
export function permissionSignIn(questions) {
  const id = questions?.[0]?.[SIGN_IN]
  return typeof id === 'string' && id ? id : null
}

// Google's window closes itself after the sign-in; the owner may also close it
// without finishing. Either way the waiting call is told, so it never waits on
// a window that is gone (a finished sign-in is already saved by then).
function reportWhenClosed(popup, signInId) {
  const timer = window.setInterval(() => {
    if (!popup.closed) return
    window.clearInterval(timer)
    void api.connectorConfirmations.signInClosed(signInId, { timeoutMs: 20_000 }).catch(() => {})
  }, 500)
}

/** Wrap a card's answer handler so Allow also opens the permission's sign-in. */
export function withPermissionSignIn(onAnswer, signInId, questions) {
  return (text, answers, ...rest) => {
    const allowed = answers?.[questions[0].question] === ALLOW
    const popup = allowed ? window.open('', 'mobius-permission-sign-in', 'popup,width=520,height=720') : null
    const result = onAnswer(text, answers, ...rest)
    if (allowed) {
      void Promise.resolve(result).then(async accepted => {
        if (accepted === false) { popup?.close(); return }
        const response = await api.connectorConfirmations.signIn(signInId, { timeoutMs: 20_000 })
        const body = await response.json().catch(() => ({}))
        if (!response.ok || !body?.authorize_url) { popup?.close(); return }
        if (popup && !popup.closed) {
          popup.location.href = body.authorize_url
          reportWhenClosed(popup, signInId)
        } else {
          window.open(body.authorize_url, '_blank', 'noopener')
        }
      }).catch(() => popup?.close())
    }
    return result
  }
}
