/* Source-copy transport and fragment-only navigation keep sharing separate from live access. */
import { apiFetch, BASE, jsonOrThrow } from '../api/client.js'

export async function projectCopyRequest(path, { method = 'GET', body, signal } = {}) {
  const response = await apiFetch(`/project-copies${path}`, {
    method, signal,
    ...(body === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  })
  if (response.ok && response.status === 204) return null
  return jsonOrThrow(response, 'Could not load project copy')
}

export async function readPublicProjectCopy(token, signal) {
  return jsonOrThrow(await fetch(`${BASE}/api/project-copies/metadata`, {
    method: 'POST', credentials: 'omit', signal,
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token }),
  }), 'This copy link is unavailable')
}

/** What to say of a copy link that did not open, when the server gave no reason:
 *  only a link it could not read (422) needs sending again. */
export function copyLinkProblem(error) {
  return error?.status === 422
    ? 'This copy link didn’t work. Ask the sender to copy the full link again.'
    : 'Couldn’t check this copy link.'
}

export function projectCopyDestination(address, copyUrl) {
  let destination
  try { destination = new URL(address.trim()) } catch { throw new Error('Enter the full address of your Möbius, starting with https://.') }
  if (!['http:', 'https:'].includes(destination.protocol) || destination.username || destination.password) {
    throw new Error('Use an http:// or https:// address without a username or password.')
  }
  destination.search = ''
  destination.hash = ''
  // Preserve deployment prefixes, accepting either the home address or /shell/.
  const base = destination.pathname.replace(/\/+$/, '').replace(/\/shell$/, '')
  destination.pathname = `${base}/shell/`
  destination.hash = new URLSearchParams({ 'project-copy': copyUrl }).toString()
  return destination.href
}

export function copyByteLabel(bytes) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

/** Selections belong to one reviewed snapshot; loading and replacement snapshots use their own defaults. */
export function selectedCopyPaths(selection, preview) {
  if (selection && preview && selection.digest === preview.digest) return selection.paths
  return (preview?.files || []).filter(file => file.selected).map(file => file.path)
}
