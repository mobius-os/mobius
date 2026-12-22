import { useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectQueries } from '../../hooks/queries.js'
import { confirmDialog } from '../../lib/confirmDialog.js'

const SHOWN = 8

// Files one of the owner's existing chats under a project, from the project
// sidebar's Chats heading. It lists her own chats with messages (newest
// first) that are not already in this project; a chat in another project
// moves here (routes/projects.py link_project_chat).
export default function ProjectChatLinker({ projectId, onClose }) {
  const queryClient = useQueryClient()
  const [filter, setFilter] = useState('')
  const [busyId, setBusyId] = useState(null)
  const [error, setError] = useState('')
  const chatsQuery = useQuery({
    queryKey: ['projects', 'linkable-chats'],
    queryFn: async () => {
      const rows = await jsonOrThrow(await api.chats.list(), 'Chats failed:')
      return Array.isArray(rows) ? rows : []
    },
    staleTime: 10_000,
  })
  const candidates = useMemo(() => {
    const needle = filter.trim().toLowerCase()
    return (chatsQuery.data || [])
      .filter(chat => chat.has_messages && String(chat.project?.id || '') !== String(projectId))
      .filter(chat => !needle || String(chat.title || '').toLowerCase().includes(needle))
      .slice(0, SHOWN)
  }, [chatsQuery.data, filter, projectId])

  async function link(chat) {
    if (busyId) return
    // A chat belongs to one project; adding it here takes it out of the other.
    if (chat.project?.name && !(await confirmDialog({
      title: `Move “${chat.title || 'this chat'}” into this project?`,
      message: `It leaves ${chat.project.name}.`,
      confirmLabel: 'Move',
    }))) return
    setBusyId(chat.id)
    setError('')
    try {
      await jsonOrThrow(await api.projects.linkChat(projectId, chat.id), 'Could not add that chat:')
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: projectQueries.keys.chats(projectId) }),
        queryClient.invalidateQueries({ queryKey: ['projects', 'linkable-chats'] }),
      ])
    } catch (cause) {
      setError(cause?.message || 'Could not add that chat.')
    } finally {
      setBusyId(null)
    }
  }

  return (
    <div className="project-chat-linker" role="group" aria-label="Add an existing chat">
      <div className="project-chat-linker__bar">
        <input
          type="search"
          value={filter}
          placeholder="Find a chat"
          aria-label="Find a chat to add"
          autoFocus
          onChange={event => setFilter(event.target.value)}
          onKeyDown={event => { if (event.key === 'Escape') onClose?.() }}
        />
        <button type="button" onClick={() => onClose?.()}>Done</button>
      </div>
      {error && <p className="projects-error" role="alert">{error}</p>}
      {chatsQuery.isLoading ? (
        <p className="project-nav__empty" role="status">Loading chats…</p>
      ) : candidates.length === 0 ? (
        <p className="project-nav__empty">{filter ? 'No chat matches.' : 'No other chats to add.'}</p>
      ) : candidates.map(chat => (
        <button key={chat.id} type="button" className="drawer__item project-chat-row" disabled={!!busyId} onClick={() => void link(chat)}>
          <span className="drawer__item-text">{chat.title || 'Untitled chat'}</span>
          <small className="project-chat-row__status">{busyId === chat.id ? 'Adding…' : chat.project?.name ? `From ${chat.project.name}` : 'Add'}</small>
        </button>
      ))}
    </div>
  )
}
