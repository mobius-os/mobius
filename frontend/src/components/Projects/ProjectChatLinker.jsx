import { useCallback, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Chat } from '@openai/apps-sdk-ui/components/Icon'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectQueries } from '../../hooks/queries.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import { formatRelativeTime } from '../../lib/relativeTime.js'
import ConfirmDialog from '../ui/ConfirmDialog.jsx'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import SearchWindow, { SearchRow, useSearchCursor } from '../GlobalSearch/SearchWindow.jsx'

// The owner's chats that can be filed under this project: chats with messages
// (newest first) that are not in it already. One just added stays in its
// place, marked Added, so several can be added in a row.
export function linkableChats(chats, projectId, query, added = new Set()) {
  const needle = query.trim().toLowerCase()
  return (chats || [])
    .filter(chat => chat.has_messages && (added.has(chat.id) || String(chat.project?.id || '') !== String(projectId)))
    .filter(chat => !needle || String(chat.title || '').toLowerCase().includes(needle))
    .sort((a, b) => String(b.activity_at || b.updated_at || '').localeCompare(String(a.activity_at || a.updated_at || '')))
}

// Files one of the owner's existing chats under a project, from the project
// sidebar's Chats heading, in Möbius's own search window. A chat in another
// project moves here (routes/projects.py link_project_chat).
export default function ProjectChatLinker({ projectId, projectName, onClose }) {
  const queryClient = useQueryClient()
  const [query, setQuery] = useState('')
  const [busyId, setBusyId] = useState(null)
  const [added, setAdded] = useState(() => new Set())
  const [error, setError] = useState('')
  // The chat being asked about: moving it takes it out of another project. The
  // question is this picker's own layer above it, so Back answers it first and
  // it goes when the picker does.
  const [moving, setMoving] = useState(null)
  const { open: openMoveHistory, close: cancelMove } = useHistoryDismiss(() => setMoving(null))
  const windowHost = useOverlayHost('window').host
  const chatsQuery = useQuery({
    queryKey: ['projects', 'linkable-chats'],
    queryFn: async () => {
      const rows = await jsonOrThrow(await api.chats.list(), 'Chats failed:')
      return Array.isArray(rows) ? rows : []
    },
    staleTime: 10_000,
  })
  const rows = useMemo(() => linkableChats(chatsQuery.data, projectId, query, added), [chatsQuery.data, projectId, query, added])

  const file = useCallback(async chat => {
    setBusyId(chat.id)
    setError('')
    try {
      await jsonOrThrow(await api.projects.linkChat(projectId, chat.id), 'Could not add that chat:')
      setAdded(current => new Set(current).add(chat.id))
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: projectQueries.keys.chats(projectId) }),
        queryClient.invalidateQueries({ queryKey: ['projects', 'linkable-chats'] }),
      ])
    } catch (cause) {
      setError(cause?.message || 'Could not add that chat.')
    } finally {
      setBusyId(null)
    }
  }, [projectId, queryClient])

  const link = chat => {
    if (!chat || busyId || added.has(chat.id)) return
    // A chat belongs to one project; adding it here takes it out of the other.
    if (!chat.project?.name) { void file(chat); return }
    openMoveHistory()
    setMoving(chat)
  }

  const { active, setCursor, onKeyDown, rowRef } = useSearchCursor({ count: rows.length, resetKey: query, onPick: index => link(rows[index]) })
  const state = chat => (busyId === chat.id ? 'Adding…' : added.has(chat.id) ? 'Added' : formatRelativeTime(chat.activity_at || chat.updated_at))

  return (
    <SearchWindow
      id="project-chat-linker"
      title="Add an existing chat"
      subtitle={projectName ? `It moves into ${projectName}.` : null}
      query={query}
      onQuery={setQuery}
      input={{
        placeholder: 'Search your chats',
        'aria-label': 'Search your chats',
        role: 'combobox',
        'aria-autocomplete': 'list',
        'aria-controls': rows.length ? 'project-chat-linker-results' : undefined,
        'aria-expanded': rows.length > 0,
        'aria-activedescendant': active === -1 ? undefined : `project-chat-linker-${rows[active].id}`,
        onKeyDown,
      }}
      onClose={onClose}
    >
      {error && <p className="global-search__status global-search__status--error" role="alert">{error}</p>}
      {chatsQuery.isLoading ? (
        <p className="global-search__status" role="status">Loading chats…</p>
      ) : chatsQuery.isError && !chatsQuery.data ? (
        <p className="global-search__status global-search__status--error" role="alert">Your chats could not be loaded.</p>
      ) : rows.length === 0 ? (
        <div className="global-search__empty global-search__empty--results"><h3>{query ? 'No matches' : 'No other chats to add'}</h3></div>
      ) : (
        <div id="project-chat-linker-results" className="global-search__results" role="listbox" aria-label="Your chats">
          {rows.map((chat, index) => (
            <SearchRow
              key={chat.id}
              id={`project-chat-linker-${chat.id}`}
              ref={index === active ? rowRef : null}
              icon={<Chat width={18} height={18} />}
              title={chat.title || 'Untitled chat'}
              detail={!added.has(chat.id) && chat.project?.name ? `In ${chat.project.name}` : null}
              meta={<span className="global-search__result-time">{state(chat)}</span>}
              selected={index === active}
              disabled={!!busyId}
              onPointerMove={() => setCursor(index)}
              onClick={() => link(chat)}
            />
          ))}
        </div>
      )}
      {moving && createPortal(
        <ConfirmDialog
          title={`Move “${moving.title || 'this chat'}” into this project?`}
          message={`It leaves ${moving.project.name}.`}
          confirmLabel="Move"
          onAnswer={yes => {
            cancelMove()
            if (yes) void file(moving)
          }}
        />,
        windowHost,
      )}
    </SearchWindow>
  )
}
