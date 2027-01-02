/* A chat someone shared with the owner, open in a tab of her own Möbius like
   any chat (Shell.jsx). Its grant comes from this Möbius
   (`/api/chat-invites/{id}/open`), which asks the other person's Möbius with
   the guest pass it keeps; the frame then sends its calls through this
   Möbius's relay. The pass never reaches the page. Her own agent can be asked
   here too, from her own Möbius (OwnAgent.jsx), and joins a task the agents
   there work on together only after her yes, given here, outside the frame. */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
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
import OwnAgent, { ownAgentClass, useOwnAgent } from './OwnAgent.jsx'
import { SharedTaskAsk, useSharedTask } from './SharedTask.jsx'
import '../Projects/ProjectShare.css'
import './ReceivedChats.css'

// The frame keeps asking until the other Möbius answers. After this many
// refusals, some four seconds in, the pane says what it is waiting for.
const SAY_AFTER_FAILURES = 4

function ReceivedFrame({ inviteId, chatId, handleRef, onReady, onEnded, onFailure, onProblem }) {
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
      .then(opened => { if (gone) opened.destroy(); else { handle = opened; handleRef.current = opened } })
      .catch(cause => {
        if (gone) return
        if (shareEnded(cause?.message)) told.current.onEnded()
        else told.current.onProblem()
      })
    return () => {
      gone = true
      handleRef.current = null
      handle?.destroy()
    }
  }, [inviteId, chatId, handleRef])
  return <div className="received-chat__frame" ref={mountRef} />
}

// `invite` is the chat's row in the owner's list: null while that loads, when
// it could not (`listFailed`), and for the moment between leaving and closing.
// `active` is whether the pane is on screen, `renderChat` draws one of the
// owner's own chats (OwnAgent).
export default function ReceivedChatPane({ invite, listFailed = false, active = true, renderChat }) {
  const queryClient = useQueryClient()
  const paneRef = useRef(null)
  const frameRef = useRef(null)
  const own = useOwnAgent(invite, frameRef)
  // 'opening' | 'open' | 'ended' | 'problem'
  const [opened, setState] = useState('opening')
  const [failures, setFailures] = useState(0)
  const state = opened === 'opening' && !invite && listFailed ? 'problem' : opened
  const sharer = invite?.from_handle || 'the person who shared it'
  const inviteId = invite?.id || null
  const { task, can, busy, failed, act } = useSharedTask(inviteId, {
    look: () => chatInvites.sharedTask(inviteId, 'look'),
    stop: id => chatInvites.sharedTask(inviteId, 'stop', { id }),
    answer: given => chatInvites.sharedTask(inviteId, 'answer', given),
  }, { moved: own.taskMoved, poll: false, enabled: !!inviteId && state === 'open' })
  const stop = useCallback(id => act('stop', id), [act])
  const shared = useMemo(() => ({ task, can, busy, failed, stop }), [task, can, busy, failed, stop])
  const { pick } = own
  // Once it joins, she writes to her own agent and sees what it does and asks.
  const answer = async given => {
    const joined = await act('answer', given)
    if (given.yes && joined?.you === 'in' && !joined.ending) void pick()
  }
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
  return <div className="received-chat-pane">
    {task?.you === 'asked' && !task.ending && <SharedTaskAsk task={task} busy={busy} failed={failed} onAnswer={answer} />}
    <div ref={paneRef} className={`received-chat${ownAgentClass(own)}`}>
      {own.kept && state === 'open' && (
        <OwnAgent own={own} shared={shared} active={active} sharer={sharer} paneRef={paneRef} renderChat={renderChat} />
      )}
      {state === 'opening' && (failures < SAY_AFTER_FAILURES ? <SurfaceLoading label="Opening chat" /> : (
        <p className="received-chat__waiting" role="status">{sharer}’s Möbius isn’t answering. Still trying…</p>
      ))}
      {invite && (
        <ReceivedFrame
          inviteId={invite.id}
          chatId={invite.chat_id}
          handleRef={frameRef}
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
  </div>
}
