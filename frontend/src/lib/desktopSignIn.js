import { api, getToken, setToken } from '../api/client.js'


// The desktop app injects a one-use pass on the workspace's own top-level page
// just before it loads, under this global. It is opaque and short-lived; the
// shell spends it for a session and then drops it.
export const DESKTOP_SIGN_IN_PASS = '__mobiusDesktopSignIn'


/**
 * Redeem the desktop app's one-use sign-in pass before React chooses setup,
 * login, or shell. A locally hosted workspace is its own Möbius, so without
 * this it would ask the owner to sign in again on every open even though the
 * desktop app already knows who they are. No-ops everywhere else: the pass
 * exists only in the desktop app's workspace window.
 */
export async function redeemDesktopSignIn({
  windowTarget = typeof window !== 'undefined' ? window : undefined,
  hasToken = () => Boolean(getToken()),
  redeem = (pass) => api.auth.desktopSignIn.redeem(pass),
  saveToken = setToken,
} = {}) {
  const pass = windowTarget && windowTarget[DESKTOP_SIGN_IN_PASS]
  if (typeof pass !== 'string' || !pass || hasToken()) return false
  try {
    const response = await redeem(pass)
    if (!response.ok) return false
    const data = await response.json()
    if (!data?.access_token) return false
    saveToken(data.access_token)
    return true
  } catch {
    return false
  } finally {
    // Spend-once: never leave the pass sitting on the page for later scripts,
    // whether it redeemed or not.
    try { delete windowTarget[DESKTOP_SIGN_IN_PASS] } catch { /* ignore */ }
  }
}
