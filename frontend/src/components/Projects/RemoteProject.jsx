import { useQueryClient } from '@tanstack/react-query'
import { confirmDialog } from '../../lib/confirmDialog.js'
import { leaveReceivedProject, receivedInvitesQuery } from '../../lib/receivedProjectInvites.js'
import ArtifactWorkspace from './ArtifactWorkspace.jsx'
import MemberProject, { MemberProjectChat, useMembership } from './MemberProject.jsx'

// A project that lives on another Möbius, opened inside this one like any
// project (MemberProject). Nothing is copied here. Its id here is
// `remote-<invitation>` (api/client.js `remoteProjectId`), and every call the
// screen makes goes through this Möbius to the owner's, where the member's
// role decides it. `invite` is the accepted invitation row
// (routes/project_handle_invites).
export default function RemoteProject({ projectId, invite, ...workspace }) {
  const queryClient = useQueryClient()
  async function leave() {
    try {
      if (!(await leaveReceivedProject(queryClient, invite))) return
    } catch (cause) {
      if (await confirmDialog({ title: 'Couldn’t leave this project', message: cause?.message, confirmLabel: 'Try again' })) await leave()
      return
    }
    workspace.onBack?.()
    void queryClient.invalidateQueries({ queryKey: receivedInvitesQuery.queryKey })
  }
  return (
    <MemberProject
      {...workspace}
      projectId={projectId}
      projectName={invite.project_name}
      projectType={invite.project_type}
      ownerName={`@${invite.from_handle}`}
      onLeave={leave}
    />
  )
}

// A remote project's chat in a shell tab of its own, from a layout saved
// before chats opened inside the project.
export const RemoteProjectChat = MemberProjectChat

// A result of a remote project in its own tab: rebuilding it is for those
// who may edit the project.
export function RemoteArtifact({ projectId, ...artifact }) {
  const { canEdit } = useMembership(projectId)
  return <ArtifactWorkspace {...artifact} projectId={projectId} readOnly={!canEdit} />
}
