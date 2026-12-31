/* `/view-chat#<token>`: a chat someone made public, read only, without
   signing in. It draws only what the server's allow-listed projection
   returns (routes/chat_public): people's messages with their authors, the
   agent's replies and the images in them. No owner token is read or sent:
   every request is a plain fetch, and the page re-reads on each `changed`. */
import { useEffect, useState } from 'react'
import { BASE } from '../../api/client.js'
import { StandardMarkdown } from '../ChatView/markdown/BlockRenderer.jsx'
import { followPublicChat, publicChatView } from './publicChatView.js'
import '../ChatView/ChatView.css'
import './PublicChatPage.css'

function releaseSplash() {
  const splash = document.getElementById('splash')
  if (!splash) return
  splash.style.pointerEvents = 'none'
  splash.style.opacity = '0'
  window.setTimeout(() => splash.remove(), 400)
}

function tokenInAddress() {
  return window.location.hash.replace(/^#/, '')
}

const publicPath = token => `${BASE}/api/public-chats/${encodeURIComponent(token)}`

// The chat as the server projects it, kept live: one read now and one each time
// the stream says to, never two at once (a change during a read reads again
// once it lands). A link that was turned off answers 404, which takes the chat
// off the page. `{ status: 'loading' | 'ready' | 'gone' | 'error', chat }`.
function usePublicChat(token) {
  const [state, setState] = useState({ status: 'loading', chat: null })
  useEffect(() => {
    if (!token) { setState({ status: 'gone', chat: null }); return undefined }
    let stopped = false
    let reading = false
    let again = false
    let unfollow = () => {}
    async function read() {
      if (reading) { again = true; return }
      reading = true
      try {
        do {
          again = false
          const response = await fetch(publicPath(token), { credentials: 'omit', cache: 'no-store', referrerPolicy: 'no-referrer' })
          if (stopped) return
          if (response.status === 404 || response.status === 410) {
            setState({ status: 'gone', chat: null })
            unfollow()
            return
          }
          if (!response.ok) throw new Error(String(response.status))
          const chat = publicChatView(await response.json())
          if (!stopped) setState({ status: 'ready', chat })
        } while (again && !stopped)
      } catch {
        if (!stopped) setState(current => (current.chat ? current : { status: 'error', chat: null }))
      } finally { reading = false }
    }
    unfollow = followPublicChat(`${publicPath(token)}/events`, () => { void read() })
    void read()
    return () => { stopped = true; unfollow() }
  }, [token])
  return state
}

function PublicMessage({ message }) {
  return (
    <li className={`chat__msg chat__msg--${message.role}${message.role === 'user' ? ' chat__msg--others' : ''}`}>
      {message.role === 'user' && message.author && <span className="chat__author">{message.author}</span>}
      <div className={`chat__text chat__text--${message.role}`}>
        {message.markdown
          ? <StandardMarkdown text={message.text} literalTags={message.role === 'user'} />
          : message.text}
      </div>
    </li>
  )
}

export default function PublicChatPage() {
  const [token, setToken] = useState(tokenInAddress)
  const { status, chat } = usePublicChat(token)
  useEffect(() => { releaseSplash() }, [])
  useEffect(() => {
    const follow = () => setToken(tokenInAddress())
    window.addEventListener('hashchange', follow)
    return () => window.removeEventListener('hashchange', follow)
  }, [])
  useEffect(() => {
    if (chat?.title) document.title = chat.title
  }, [chat?.title])

  if (status === 'loading') return <div className="public-chat public-chat--center" aria-busy="true" />
  if (status === 'gone' || status === 'error') return (
    <main className="public-chat public-chat--center">
      <section className="public-chat__notice" role="alert">
        <h1>{status === 'gone' ? 'This link doesn’t work any more' : 'This chat couldn’t load'}</h1>
        <p>{status === 'gone'
          ? 'The person who shared it may have turned the link off.'
          : 'Check your connection and reload the page.'}</p>
      </section>
    </main>
  )
  return (
    <main className="public-chat">
      <header className="public-chat__head">
        <h1>{chat.title || 'Shared chat'}</h1>
        <span>Read only</span>
      </header>
      <div className="public-chat__scroll">
        <ul className="chat__list public-chat__list">
          {chat.messages.map(message => <PublicMessage key={message.cid} message={message} />)}
        </ul>
      </div>
    </main>
  )
}
