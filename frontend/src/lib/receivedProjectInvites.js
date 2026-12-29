// Projects other Möbius shared with this one by @handle
// (routes/project_handle_invites): pending invitations, and accepted
// projects that stay on their owner's Möbius.
import { api, jsonOrThrow, remoteProjectId } from '../api/client.js'
import { confirmDialog } from './confirmDialog.js'

export const receivedInvitesQuery = {
  queryKey: ['projects', 'received-invites'],
  queryFn: async () => jsonOrThrow(await api.projects.receivedInvites(), 'Invitations failed:'),
}

// An accepted project, which lives on its owner's Möbius.
export function isSharedWithYou(row) {
  return row?.status === 'accepted'
}

// Leave a project shared with this Möbius, asking first: the membership ends on
// its owner's Möbius too. One whose access is already over only leaves the
// list. False when the answer was no.
export async function leaveReceivedProject(queryClient, row) {
  const agreed = await confirmDialog(row.access_expired ? {
    title: `Remove “${row.project_name}” from your list?`,
    message: 'You no longer have access to it.',
    confirmLabel: 'Remove',
  } : {
    title: `Leave “${row.project_name}”?`,
    message: 'You’ll need a new invitation to come back. Chats you haven’t shared are deleted.',
    confirmLabel: 'Leave',
    tone: 'danger',
  })
  if (!agreed) return false
  await removeReceivedInvite(queryClient, row)
  return true
}

// The row goes at once: a list shown before its next read lands must not still
// offer it, and a read already under way must not bring it back.
export async function removeReceivedInvite(queryClient, row) {
  const response = await api.projects.removeReceivedInvite(row.id)
  // Another tab left it first.
  if (!response.ok && response.status !== 404) await jsonOrThrow(response, 'Leaving failed:')
  const { queryKey } = receivedInvitesQuery
  await queryClient.cancelQueries({ queryKey })
  queryClient.setQueryData(queryKey, rows => rows?.filter(({ id }) => id !== row.id))
}

// The projects that open inside this Möbius (a remote project), by their id
// here (api/client.js `remoteProjectId`).
export function remoteProjectsById(rows) {
  return new Map((Array.isArray(rows) ? rows : [])
    .filter(row => isSharedWithYou(row) && row.remote_project)
    .map(row => [remoteProjectId(row.id), row]))
}
