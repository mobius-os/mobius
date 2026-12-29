/* The Shared tab's received part: invitations to answer, then chats other
   people shared with the owner, each opening in her own Möbius. Every call
   goes to this Möbius (routes/chat_invites); the other person's Möbius is
   only ever reached from the server. */
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { jsonOrThrow } from '../../api/client.js'
import { chatInvites } from '../../api/chatSharing.js'
import Button from '../ui/Button.jsx'
import './ReceivedChats.css'

export const RECEIVED_CHATS_KEY = ['chat-invites']

export const receivedChatsQuery = {
  queryKey: RECEIVED_CHATS_KEY,
  queryFn: async () => jsonOrThrow(await chatInvites.list(), 'Shared chats:'),
  // New invitations arrive from elsewhere; look again now and then while
  // the list is on screen, and whenever the window comes back.
  refetchInterval: 60_000,
  refetchOnWindowFocus: true,
  staleTime: 10_000,
}

function Invitation({ invitation, onAnswered }) {
  const [busy, setBusy] = useState('')
  const [problem, setProblem] = useState('')
  async function answer(kind) {
    setBusy(kind)
    setProblem('')
    try {
      const response = kind === 'accept'
        ? await chatInvites.accept(invitation.id)
        : await chatInvites.decline(invitation.id)
      const answered = await jsonOrThrow(response, kind === 'accept' ? 'Couldn’t join:' : 'Couldn’t decline:')
      onAnswered(kind === 'accept' ? answered : null)
    } catch (cause) {
      setProblem(cause?.message || 'That didn’t work. Try again.')
    } finally {
      setBusy('')
    }
  }
  return (
    <li className="received-chats__invite">
      <p className="received-chats__invite-text">
        <strong>{invitation.from_handle}</strong> shared <span className="received-chats__title">{invitation.chat_title || 'a chat'}</span> with you
      </p>
      <div className="received-chats__invite-actions">
        <Button size="sm" disabled={!!busy} onClick={() => answer('accept')}>
          {busy === 'accept' ? 'Joining…' : 'Join'}
        </Button>
        <Button size="sm" variant="ghost" disabled={!!busy} onClick={() => answer('decline')}>
          Decline
        </Button>
      </div>
      {problem && <p className="received-chats__problem" role="alert">{problem}</p>}
    </li>
  )
}

// `onOpen(row)` opens a received chat; `activeId` marks the one on screen.
// `ownBelow` names the owner's own shared rows when they follow this part.
export default function ReceivedChats({ onOpen, activeId = null, ownBelow = false }) {
  const queryClient = useQueryClient()
  const received = useQuery(receivedChatsQuery)
  const invitations = received.data?.invitations || []
  const shared = received.data?.shared_with_me || []
  if (!invitations.length && !shared.length) return null
  const refresh = () => queryClient.invalidateQueries({ queryKey: RECEIVED_CHATS_KEY })

  return (
    <>
    <section className="received-chats" aria-label="Shared with you">
      {invitations.length > 0 && (
        <ul className="received-chats__invites">
          {invitations.map(invitation => (
            <Invitation
              key={invitation.id}
              invitation={invitation}
              onAnswered={joined => {
                refresh()
                if (joined) onOpen?.(joined)
              }}
            />
          ))}
        </ul>
      )}
      {shared.length > 0 && (
        <>
          <h3 className="drawer__label drawer__label--section received-chats__label">Shared with you</h3>
          <ul className="received-chats__list">
            {shared.map(row => (
              <li key={row.id} className={`drawer__row${activeId === row.id ? ' drawer__row--active' : ''}`}>
                <button
                  type="button"
                  className={`drawer__item${activeId === row.id ? ' drawer__item--active' : ''}`}
                  onClick={() => onOpen?.(row)}
                  title={`${row.chat_title || 'Shared chat'}, from ${row.from_handle}`}
                >
                  <span className="drawer__item-text">{row.chat_title || 'Shared chat'}</span>
                  <span className="received-chats__from">{row.from_handle}</span>
                </button>
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
    {ownBelow && <h3 className="drawer__label drawer__label--section received-chats__label">Shared by you</h3>}
    </>
  )
}
