/* A project's History (routes/project_history): its changes, one change with
   its files' diffs, and undoing one. They live outside client.js because only
   the project screen uses them, and client.js is part of the shell's first
   download (scripts/check-bundle-budget.mjs). */
import { apiFetch, jsonOrThrow } from './client.js'

export const HISTORY_PAGE = 25

const historyPath = projectId => `/projects/${encodeURIComponent(projectId)}/history`

// `{ entries, truncated }`, newest first; with `path`, the changes to that file.
export async function listChanges(projectId, { path = null, offset = 0, signal } = {}) {
  const query = new URLSearchParams({ limit: String(HISTORY_PAGE), offset: String(offset) })
  if (path) query.set('path', path)
  return jsonOrThrow(await apiFetch(`${historyPath(projectId)}?${query}`, { signal }), 'Couldn’t read History')
}

// One change with its `files`, each with its diff and whether it can be undone.
export async function readChange(projectId, entryId, { signal } = {}) {
  return jsonOrThrow(
    await apiFetch(`${historyPath(projectId)}/${encodeURIComponent(entryId)}`, { signal }),
    'Couldn’t open this change',
  )
}

// Takes `paths` back to what they held before the change, each only while it
// still holds `expected[path]`: `{ entry_id, paths }`, the undo's own change.
export async function undoChangeFiles(projectId, entryId, { paths, expected }) {
  return jsonOrThrow(await apiFetch(`${historyPath(projectId)}/${encodeURIComponent(entryId)}/undo`, {
    method: 'POST',
    body: JSON.stringify({ paths, expected }),
  }), 'Couldn’t undo this change')
}
