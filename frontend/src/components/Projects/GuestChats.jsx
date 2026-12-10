import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ArrowLeft from 'lucide-react/dist/esm/icons/arrow-left.mjs'
import { api, apiFetch, BASE, getToken, jsonOrThrow, remoteProjectInvite, remoteProjectPath } from '../../api/client.js'
import { guestChatsKey, guestChatsQuery } from '../../lib/projectGuestChats.js'
import { makeChat } from '../../runtime/chat.js'

// A project member's own assistant chats, and those others shared. A chat
// opens in the ordinary embedded chat; its grant comes from the project
// (routes/project_guest_chats) instead of an app. In a remote project the
// grant comes through this Möbius like every other project call, and the
// frame sends its chat calls to the host through routes/remote_project_chats.

function embedUrlsFor(projectId) {
  const project = `/projects/${encodeURIComponent(projectId)}/guest-chats`
  const invite = remoteProjectInvite(projectId)
  return {
    capability: chatId => `${BASE}/api${remoteProjectPath(`${project}/${encodeURIComponent(chatId)}/embed-capability`)}`,
    sessions: (chatId, instanceId) => (
      `${BASE}/api${remoteProjectPath(`${project}/${encodeURIComponent(chatId)}/embed-sessions/${encodeURIComponent(instanceId)}`)}`
    ),
    ...(invite ? {
      apiRoot: async () => {
        const relay = await jsonOrThrow(
          await apiFetch(`/remote-project-chats/${encodeURIComponent(invite)}/relay`, { method: 'POST' }),
          'Chat failed:',
        )
        return relay.root
      },
    } : {}),
  }
}

function useGuestChats(projectId) {
  return useQuery(guestChatsQuery(projectId))
}

// One chat in the embedded chat frame, under a bar with its title, Back (when
// `onBack` is given), and its author's Share and Delete. `onDeleted` (default
// `onBack`) runs once the chat is gone; in a project tab the tab closes by
// itself when the chat leaves the list.
export function GuestChatPane({ projectId, chat, canWrite, onBack = null, onDeleted = onBack, onError }) {
  const queryClient = useQueryClient()
  const mountRef = useRef(null)
  const onErrorRef = useRef(onError)
  onErrorRef.current = onError
  // The chat as the list last saw it: the server titles a new chat from its
  // first message and may retitle it when that turn ends, so the list is
  // refetched on both and the header and Delete prompt follow it.
  const chats = useGuestChats(projectId)
  const current = chats.data?.find(row => row.id === chat.id) || chat

  useEffect(() => {
    const mount = mountRef.current
    if (!mount) return undefined
    const embed = makeChat({
      appId: 'project-guest',
      getToken: async () => getToken(),
      storage: null,
      embedUrls: embedUrlsFor(projectId),
    })
    let handle = null
    let gone = false
    const refreshList = () => queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
    embed({
      mount, chatId: chat.id, picker: chat.mine && canWrite,
      onMessageSent: refreshList, onTurnDone: refreshList,
    })
      .then(opened => { if (gone) opened.destroy(); else handle = opened })
      .catch(cause => onErrorRef.current(cause?.message || 'Could not open the chat.'))
    return () => {
      gone = true
      handle?.destroy()
    }
  }, [queryClient, projectId, chat.id, chat.mine, canWrite])

  async function change(patch) {
    try {
      await jsonOrThrow(await api.projects.updateGuestChat(projectId, chat.id, patch), 'Chat change failed:')
      await queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
    } catch (cause) {
      onError(cause?.message || 'Could not change the chat.')
    }
  }

  async function remove() {
    if (!window.confirm(`Delete “${current.title}”? It can’t be brought back.`)) return
    try {
      const response = await api.projects.deleteGuestChat(projectId, chat.id)
      if (!response.ok) throw new Error('Could not delete the chat.')
      await queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
      onDeleted?.()
    } catch (cause) {
      onError(cause?.message || 'Could not delete the chat.')
    }
  }

  return (
    <section className="project-share__chat">
      <div className="project-share__chat-head">
        {onBack && <button type="button" className="project-share__chat-back" onClick={onBack} aria-label="Back to the project"><ArrowLeft size={17} /></button>}
        <h2>{current.title}</h2>
        {chat.mine && <>
          <button type="button" onClick={() => change({ shared: !current.shared })}>
            {current.shared ? 'Stop sharing' : 'Share with the project'}
          </button>
          <button type="button" onClick={remove}>Delete</button>
        </>}
      </div>
      <div className="project-share__chat-frame" ref={mountRef} />
    </section>
  )
}
