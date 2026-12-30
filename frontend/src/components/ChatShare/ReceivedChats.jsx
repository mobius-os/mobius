/* The Shared tab's received part: invitations to answer, then the chats other
   people shared with the owner. Every call goes to this Möbius
   (routes/chat_invites); the other person's Möbius is only ever reached from
   the server. */
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { jsonOrThrow } from '../../api/client.js'
import { chatInvites } from '../../api/chatSharing.js'
import { RECEIVED_CHATS_KEY, receivedChatsQuery } from '../../lib/receivedChats.js'
import Button from '../ui/Button.jsx'
import './ReceivedChats.css'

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
      await onAnswered(kind === 'accept' ? answered : null)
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

// `rows` are the received chats' sidebar rows, drawn by the sidebar itself;
// `onJoined(invite)` opens a chat just joined. `ownBelow` names the owner's own
// shared rows when they follow this part.
export default function ReceivedChats({ rows, onJoined, ownBelow = false }) {
  const queryClient = useQueryClient()
  const received = useQuery(receivedChatsQuery)
  const invitations = received.data?.invitations || []
  if (!invitations.length && !rows.length) return null

  return (
    <>
    <section className="received-chats" aria-label="Shared with you">
      {invitations.length > 0 && (
        <ul className="received-chats__invites">
          {invitations.map(invitation => (
            <Invitation
              key={invitation.id}
              invitation={invitation}
              onAnswered={async joined => {
                // The chat's tab opens only once the list holds it.
                await queryClient.invalidateQueries({ queryKey: RECEIVED_CHATS_KEY })
                if (joined) onJoined?.(joined)
              }}
            />
          ))}
        </ul>
      )}
      {rows.length > 0 && (
        <>
          <h3 className="drawer__label drawer__label--section received-chats__label">Shared with you</h3>
          {rows}
        </>
      )}
    </section>
    {ownBelow && <h3 className="drawer__label drawer__label--section received-chats__label">Shared by you</h3>}
    </>
  )
}
