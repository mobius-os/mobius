import { api, getToken, setToken } from '../api/client.js'


// The desktop app injects a one-use pass on the workspace's own top-level page
// just before it loads, under this global. It is opaque and short-lived; the
// shell spends it for a session and then drops it.
export const DESKTOP_SIGN_IN_PASS = '__mobiusDesktopSignIn'


// One deadline for the whole exchange, request and response body together.
// React waits on it before choosing setup, login, or shell, so a stalled
// answer must fall back to manual sign-in rather than hold the boot open.
export const DESKTOP_SIGN_IN_TIMEOUT_MS = 5000


/**
 * Redeem the desktop app's one-use sign-in pass before React chooses setup,
 * login, or shell. A locally hosted workspace is its own Möbius, so without
 * this it would ask the owner to sign in again on every open even though the
 * desktop app already knows who they are. No-ops everywhere else: the pass
 * exists only in the desktop app's workspace window.
 *
 * Bounded: past `timeoutMs` it resolves false (the owner signs in by hand),
 * aborts the request, and ignores any answer that arrives later, so a late
 * response can never save a session behind the sign-in screen.
 */
export async function redeemDesktopSignIn({
  windowTarget = typeof window !== 'undefined' ? window : undefined,
  hasToken = () => Boolean(getToken()),
  redeem = (pass, { signal }) => api.auth.desktopSignIn.redeem(pass, { signal }),
  saveToken = setToken,
  timeoutMs = DESKTOP_SIGN_IN_TIMEOUT_MS,
} = {}) {
  const pass = windowTarget && windowTarget[DESKTOP_SIGN_IN_PASS]
  if (typeof pass !== 'string' || !pass || hasToken()) return false
  // Spend-once: never leave the pass sitting on the page for later scripts,
  // whether it redeems, fails, or times out.
  try { delete windowTarget[DESKTOP_SIGN_IN_PASS] } catch { /* ignore */ }

  const controller = new AbortController()
  let expired = false
  let timer
  const deadline = new Promise((resolve) => {
    timer = setTimeout(() => {
      expired = true
      controller.abort()
      resolve(false)
    }, timeoutMs)
  })
  const exchange = (async () => {
    const response = await redeem(pass, { signal: controller.signal })
    if (expired || !response.ok) return false
    const data = await response.json()
    if (expired || !data?.access_token) return false
    saveToken(data.access_token)
    return true
  })().catch(() => false)
  try {
    return await Promise.race([exchange, deadline])
  } finally {
    clearTimeout(timer)
  }
}
