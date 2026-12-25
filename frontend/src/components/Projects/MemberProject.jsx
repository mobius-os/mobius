import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectQueries } from '../../hooks/queries.js'
import { guestChatsKey, guestChatsQuery, startGuestChat } from '../../lib/projectGuestChats.js'
import { followProject } from '../../lib/projectLive.js'
import { projectCollaborationKey, roleAllows } from '../../lib/projectMembership.js'
import Button from '../ui/Button.jsx'
import { ChatLandingContext } from '../ChatView/chatLandingContext.js'
import ChatGreeting from './ChatGreeting.jsx'
import { GuestChatPane } from './GuestChats.jsx'
import ProjectWorkspace from './ProjectWorkspace.jsx'
import './Projects.css'
import './ProjectShare.css'

// Someone else's project, as one of its members sees it: the ordinary project
// screen (ProjectWorkspace), the same one its owner uses, within the member's
// role. Its chats open as the project's own tabs beside its sidebar, and it
// follows the project's change stream (lib/projectLive.js), so what anyone
// changes shows at once. Nothing is copied: the project lives on its owner's
// Möbius. Both kinds of member open it here: one invited by @handle, from
// their own Möbius (RemoteProject, id `remote-<invitation>`), and one invited
// by link, in a browser tab on the owner's Möbius (SharedProjectWorkspace).

// The member's standing in the project, as the owner's Möbius reports it.
export function useMembership(projectId, { live = false } = {}) {
  const query = useQuery({
    queryKey: projectCollaborationKey(projectId),
    queryFn: async () => jsonOrThrow(await api.projects.collaboration(projectId), 'Project access failed:'),
    refetchInterval: live ? 10_000 : false,
  })
  const role = query.data?.role || 'viewer'
  return { query, role, canEdit: roleAllows(role, 'editor'), members: query.data?.members || [] }
}

// `ownerName` names whose project it is ("@ana"); without it, the owner's
// name as the project lists them. `projectName` shows while it opens.
export default function MemberProject({ projectId, projectName = '', ownerName = '', requestedTab = null, ...workspace }) {
  const queryClient = useQueryClient()
  // The tab the shell asked for, or a chat this project opened itself.
  const [tabRequest, setTabRequest] = useState(requestedTab)
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { if (requestedTab?.tab) setTabRequest(requestedTab) }, [requestedTab?.key])
  const openChat = chat => setTabRequest({ tab: `chat:${chat.id}`, key: Date.now() })
  // The chat New chat last opened takes the cursor once its frame is up.
  const [focusedChat, setFocusedChat] = useState('')
  // Until then nothing holds the keyboard: left on New chat, each space typed
  // would open another one.
  function focusNewChat(chatId) {
    document.activeElement?.blur?.()
    setFocusedChat(chatId)
  }
  // The member's own chat on the owner's Möbius, listed as soon as it exists:
  // New chat names it (`chatId`) and has its tab open already. A list read that
  // began before the chat existed must not land after it.
  async function createChat(chatId) {
    const chat = await startGuestChat(projectId, chatId)
    const queryKey = guestChatsKey(projectId)
    await queryClient.cancelQueries({ queryKey })
    const listed = queryClient.getQueryData(queryKey)
    if (listed) queryClient.setQueryData(queryKey, [chat, ...listed.filter(row => row.id !== chat.id)])
    const read = queryClient.invalidateQueries({ queryKey })
    // Not read yet: this chat alone is not the list, and would pass for one
    // that no longer has the other open chats.
    if (!listed) await read
    return chat
  }
  // Opening the project lands in a chat, as it does for the owner: the
  // member's untouched blank one, or a new one (opening adds no blanks).
  // A viewer has none, and a member whose own Möbius or model can't carry a
  // chat here (403, 422) keeps the Start a chat button, which says why.
  async function startingChat() {
    if (!membership.canEdit) return null
    try {
      return await createChat()
    } catch (cause) {
      if (cause?.status === 403 || cause?.status === 422) return null
      throw cause
    }
  }
  useEffect(() => {
    const feed = followProject(projectId, queryClient)
    return () => feed.stop()
  }, [projectId, queryClient])
  const detail = useQuery({
    queryKey: projectQueries.keys.detail(projectId),
    queryFn: async () => jsonOrThrow(await api.projects.detail(projectId), 'Project failed:'),
  })
  const membership = useMembership(projectId, { live: true })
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

  const name = detail.data?.name || projectName || 'the project'
  if (detail.isLoading || membership.query.isLoading) {
    return <p className="projects-empty" role="status">Opening {name}…</p>
  }
  const retry = () => { void detail.refetch(); void membership.query.refetch() }
  // Only a project that never opened shows the error instead of itself. A
  // failed background check (the owner's Möbius briefly unreachable) keeps
  // the open project, its settings and any unsaved text, and says so. The
  // way out stays offered: a link member can still leave a project that is
  // deleted (and so never opens), so recovering it does not bring them back.
  if (!detail.data || !membership.query.data) {
    return (
      <div className="projects-empty" role="alert">
        <p>{detail.error?.message || membership.query.error?.message || `Couldn’t open ${name}.`}</p>
        <Button onClick={retry}>Try again</Button>
        {workspace.onBack && <Button variant="outline" onClick={workspace.onBack}>All projects</Button>}
        {workspace.onLeave && <Button variant="outline" onClick={workspace.onLeave}>Leave project</Button>}
      </div>
    )
  }
  const refreshError = detail.error || membership.query.error
  // Removed from the project (or the project is gone), as opposed to the
  // owner's Möbius being briefly out of reach: the screen still stays, so
  // unsaved text can be copied, but it says plainly that nothing saves now.
  const accessEnded = [detail.error, membership.query.error].some(error => [401, 403, 404].includes(error?.status))
  const owner = membership.members.find(member => member.role === 'owner')
  return (
    <>
    {(detail.isError || membership.query.isError) && (
      <div className="member-project__refresh-error" role="alert">
        <span>{accessEnded
          ? `You no longer have access to ${name}. Copy anything you still need: it can’t be saved here.`
          : `Couldn’t reach ${name}: ${refreshError?.message || 'the project is unavailable right now.'} Your open work is kept.`}</span>
        <Button size="sm" variant="outline" onClick={retry}>Try again</Button>
      </div>
    )}
    <ProjectWorkspace
      {...workspace}
      requestedTab={tabRequest}
      onOpenChat={openChat}
      onCreateChat={createChat}
      onStartChat={startingChat}
      onFocusComposer={focusNewChat}
      onReplaceChat={(_from, to) => setFocusedChat(to)}
      // The frame is a document of its own, so its chat greets as Möbius does,
      // and what stands in for it does too.
      renderChat={(chatId, { newChat }) => (
        <ChatLandingContext.Provider value={null}>
          <MemberProjectChat projectId={projectId} chatId={chatId} newChat={newChat} focus={chatId === focusedChat} />
        </ChatLandingContext.Provider>
      )}
      project={{ ...detail.data, id: projectId }}
      membership={{
        role: membership.role,
        memberId: membership.query.data?.member_id || '',
        ownerName: ownerName || owner?.display_name || '',
        members: membership.members,
        fileCap: membership.query.data?.file_cap || null,
      }}
    />
    </>
  )
}

// One of the member's chats: a tab of the project, or (from a layout saved
// before chats opened there) a shell tab of its own, with `onOpenProject`. The chat lives on the owner's Möbius and opens in the embedded
// chat frame (GuestChats). `newChat` is its session while it is being created
// (useProjectNewChats): the greeting stands in, and says why if it can't be.
export function MemberProjectChat({ projectId, projectName = '', chatId, newChat = null, focus = false, onOpenProject = null }) {
  const [error, setError] = useState('')
  const chats = useQuery(guestChatsQuery(projectId))
  // The frame is opened once the role is known: whether it offers the model
  // picker is part of how it is opened.
  const membership = useMembership(projectId)
  const chat = chats.data?.find(row => String(row.id) === String(chatId)) || null
  return (
    <div className="remote-project-chat">
      {newChat ? (
        <ChatGreeting>
          {newChat.failure && (
            <>
              <p className="chat__empty-sub" role="alert">{newChat.failure === 'offline' ? 'You’re offline.' : newChat.reason || 'Couldn’t start a new chat.'}</p>
              <button type="button" className="chat__empty-action" onClick={newChat.onRetry}>Retry</button>
            </>
          )}
        </ChatGreeting>
      ) : chats.isLoading || membership.query.isLoading ? <p className="projects-empty" role="status">Opening chat…</p>
        : chats.isError ? (
          <div className="projects-empty" role="alert">
            <p>{chats.error?.message || 'Chats are unavailable.'}</p>
            <Button onClick={() => chats.refetch()}>Try again</Button>
          </div>
        ) : !chat ? (
          <div className="projects-empty" role="alert">
            <p>This chat is no longer shared with you.</p>
            {onOpenProject && <Button variant="outline" onClick={onOpenProject}>Back to the project</Button>}
          </div>
        ) : (
          <GuestChatPane projectId={projectId} projectName={projectName} chat={chat} canWrite={membership.canEdit} focus={focus} onBack={onOpenProject} onError={setError} />
        )}
      {error && <p className="projects-error" role="alert">{error}</p>}
    </div>
  )
}
