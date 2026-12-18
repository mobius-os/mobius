import { useEffect, useRef, useState } from 'react'
import LogOut from 'lucide-react/dist/esm/icons/log-out.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import {
  api, BASE, clearEphemeralAuthSession, jsonOrThrow, setEphemeralAuthSession,
} from '../../api/client.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import {
  endGuestFileDrafts, forgetGuestFileDrafts, guestDraftSession, guestFileTextToCopy,
} from '../../lib/projectFileDrafts.js'
import { unsavedTextSnapshot } from '../../lib/unsavedText.js'
import SharedProjectWorkspace from './SharedProjectWorkspace.jsx'
import './Projects.css'
import './ProjectShare.css'

function routeProjectId() {
  try {
    const prefix = `${BASE}/shared/project/`
    return window.location.pathname.startsWith(prefix)
      ? decodeURIComponent(window.location.pathname.slice(prefix.length).split('/')[0])
      : ''
  } catch {
    return ''
  }
}

function sessionKey(projectId) {
  return `mobius:project-session:${projectId}`
}

// The session is over in this tab: its pass goes, returned (or '') so the end
// screen can tell which session's text is left.
function dropSessionPass(projectId) {
  let token = ''
  try {
    token = sessionStorage.getItem(sessionKey(projectId)) || ''
    sessionStorage.removeItem(sessionKey(projectId))
  } catch { /* ignore */ }
  return token
}

// A member's own Möbius opens their accepted project as
// `/shared/project/<id>#access=<token>`. Move that pass into this tab's
// session at once so it leaves the address bar and history.
function adoptHandedAccess(projectId) {
  try {
    const match = /^#access=([A-Za-z0-9._-]{20,4096})$/.exec(window.location.hash)
    if (!projectId || !match) return
    sessionStorage.setItem(sessionKey(projectId), match[1])
    window.history.replaceState(null, '', window.location.pathname + window.location.search)
  } catch { /* the tab falls back to the ordinary expired-session screen */ }
}

// The text a guest still has unsaved as their session ends: what the open
// editors held (`open`), and file typing that session kept in this tab
// (lib/projectFileDrafts.js) that none held, such as a file not reopened
// since a reload. An Instructions draft and a file's typing can be for the
// same file, so each is told apart by its label too.
const unsavedKeyOf = entry => `${entry.label}\u0000${entry.path}`
function unsavedTextToCopy(open, kept) {
  const held = new Set(open.map(unsavedKeyOf))
  return [...open, ...kept.filter(entry => !held.has(unsavedKeyOf(entry)))]
}

// The session that ended in this tab, so a reload of the end screen lists
// exactly its text: its identity, and the open editors' text as it was at
// the end, newer than what was last kept and gone from memory on a reload.
function endedKey(projectId) {
  return `mobius:project-ended:${projectId}`
}

// The guest's session (its access `token`, '' when unknown) ended: the text
// to copy. Written here, once, rather than by the editors, which stop
// writing as their access ends.
function endSession(projectId, token) {
  const session = token ? guestDraftSession(token) : null
  const open = unsavedTextSnapshot()
  if (!projectId) return open
  try {
    sessionStorage.setItem(endedKey(projectId), JSON.stringify({ session, open }))
  } catch {
    // Too large for this tab's storage: a reload lists the session's kept
    // typing, as last written.
    try { sessionStorage.setItem(endedKey(projectId), JSON.stringify({ session, open: [] })) } catch { /* ignore */ }
  }
  return unsavedTextToCopy(open, session ? endGuestFileDrafts(projectId, session) : [])
}

// Done with the end screen: the project's guest text in this tab goes.
function forgetEndedSession(projectId) {
  forgetGuestFileDrafts(projectId)
  try { sessionStorage.removeItem(endedKey(projectId)) } catch { /* ignore */ }
}

// The end screen reloaded: the ended session's text, and nothing when it is
// not known which session ended.
function endedSessionText(projectId) {
  let ended = null
  try { ended = JSON.parse(sessionStorage.getItem(endedKey(projectId)) || 'null') } catch { /* unreadable */ }
  if (!Array.isArray(ended?.open)) return []
  return unsavedTextToCopy(ended.open, ended.session ? guestFileTextToCopy(ended.session) : [])
}

function releaseSplash() {
  const splash = document.getElementById('splash')
  if (!splash) return
  splash.style.pointerEvents = 'none'
  splash.style.opacity = '0'
  window.setTimeout(() => splash.remove(), 400)
}

// The text a guest had not saved when their session ended, to copy before it
// is gone. Read-only: nothing here reads or writes the project.
export function UnsavedTextToCopy({ drafts, onDone }) {
  const [copied, setCopied] = useState('')
  async function copy(entry) {
    try { await navigator.clipboard.writeText(entry.text); setCopied(unsavedKeyOf(entry)) } catch { setCopied('') }
  }
  return (
    <section className="project-share__unsaved" aria-labelledby="project-share-unsaved-title">
      <h2 id="project-share-unsaved-title">Your unsaved text</h2>
      <p>This wasn’t saved before your access ended. Copy anything you want to keep: it’s gone once you leave this page.</p>
      {drafts.map((entry, index) => (
        <div key={unsavedKeyOf(entry)} className="project-share__unsaved-item">
          <label htmlFor={`unsaved-${index}`}>{entry.label} <code>{entry.path}</code></label>
          <textarea id={`unsaved-${index}`} readOnly rows={6} value={entry.text} onFocus={event => event.target.select()} />
          <button type="button" onClick={() => void copy(entry)}>{copied === unsavedKeyOf(entry) ? 'Copied' : 'Copy'}</button>
        </div>
      ))}
      <button type="button" className="project-share__unsaved-done" onClick={onDone}>Done</button>
    </section>
  )
}

export default function ProjectShare() {
  const initialProjectId = routeProjectId()
  const [phase, setPhase] = useState('boot')
  const [projectId, setProjectId] = useState(initialProjectId)
  const [projectSeed, setProjectSeed] = useState(null)
  const [displayName, setDisplayName] = useState('')
  const [error, setError] = useState('')
  const [joining, setJoining] = useState(false)
  // Unsaved text the guest had typed when their session ended: the end
  // screen shows it to copy, with no project data or access.
  const [leftBehind, setLeftBehind] = useState([])

  useEffect(() => {
    if (initialProjectId) {
      adoptHandedAccess(initialProjectId)
      let token = ''
      try { token = sessionStorage.getItem(sessionKey(initialProjectId)) || '' } catch { /* ignore */ }
      if (token) {
        setEphemeralAuthSession(token, null)
        setPhase('workspace')
      } else {
        // The ended session's text outlives a reload of the end screen.
        setLeftBehind(endedSessionText(initialProjectId))
        setPhase('expired')
      }
    } else {
      setPhase('invite')
    }
    releaseSplash()
  }, [initialProjectId])

  // Taken before the project's screen goes, while its editors still hold
  // their text, and only once: every request that meets the ended session
  // reports it, and a later report comes after the screen is gone.
  const endedRef = useRef(false)
  function end() {
    if (endedRef.current) return
    endedRef.current = true
    setLeftBehind(endSession(projectId, projectId ? dropSessionPass(projectId) : ''))
    setPhase('expired')
  }
  const endRef = useRef(end)
  endRef.current = end

  useEffect(() => {
    const expired = () => endRef.current()
    window.addEventListener('mobius:ephemeral-auth-expired', expired)
    return () => window.removeEventListener('mobius:ephemeral-auth-expired', expired)
  }, [])

  // The unsaved text lives only in this tab now: closing or reloading it asks.
  const holdingText = leftBehind.length > 0
  useEffect(() => {
    if (!holdingText) return undefined
    const onBeforeUnload = event => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [holdingText])

  async function join(event) {
    event.preventDefault()
    const name = displayName.trim()
    const secret = window.location.hash.replace(/^#/, '')
    if (!name || !secret || joining) return
    setJoining(true); setError('')
    try {
      const payload = await jsonOrThrow(await api.projects.redeemInvite({
        invite: secret, display_name: name,
      }), 'Invitation failed:')
      setEphemeralAuthSession(payload.access_token, null)
      try { sessionStorage.setItem(sessionKey(payload.project.id), payload.access_token) } catch { /* tab remains usable */ }
      setProjectId(payload.project.id)
      setProjectSeed(payload.project)
      window.history.replaceState(null, '', `${BASE}/shared/project/${encodeURIComponent(payload.project.id)}`)
      setPhase('workspace')
    } catch (cause) {
      setError(cause?.message || 'This invitation could not be accepted.')
    } finally { setJoining(false) }
  }

  // An invitation opens once, so leaving asks first.
  async function leave() {
    if (!(await confirmDialog({
      title: 'Leave this project?',
      message: 'You’ll need a new invitation to come back.',
      confirmLabel: 'Leave',
      tone: 'danger',
    }))) return
    end()
    clearEphemeralAuthSession()
  }

  if (phase === 'boot') return <div className="project-share project-share--center" aria-busy="true" />
  if (phase === 'invite') return (
    <main className="project-share project-share--center">
      <section className="project-share__join" aria-labelledby="project-share-join-title">
        <span className="project-share__mark"><Users size={22} /></span>
        <p>Private project invitation</p>
        <h1 id="project-share-join-title">Work together, right here</h1>
        <span>Your access is limited to the project in this invitation. The owner can change your role or remove access at any time.</span>
        <form onSubmit={join}>
          <label htmlFor="project-share-name">Your name</label>
          <input id="project-share-name" autoFocus autoComplete="name" maxLength={128} value={displayName} placeholder="How collaborators will see you" onChange={event => setDisplayName(event.target.value)} />
          <button type="submit" disabled={joining || !displayName.trim() || !window.location.hash}>{joining ? 'Joining…' : 'Join project'}</button>
        </form>
        {error && <div className="project-share__error" role="alert">{error}</div>}
      </section>
    </main>
  )
  if (phase === 'expired') return (
    <main className="project-share project-share--center">
      <section className="project-share__join" role="alert">
        <span className="project-share__mark"><Users size={22} /></span>
        <p>Project access</p><h1>This session has ended</h1>
        <span>Ask the project owner for a new invitation if you still need access.</span>
      </section>
      {leftBehind.length > 0 && <UnsavedTextToCopy drafts={leftBehind} onDone={() => { forgetEndedSession(projectId); setLeftBehind([]) }} />}
    </main>
  )

  return (
    <SharedProjectWorkspace
      projectId={projectId}
      projectSeed={projectSeed}
      exit={{ label: 'Leave', icon: LogOut, onClick: leave }}
    />
  )
}
