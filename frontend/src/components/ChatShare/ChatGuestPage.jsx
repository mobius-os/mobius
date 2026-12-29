/* `/join-chat#<secret>`: a one-use join link opens someone's shared chat in
   this browser with a chat-only session. The pass is kept for this tab only
   (sessionStorage) and the chat opens in the ordinary embedded chat, whose
   one-use grant comes from `/api/chat-guests/embed-capability`. */
import { useEffect, useRef, useState } from 'react'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import { BASE } from '../../api/client.js'
import { makeChat } from '../../runtime/chat.js'
import { CHAT_GUEST_EMBED_ID } from '../../lib/chatEmbed.js'
import Button from '../ui/Button.jsx'
import {
  forgetGuestPass, forgetJoin, grantRefused, guestJoinProblem, joinMayWorkLater, joinToSend,
  readGuestPass, rememberGuestPass,
} from './chatGuestPass.js'
import '../Projects/ProjectShare.css'
import './ChatGuestPage.css'

function releaseSplash() {
  const splash = document.getElementById('splash')
  if (!splash) return
  splash.style.pointerEvents = 'none'
  splash.style.opacity = '0'
  window.setTimeout(() => splash.remove(), 400)
}

// The secret leaves the address bar and history at once; it works once.
function takeSecretFromAddress() {
  const secret = window.location.hash.replace(/^#/, '')
  if (secret) window.history.replaceState(null, '', window.location.pathname + window.location.search)
  return secret
}

// `{ pass }`, or `{ problem, again }`: `again` when the same join may still work.
async function joinWith({ secret, key }) {
  const response = await fetch(`${BASE}/api/chat-guests/join`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ secret, key }),
  })
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    return { problem: guestJoinProblem(response.status, body), again: joinMayWorkLater(response.status) }
  }
  if (typeof body?.pass !== 'string' || typeof body?.chat_id !== 'string') {
    return { problem: guestJoinProblem(0, null), again: true }
  }
  return { pass: { pass: body.pass, chatId: body.chat_id, handle: body.handle || '' } }
}

function GuestChat({ pass, onEnded }) {
  const mountRef = useRef(null)
  const onEndedRef = useRef(onEnded)
  onEndedRef.current = onEnded
  useEffect(() => {
    const mount = mountRef.current
    if (!mount) return undefined
    let current = pass.pass
    const embed = makeChat({
      appId: CHAT_GUEST_EMBED_ID,
      getToken: async () => current,
      storage: null,
      embedUrls: {
        capability: () => `${BASE}/api/chat-guests/embed-capability`,
        // Each grant brings a fresh pass, so access lasts while the tab is used.
        granted: answer => {
          if (typeof answer.pass !== 'string') return
          current = answer.pass
          rememberGuestPass({ ...pass, pass: current })
        },
      },
    })
    let handle = null
    let gone = false
    embed({
      mount, chatId: pass.chatId, picker: false, viewerHandle: pass.handle,
      onError: event => { if (!gone && grantRefused(event?.error)) onEndedRef.current(true) },
    })
      .then(opened => { if (gone) opened.destroy(); else handle = opened })
      .catch(cause => { if (!gone) onEndedRef.current(grantRefused(cause?.message)) })
    return () => {
      gone = true
      handle?.destroy()
    }
  }, [pass])
  return <div className="chat-guest__frame" ref={mountRef} />
}

const HEADINGS = {
  ended: 'Your access to this chat has ended',
  unusable: 'This link doesn’t work any more',
  failed: 'The chat couldn’t open',
}

export default function ChatGuestPage() {
  const [phase, setPhase] = useState('boot')
  // Each try to join; the button on a failed one asks for the next.
  const [attempt, setAttempt] = useState(0)
  // The join not settled yet, for a tab that may not store it.
  const joinRef = useRef(null)
  const [pass, setPass] = useState(null)
  const [problem, setProblem] = useState('')

  useEffect(() => {
    let cancelled = false
    async function open() {
      const secret = takeSecretFromAddress()
      // An unsettled join comes first: a pass kept here may be another chat's.
      const join = joinToSend(secret) || joinRef.current
      joinRef.current = join
      // Opened again in the tab that used the link: the pass it kept.
      const kept = readGuestPass()
      if (!join && kept) { setPass(kept); setPhase('chat'); return }
      if (!join) { setProblem(guestJoinProblem(410, null)); setPhase('unusable'); return }
      const joined = await joinWith(join).catch(() => ({ problem: guestJoinProblem(0, null), again: true }))
      if (cancelled) return
      if (!joined.again) { joinRef.current = null; forgetJoin() }
      if (joined.problem) { setProblem(joined.problem); setPhase(joined.again ? 'failed' : 'unusable'); return }
      rememberGuestPass(joined.pass)
      setPass(joined.pass)
      setPhase('chat')
    }
    void open()
    releaseSplash()
    return () => { cancelled = true }
  }, [attempt])

  if (phase === 'boot') return <div className="project-share project-share--center" aria-busy="true" />
  if (HEADINGS[phase]) return (
    <main className="project-share project-share--center">
      <section className="project-share__join" role="alert">
        <span className="project-share__mark"><Users size={22} /></span>
        <p>Shared chat</p>
        <h1>{HEADINGS[phase]}</h1>
        <span>{phase === 'ended' ? 'Ask the person who shared it for a new link if you still need it.' : problem}</span>
        {phase === 'failed' && <Button onClick={() => { setPhase('boot'); setAttempt(count => count + 1) }}>Try again</Button>}
      </section>
    </main>
  )
  return (
    <main className="chat-guest">
      <header className="chat-guest__head">
        <span className="chat-guest__title">Shared chat</span>
        {pass.handle && <span className="chat-guest__who">You’re {pass.handle}</span>}
      </header>
      <GuestChat pass={pass} onEnded={ended => {
        // A pass that still works stays for a reload; an ended one goes.
        if (ended) forgetGuestPass()
        setProblem(guestJoinProblem(0, null))
        setPhase(ended ? 'ended' : 'failed')
      }} />
    </main>
  )
}
