import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ArrowLeft from 'lucide-react/dist/esm/icons/arrow-left.mjs'
import Plus from 'lucide-react/dist/esm/icons/plus.mjs'
import { api, apiFetch, BASE, getToken, jsonOrThrow, remoteProjectInvite, remoteProjectPath } from '../../api/client.js'
import { makeChat } from '../../runtime/chat.js'

// A project member's own assistant chats, and those others shared, on the
// shared project page. A chat opens in the ordinary embedded chat; its grant
// comes from the project (routes/project_guest_chats) instead of an app.
// In a remote project the grant comes through this Möbius like every other
// project call, and the frame sends its chat calls to the host through
// routes/remote_project_chats.

function initials(name) {
  return String(name || '?').trim().split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase()
}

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

// In a remote project the member's runs are paid for by this Möbius's own
// subscription, so a new chat starts on this Möbius's model choice.
async function ownChoice(projectId) {
  if (!remoteProjectInvite(projectId)) return undefined
  const prefs = await jsonOrThrow(await api.owner.modelPrefs.get(), 'New chat failed:')
  const selected = prefs?.selected_agent
  return selected?.provider && selected?.model ? { provider: selected.provider, model: selected.model } : undefined
}

function guestChatsKey(projectId) {
  return ['projects', 'guest-chats', projectId]
}

function useGuestChats(projectId) {
  return useQuery({
    queryKey: guestChatsKey(projectId),
    queryFn: async () => jsonOrThrow(await api.projects.guestChats(projectId), 'Chats failed:'),
  })
}

export function GuestChatList({ projectId, canStart, onOpen, onError }) {
  const queryClient = useQueryClient()
  const [starting, setStarting] = useState(false)
  const chats = useGuestChats(projectId)

  async function start() {
    setStarting(true)
    try {
      const chat = await jsonOrThrow(await api.projects.startGuestChat(projectId, await ownChoice(projectId)), 'New chat failed:')
      await queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
      onOpen(chat)
    } catch (cause) {
      onError(cause?.message || 'Could not start a chat.')
    } finally {
      setStarting(false)
    }
  }

  const rows = chats.data || []
  return (
    <section>
      <div className="project-share__section-head">
        <h2>Chats</h2>
        {canStart && <button type="button" onClick={start} disabled={starting}><Plus size={14} /><span>New chat</span></button>}
      </div>
      {rows.length === 0
        ? <p className="project-source-notice">{canStart ? 'Ask your assistant about this project. Your chats are yours unless you share them.' : 'Chats others share with the project appear here.'}</p>
        : <div className="project-share__people">{rows.map(chat => (
          <button type="button" key={chat.id} onClick={() => onOpen(chat)}>
            <span>{initials(chat.author)}</span>
            <strong>{chat.title}</strong>
            <small>{chat.mine ? (chat.shared ? 'You · shared with the project' : 'You · only you see it') : `${chat.author} · shared with the project`}</small>
          </button>
        ))}</div>}
    </section>
  )
}

export function GuestChatPane({ projectId, chat, canWrite, onBack, onError }) {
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
      onBack()
    } catch (cause) {
      onError(cause?.message || 'Could not delete the chat.')
    }
  }

  return (
    <section className="project-share__chat">
      <div className="project-share__chat-head">
        <button type="button" className="project-share__chat-back" onClick={onBack} aria-label="Back to the project"><ArrowLeft size={17} /></button>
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
