/* Settings › Google: read the one Google connection (Gmail, Calendar, Drive), start its single sign-in, disconnect. */
import { api } from '../api/client.js'

const REQUEST_TIMEOUT_MS = 60_000

export const GOOGLE_STATUS_KEY = ['google-connection', 'status']
// Where the owner reviews or removes Möbius's access on Google's side.
export const GOOGLE_ACCOUNT_CONNECTIONS_URL = 'https://myaccount.google.com/connections'

async function call(request, fallback) {
  const response = await request({ timeoutMs: REQUEST_TIMEOUT_MS })
  const body = await response.json().catch(() => ({}))
  if (!response.ok) {
    throw new Error(typeof body?.detail === 'string' && body.detail.trim() ? body.detail.trim() : fallback)
  }
  return body
}

function statusFrom(body) {
  const services = Object.entries(body.services || {}).map(([key, raw]) => ({
    key,
    name: raw.name || key,
    connected: !!raw.connected,
    notGranted: Array.isArray(raw.not_granted) ? raw.not_granted : [],
    detail: raw.detail || '',
    signedInAt: raw.signed_in_at || null,
  }))
  return {
    redirectUri: body.redirect_uri || '',
    setupUrl: body.setup_url || '',
    clientId: body.client_id || '',
    // The Settings › Keys entry holding the client, when one is saved.
    clientKey: body.client_key || '',
    // The name the client is saved under in Settings › Keys.
    vaultKey: body.vault_key || 'Google',
    // Locked with the vault password: usable only while unlocked (clientOpen).
    clientLocked: !!body.client_locked,
    clientOpen: body.client_open !== false,
    account: body.account || '',
    services,
  }
}

export async function fetchGoogleConnection() {
  return statusFrom(await call(options => api.googleConnection.status(options), 'Could not check Google.'))
}

/** Save the client (secret optional once saved); resolves with Google's sign-in address and the new status. */
export async function connectGoogle({ clientId, clientSecret }) {
  const body = await call(options => api.googleConnection.connect({
    client_id: clientId, client_secret: clientSecret,
  }, options), 'Could not start Google sign-in.')
  return { authorizeUrl: body.authorize_url, status: statusFrom(body) }
}

export async function disconnectGoogle() {
  return statusFrom(await call(options => api.googleConnection.disconnect(options), 'Could not disconnect Google.'))
}

export const GOOGLE_EMAIL_STYLE_KEY = ['google-connection', 'email-style']

/** The saved email-writing-style skill: { status: none | ready, content? }. */
export async function fetchEmailStyle() {
  return call(options => api.googleConnection.emailStyle(options), 'Could not check your email writing style.')
}

/** The guide as the owner reads it: without the skill's frontmatter, comments or the title Settings already shows. */
export const emailStyleGuideText = content => String(content || '')
  .replace(/^---\n[\s\S]*?\n---\n/, '')
  .replace(/<!--[\s\S]*?-->/g, '')
  .trim()
  .replace(/^# .*\n+/, '')

// The editable first messages of the chats that learn and update the guide; the owner sends them.
export const EMAIL_STYLE_LEARN_REQUEST = 'Learn how I write emails from the last 100 I sent, and save it as a skill named email-writing-style that agents read before writing any email for me. Include my greetings, sign-offs, punctuation and habits, the sentences I really use grouped by situation, and a few of my whole emails as examples. Skip quoted replies, forwards and anything an agent wrote.'
export const EMAIL_STYLE_UPDATE_REQUEST = 'Update my email-writing-style skill from the last 100 emails I sent. Keep what still fits, add sentences I really use, and show me what changed. Skip quoted replies, forwards and anything an agent wrote.'

export const anyConnected = status => status.services.some(service => service.connected)

/** A sign-in finished since `before`: one sign-in stamps every service it connected. */
export const signInCompleted = (status, before) => status.services.some(service => (
  service.connected && service.signedInAt !== before?.services.find(prior => prior.key === service.key)?.signedInAt
))
