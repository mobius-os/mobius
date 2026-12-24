/* The project screen's text writes and co-editing connection. They live
   outside client.js because only the project screen and its editor use them,
   and client.js is part of the shell's first download
   (scripts/check-bundle-budget.mjs). */
import {
  BASE, apiFetch, getToken, isSharedBrowserAuth, jsonOrThrow, remoteProjectInvite, renewSharedBrowserSession,
  sharedBrowserRenewalDue,
} from './client.js'

// `openedRevision`: the revision the typing started from, before the
// editor took in anyone else's edits (the server checks the combination).
// `saveId`: this one save's name, so sending it again never lands it twice.
export function writeProjectFile(projectId, path, content, expectedRevision, { openedRevision, saveId } = {}) {
  return apiFetch(
    `/projects/${encodeURIComponent(projectId)}/file?path=${encodeURIComponent(path)}`,
    {
      method: 'PUT',
      ...(saveId ? { headers: { 'X-Mobius-Transaction': saveId } } : {}),
      body: JSON.stringify({
        content,
        ...(expectedRevision !== undefined
          ? { expected_revision: expectedRevision }
          : {}),
        ...(openedRevision ? { opened_revision: openedRevision } : {}),
      }),
    },
  )
}

// Hands the server a version it may not hold (a save was refused as
// `opened_revision_unavailable`): the text an editor's typing started from.
export function keepProjectVersion(projectId, revision, text) {
  return apiFetch(
    `/projects/${encodeURIComponent(projectId)}/versions/${encodeURIComponent(revision)}`,
    { method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: text },
  )
}

// The owner writes typing the file's co-editing session holds for want of
// collaborators' room: { held } says what it still holds, if anything.
export async function saveHeldTyping(projectId, path) {
  return jsonOrThrow(await apiFetch(
    `/projects/${encodeURIComponent(projectId)}/document/save?path=${encodeURIComponent(path)}`, { method: 'POST' },
  ), 'Saving failed:')
}

// The co-editing session of one project file (lib/liveDocument.js), or null
// for a project on another Möbius: the forwarding route relays only its change
// stream, so such a project's files are saved rather than co-edited.
export function projectDocumentUrl(projectId, location = globalThis.location, base = BASE) {
  if (remoteProjectInvite(projectId)) return null
  const scheme = location?.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${scheme}//${location?.host}${base}/api/projects/${encodeURIComponent(projectId)}/document`
}

// The bearer a co-editing connection opens with (lib/liveDocument.js). A
// shared browser's short-lived one is renewed first when it is about to
// expire, as for any request; the server re-checks it while connected.
export async function projectDocumentToken() {
  if (sharedBrowserRenewalDue()) await renewSharedBrowserSession()
  return getToken()
}

// After a co-editing connection's bearer was refused: a shared browser
// renews it now (it rejects once the shared access really ended).
export async function renewProjectDocumentToken() {
  if (isSharedBrowserAuth()) await renewSharedBrowserSession()
  return getToken()
}
