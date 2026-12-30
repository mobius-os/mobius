/* A chat someone shared with the owner, open in a tab of her own Möbius like
   any chat (Shell.jsx). Its grant comes from this Möbius
   (`/api/chat-invites/{id}/open`), which asks the other person's Möbius with
   the guest pass it keeps; the frame then sends its calls through this
   Möbius's relay. The pass never reaches the page. */
import { useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import { BASE, getToken, jsonOrThrow } from '../../api/client.js'
import { chatInvites } from '../../api/chatSharing.js'
import { makeChat } from '../../runtime/chat.js'
import { RECEIVED_CHAT_EMBED_ID } from '../../lib/chatEmbed.js'
import { RECEIVED_CHATS_KEY } from '../../lib/receivedChats.js'
import { SurfaceLoading } from '../ErrorBoundary/LazySurface.jsx'
import Button from '../ui/Button.jsx'
import { shareEnded } from './chatGuestPass.js'
import '../Projects/ProjectShare.css'
import './ReceivedChats.css'

// The frame keeps asking until the other Möbius answers. After this many
// refusals, some four seconds in, the pane says what it is waiting for.
const SAY_AFTER_FAILURES = 4

function ReceivedFrame({ inviteId, chatId, onReady, onEnded, onFailure, onProblem }) {
  const mountRef = useRef(null)
  const told = useRef(null)
  told.current = { onReady, onEnded, onFailure, onProblem }
  useEffect(() => {
    const mount = mountRef.current
    if (!mount) return undefined
    const embed = makeChat({
      appId: RECEIVED_CHAT_EMBED_ID,
      getToken: async () => getToken(),
      storage: null,
      embedUrls: {
        capability: () => `${BASE}/api/chat-invites/${encodeURIComponent(inviteId)}/open`,
        apiRoot: async () => (await jsonOrThrow(await chatInvites.relay(inviteId), 'Chat failed:')).root,
      },
    })
    let handle = null
    let gone = false
    embed({
      mount, chatId, picker: false,
      onReady: () => { if (!gone) told.current.onReady() },
      onError: event => {
        if (gone) return
        if (shareEnded(event?.error)) told.current.onEnded()
        else told.current.onFailure()
      },
    })
      .then(opened => { if (gone) opened.destroy(); else handle = opened })
      .catch(cause => {
        if (gone) return
        if (shareEnded(cause?.message)) told.current.onEnded()
        else told.current.onProblem()
      })
    return () => {
      gone = true
      handle?.destroy()
    }
  }, [inviteId, chatId])
  return <div className="received-chat__frame" ref={mountRef} />
}

// `invite` is the chat's row in the owner's list: null while that loads, when
// it could not (`listFailed`), and for the moment between leaving and closing.
export default function ReceivedChatPane({ invite, listFailed = false }) {
  const queryClient = useQueryClient()
  // 'opening' | 'open' | 'ended' | 'problem'
  const [opened, setState] = useState('opening')
  const [failures, setFailures] = useState(0)
  const state = opened === 'opening' && !invite && listFailed ? 'problem' : opened
  const sharer = invite?.from_handle || 'the person who shared it'
  if (state === 'ended' || state === 'problem') {
    return (
      <div className="project-share project-share--center received-chat__ended">
        <section className="project-share__join" role="alert">
          <span className="project-share__mark"><Users size={22} /></span>
          <h1>{state === 'ended'
            ? 'Your access to this chat has ended'
            : 'The chat couldn’t open'}</h1>
          <span>{state === 'ended'
            ? `Ask ${sharer} to invite you again, or choose Leave in its sidebar menu to take it off your lists.`
            : invite ? `Check your connection. ${sharer}’s Möbius may also be off.` : 'Check your connection.'}</span>
          <Button onClick={() => {
            setState('opening')
            setFailures(0)
            if (!invite) void queryClient.invalidateQueries({ queryKey: RECEIVED_CHATS_KEY })
          }}>Try again</Button>
        </section>
      </div>
    )
  }
  return (
    <div className="received-chat">
      {state === 'opening' && (failures < SAY_AFTER_FAILURES ? <SurfaceLoading label="Opening chat" /> : (
        <p className="received-chat__waiting" role="status">{sharer}’s Möbius isn’t answering. Still trying…</p>
      ))}
      {invite && (
        <ReceivedFrame
          inviteId={invite.id}
          chatId={invite.chat_id}
          onReady={() => {
            setState('open')
            setFailures(0)
          }}
          onFailure={() => setFailures(count => count + 1)}
          onEnded={() => {
            setState('ended')
            void queryClient.invalidateQueries({ queryKey: RECEIVED_CHATS_KEY })
          }}
          onProblem={() => setState('problem')}
        />
      )}
    </div>
  )
}
