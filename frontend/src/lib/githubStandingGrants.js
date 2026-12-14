/* The owner's standing approval for their own reviewed pull requests: list, allow, turn off, and the words for each action taken under it. */
import { apiFetch } from '../api/client.js'

// The routes live here rather than in api/client.js so they load with the lazy Settings panel, not the first paint.
export const standingGrantsApi = {
  list: () => apiFetch('/github/standing-grants'),
  allow: repoOwner => apiFetch('/github/standing-grants', { method: 'POST', body: JSON.stringify({ repo_owner: repoOwner }) }),
  revoke: grantId => apiFetch(`/github/standing-grants/${encodeURIComponent(grantId)}`, { method: 'DELETE' }),
}

const GITHUB_NAME = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$/

async function call(request, fallback) {
  const response = await request()
  const body = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(typeof body?.detail === 'string' && body.detail.trim() ? body.detail.trim() : fallback)
  return body
}

/** The organization name as typed, trimmed and lowercased, or '' when it is not a GitHub name. */
export function organizationName(value) {
  const name = String(value || '').trim().replace(/^@/, '')
  return GITHUB_NAME.test(name) ? name.toLowerCase() : ''
}

export async function fetchStandingGrants() {
  const body = await call(() => standingGrantsApi.list(), 'Could not read your standing approvals.')
  return { grants: Array.isArray(body.grants) ? body.grants : [], uses: Array.isArray(body.uses) ? body.uses : [] }
}

export const allowStandingGrant = repoOwner =>
  call(() => standingGrantsApi.allow(repoOwner), 'Could not turn this on.')

export const revokeStandingGrant = grantId =>
  call(() => standingGrantsApi.revoke(grantId), 'Could not turn this off.')

const DONE = { merge: 'Merged', ready: 'Opened for review', 'repair-push': 'Pushed a repair to' }
const ATTEMPT = { merge: 'Merge of', ready: 'Opening for review of', 'repair-push': 'Repair push to' }
const OUTCOMES = { applying: 'in progress', refused: 'refused, nothing sent', unconfirmed: 'not confirmed, check GitHub' }

/** One line for an action an agent took under the grant. */
export function describeUse(use) {
  const pull = `${use.repo}#${use.number} at ${String(use.head_sha || '').slice(0, 7)}`
  if (use.state === 'done') {
    return `${use.action === 'merge' && use.detail === 'queued' ? 'Queued to merge' : DONE[use.action] || use.action} ${pull}`
  }
  return `${ATTEMPT[use.action] || use.action} ${pull} (${OUTCOMES[use.state] || use.state})`
}
