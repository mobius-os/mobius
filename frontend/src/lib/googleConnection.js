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

export const anyConnected = status => status.services.some(service => service.connected)

/** A sign-in finished since `before`: one sign-in stamps every service it connected. */
export const signInCompleted = (status, before) => status.services.some(service => (
  service.connected && service.signedInAt !== before?.services.find(prior => prior.key === service.key)?.signedInAt
))

export const APPROVAL_RULES_KEY = ['connector-confirmations', 'rules']

// What the owner reads for each tool Google holds for their OK.
const TOOL_LABELS = {
  send_message: 'Send email',
  reply: 'Reply to email',
  forward: 'Forward email',
  create_event: 'Create meeting',
  update_event: 'Change meeting',
  delete_event: 'Delete meeting',
}
export const toolLabel = tool => TOOL_LABELS[tool] || tool.replace(/_/g, ' ')

/** Each app whose chats may use Gmail or Calendar, with its automatic approval rules. */
export async function fetchApprovalRules() {
  const body = await call(options => api.connectorConfirmations.rules(options), 'Could not load automatic approvals.')
  return Array.isArray(body.apps) ? body.apps : []
}

/** Every held tool of one app, as rules: `[{ service, tool, enabled }]`. */
export const appRules = app => app.services.flatMap(service => service.tools.map(({ tool, enabled }) => ({ service: service.service, tool, enabled })))

/** Turn an app's listed rules on or off together; resolves with every app's rules. */
export async function setApprovalRules({ appId, rules, enabled }) {
  const body = await call(options => api.connectorConfirmations.setRules({
    app_id: appId, rules: rules.map(({ service, tool }) => ({ service, tool })), enabled,
  }, options), 'Could not change the automatic approval.')
  return Array.isArray(body.apps) ? body.apps : []
}
