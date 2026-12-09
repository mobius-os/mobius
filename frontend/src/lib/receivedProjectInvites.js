// Projects other Möbius shared with this one by @handle
// (routes/project_handle_invites): pending invitations, and accepted
// projects that stay on their owner's Möbius.
import { api, jsonOrThrow, remoteProjectId } from '../api/client.js'

export const receivedInvitesQuery = {
  queryKey: ['projects', 'received-invites'],
  queryFn: async () => jsonOrThrow(await api.projects.receivedInvites(), 'Invitations failed:'),
}

// An accepted project that lives on its owner's Möbius. One accepted earlier
// as a live copy is an ordinary project here instead.
export function isSharedWithYou(row) {
  return row?.status === 'accepted' && !row.local_project_id
}

// The projects that open inside this Möbius (a remote project), by their id
// here (api/client.js `remoteProjectId`).
export function remoteProjectsById(rows) {
  return new Map((Array.isArray(rows) ? rows : [])
    .filter(row => isSharedWithYou(row) && row.remote_project)
    .map(row => [remoteProjectId(row.id), row]))
}
