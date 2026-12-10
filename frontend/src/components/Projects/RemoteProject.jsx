import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectQueries } from '../../hooks/queries.js'
import { guestChatsKey, guestChatsQuery, startGuestChat } from '../../lib/projectGuestChats.js'
import { followRemoteProject } from '../../lib/projectLive.js'
import { projectCollaborationKey, roleAllows } from '../../lib/projectMembership.js'
import ArtifactWorkspace from './ArtifactWorkspace.jsx'
import { GuestChatPane } from './GuestChats.jsx'
import ProjectWorkspace from './ProjectWorkspace.jsx'
import './Projects.css'
import './ProjectShare.css'

// A project that lives on another Möbius, opened inside this one like any
// project: its own tab, the ordinary project screen, its chats and results in
// the project's own tabs. It follows the project's change stream there
// (lib/projectLive.js), so what others change shows here at once. Nothing is copied here. Its id here is
// `remote-<invitation>` (api/client.js `remoteProjectId`), and every call the
// screen makes goes through this Möbius to the owner's, where the member's
// role decides it. `invite` is the accepted invitation row
// (routes/project_handle_invites).

// The member's standing in the project, as the owner's Möbius reports it.
export function useRemoteMembership(projectId, { live = false } = {}) {
  const query = useQuery({
    queryKey: projectCollaborationKey(projectId),
    queryFn: async () => jsonOrThrow(await api.projects.collaboration(projectId), 'Project access failed:'),
    refetchInterval: live ? 10_000 : false,
  })
  const role = query.data?.role || 'viewer'
  return { query, role, canEdit: roleAllows(role, 'editor'), members: query.data?.members || [] }
}

export default function RemoteProject({ projectId, invite, requestedTab = null, ...workspace }) {
  const queryClient = useQueryClient()
  // The tab the shell asked for, or a chat this project opened itself.
  const [tabRequest, setTabRequest] = useState(requestedTab)
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { if (requestedTab?.tab) setTabRequest(requestedTab) }, [requestedTab?.key])
  const openChat = chat => setTabRequest({ tab: `chat:${chat.id}`, key: Date.now() })
  // New chat: the member's own chat on the owner's Möbius, as a project tab.
  async function createChat() {
    const chat = await startGuestChat(projectId)
    await queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
    openChat(chat)
  }
  useEffect(() => {
    const feed = followRemoteProject(projectId, queryClient)
    return () => feed.stop()
  }, [projectId, queryClient])
  const detail = useQuery({
    queryKey: projectQueries.keys.detail(projectId),
    queryFn: async () => jsonOrThrow(await api.projects.detail(projectId), 'Project failed:'),
  })
  const membership = useRemoteMembership(projectId, { live: true })
  const refetchMembership = membership.query.refetch

  // Presence: the owner and the other members see this member online.
  useEffect(() => {
    let active = true
    const beat = async () => {
      try {
        await api.projects.heartbeat(projectId)
        if (active) refetchMembership()
      } catch { /* the next real request owns auth/error feedback */ }
    }
    void beat()
    const timer = window.setInterval(beat, 25_000)
    return () => { active = false; window.clearInterval(timer) }
  }, [projectId, refetchMembership])

  if (detail.isLoading || membership.query.isLoading) {
    return <p className="projects-empty" role="status">Opening {invite.project_name}…</p>
  }
  if (detail.isError || membership.query.isError || !detail.data) {
    return (
      <div className="projects-empty" role="alert">
        <p>{detail.error?.message || membership.query.error?.message || `Couldn’t open ${invite.project_name}.`}</p>
        <button type="button" onClick={() => { void detail.refetch(); void membership.query.refetch() }}>Try again</button>
      </div>
    )
  }
  return (
    <ProjectWorkspace
      {...workspace}
      requestedTab={tabRequest}
      onOpenChat={openChat}
      onCreateChat={createChat}
      renderChat={chatId => <RemoteProjectChat projectId={projectId} chatId={chatId} />}
      project={{ ...detail.data, id: projectId }}
      membership={{ role: membership.role, ownerHandle: invite.from_handle, members: membership.members }}
    />
  )
}

// One of the member's chats in a remote project: a tab of the project, or
// (from a layout saved before chats opened there) a tab of its own, with
// `onOpenProject` and `onClose`. The chat lives on the owner's Möbius; it
// opens in the embedded chat frame, whose calls this Möbius passes on
// (routes/remote_project_chats).
export function RemoteProjectChat({ projectId, chatId, onOpenProject = null, onClose = null }) {
  const [error, setError] = useState('')
  const chats = useQuery(guestChatsQuery(projectId))
  // The frame is opened once the role is known: whether it offers the model
  // picker is part of how it is opened.
  const membership = useRemoteMembership(projectId)
  const chat = chats.data?.find(row => String(row.id) === String(chatId)) || null
  return (
    <div className="remote-project-chat">
      {chats.isLoading || membership.query.isLoading ? <p className="projects-empty" role="status">Opening chat…</p>
        : chats.isError ? (
          <div className="projects-empty" role="alert">
            <p>{chats.error?.message || 'Chats are unavailable.'}</p>
            <button type="button" onClick={() => chats.refetch()}>Try again</button>
          </div>
        ) : !chat ? (
          <div className="projects-empty" role="alert">
            <p>This chat is no longer shared with you.</p>
            {onOpenProject && <button type="button" onClick={onOpenProject}>Back to the project</button>}
          </div>
        ) : (
          <GuestChatPane projectId={projectId} chat={chat} canWrite={membership.canEdit} onBack={onOpenProject} onDeleted={onClose || undefined} onError={setError} />
        )}
      {error && <p className="projects-error" role="alert">{error}</p>}
    </div>
  )
}

// A result of a remote project in its own tab: rebuilding it is for those
// who may edit the project.
export function RemoteArtifact({ projectId, ...artifact }) {
  const { canEdit } = useRemoteMembership(projectId)
  return <ArtifactWorkspace {...artifact} projectId={projectId} readOnly={!canEdit} />
}
