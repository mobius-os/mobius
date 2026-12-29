/* A chat someone shared with the owner, open in her own Möbius. Its grant
   comes from this Möbius (`/api/chat-invites/{id}/open`), which asks the
   other person's Möbius with the guest pass it keeps; the frame then sends
   its calls through this Möbius's relay. The pass never reaches the page. */
import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQueryClient } from '@tanstack/react-query'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import { BASE, getToken, jsonOrThrow } from '../../api/client.js'
import { chatInvites } from '../../api/chatSharing.js'
import { makeChat } from '../../runtime/chat.js'
import { CHAT_GUEST_EMBED_ID } from '../../lib/chatEmbed.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import { BackLink } from '../Projects/BackLink.jsx'
import Button from '../ui/Button.jsx'
import { RECEIVED_CHATS_KEY } from './ReceivedChats.jsx'
import { shareEnded } from './chatGuestPass.js'
import '../ui/overlayLayer.css'
import '../Projects/ProjectShare.css'
import './ChatGuestPage.css'
import './ReceivedChats.css'

function ReceivedFrame({ invite, onEnded, onProblem }) {
  const mountRef = useRef(null)
  const ended = useRef(onEnded)
  ended.current = onEnded
  const problem = useRef(onProblem)
  problem.current = onProblem
  useEffect(() => {
    const mount = mountRef.current
    if (!mount) return undefined
    const embed = makeChat({
      appId: CHAT_GUEST_EMBED_ID,
      getToken: async () => getToken(),
      storage: null,
      embedUrls: {
        capability: () => `${BASE}/api/chat-invites/${encodeURIComponent(invite.id)}/open`,
        apiRoot: async () => (await jsonOrThrow(await chatInvites.relay(invite.id), 'Chat failed:')).root,
      },
    })
    let handle = null
    let gone = false
    embed({
      mount, chatId: invite.chat_id, picker: false,
      onError: event => { if (!gone && shareEnded(event?.error)) ended.current() },
    })
      .then(opened => { if (gone) opened.destroy(); else handle = opened })
      .catch(cause => {
        if (gone) return
        if (shareEnded(cause?.message)) ended.current()
        else problem.current()
      })
    return () => {
      gone = true
      handle?.destroy()
    }
  }, [invite.id, invite.chat_id])
  return <div className="chat-guest__frame" ref={mountRef} />
}

export default function ReceivedChatPane({ invite, onClose }) {
  const queryClient = useQueryClient()
  const { host, layerClass, focus } = useOverlayHost('window')
  const dialogRef = useRef(null)
  const [state, setState] = useState('open')
  const [leaveFailed, setLeaveFailed] = useState(false)
  useDialogFocus({ open: true, containerRef: dialogRef, onClose, ...focus })
  const refresh = () => queryClient.invalidateQueries({ queryKey: RECEIVED_CHATS_KEY })

  async function leave() {
    if (!(await confirmDialog({
      title: 'Leave this chat?',
      message: `It goes from your list. ${invite.from_handle} can invite you again.`,
      confirmLabel: 'Leave',
      tone: 'danger',
    }))) return
    const response = await chatInvites.leave(invite.id).catch(() => null)
    // 404: it already left the list, from another screen.
    const left = response?.ok || response?.status === 404
    setLeaveFailed(!left)
    if (!left) return
    refresh()
    onClose()
  }

  if (!host) return null
  return createPortal(
    <div className={layerClass}>
      <section
        ref={dialogRef}
        className="chat-guest received-chat"
        role="dialog"
        aria-modal="true"
        aria-label={`${invite.chat_title || 'Shared chat'}, from ${invite.from_handle}`}
      >
        <header className="chat-guest__head received-chat__head">
          <BackLink to="Shared" named={false} onClick={onClose} />
          <span className="chat-guest__title">{invite.chat_title || 'Shared chat'}</span>
          {leaveFailed
            ? <span className="chat-guest__who" role="alert">Couldn’t leave. Try again.</span>
            : <span className="chat-guest__who">{invite.from_handle}</span>}
          <Button size="sm" variant="ghost" onClick={leave}>Leave</Button>
        </header>
        {state === 'open' ? (
          <ReceivedFrame
            invite={invite}
            onEnded={() => { setState('ended'); refresh() }}
            onProblem={() => setState('problem')}
          />
        ) : (
          <div className="project-share project-share--center received-chat__ended">
            <section className="project-share__join" role="alert">
              <span className="project-share__mark"><Users size={22} /></span>
              <h1>{state === 'ended'
                ? 'Your access to this chat has ended'
                : 'The chat couldn’t open'}</h1>
              <span>{state === 'ended'
                ? `Ask ${invite.from_handle} to invite you again, or leave it to take it off your list.`
                : `Check your connection. ${invite.from_handle}’s Möbius may also be off.`}</span>
              {state === 'problem' && <Button onClick={() => setState('open')}>Try again</Button>}
            </section>
          </div>
        )}
      </section>
    </div>,
    host,
  )
}
