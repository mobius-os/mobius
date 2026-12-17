import { useEffect, useRef, useState } from 'react'
import LogOut from 'lucide-react/dist/esm/icons/log-out.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import {
  api, BASE, clearEphemeralAuthSession, jsonOrThrow, setEphemeralAuthSession,
} from '../../api/client.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import {
  adoptTabSession, forgetGuestSession, guestSession, inviteDigest, keepGuestSession, projectForInvite,
  replaceGuestToken,
} from '../../lib/projectGuestSession.js'
import { unsavedKnowledgeSnapshot } from '../../lib/unsavedKnowledge.js'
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

// A member's own Möbius opens their accepted project as
// `/shared/project/<id>#access=<token>`. Keep that pass for this browser at
// once so it leaves the address bar and history.
function adoptHandedAccess(projectId) {
  try {
    const match = /^#access=([A-Za-z0-9._-]{20,4096})$/.exec(window.location.hash)
    if (!projectId || !match) return
    keepGuestSession(projectId, { token: match[1] })
    window.history.replaceState(null, '', window.location.pathname + window.location.search)
  } catch { /* the tab falls back to the ordinary expired-session screen */ }
}

// A tab left open for days renews its pass too: a day after the last
// renewal, checked hourly and whenever the guest comes back to the tab.
const RENEW_AFTER_MS = 24 * 60 * 60 * 1000
const RENEW_CHECK_MS = 60 * 60 * 1000

// The pass for this visit: a fresh one while the membership lasts, the same
// one while the owner's Möbius can't renew it, or '' once the session has
// ended (the request layer has then reported it).
async function renewedPass(projectId, token) {
  try {
    const response = await api.projects.renewMemberAccess(projectId)
    const fresh = response.ok ? (await response.json())?.access_token : ''
    return typeof fresh === 'string' && fresh ? fresh : token
  } catch (cause) {
    return cause?.message === 'EMBED_AUTH_EXPIRED' ? '' : token
  }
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
    try { await navigator.clipboard.writeText(entry.text); setCopied(entry.path) } catch { setCopied('') }
  }
  return (
    <section className="project-share__unsaved" aria-labelledby="project-share-unsaved-title">
      <h2 id="project-share-unsaved-title">Your unsaved text</h2>
      <p>This wasn’t saved before your access ended. Copy anything you want to keep: it’s gone once you leave this page.</p>
      {drafts.map(entry => (
        <div key={entry.path} className="project-share__unsaved-item">
          <label htmlFor={`unsaved-${entry.path}`}>{entry.label} <code>{entry.path}</code></label>
          <textarea id={`unsaved-${entry.path}`} readOnly rows={6} value={entry.text} onFocus={event => event.target.select()} />
          <button type="button" onClick={() => void copy(entry)}>{copied === entry.path ? 'Copied' : 'Copy'}</button>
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
  // Unsaved Knowledge text the guest had typed when their session ended:
  // the end screen shows it to copy, with no project data or access.
  const [leftBehind, setLeftBehind] = useState([])
  // The pass this tab works with: it renews, forgets or leaves only that one.
  const pass = useRef({ projectId: '', token: '' })

  function begin(id, token) {
    pass.current = { projectId: id, token, since: Date.now() }
    setEphemeralAuthSession(token, null)
  }

  useEffect(() => {
    let cancelled = false
    async function open() {
      let id = initialProjectId
      if (id) {
        adoptHandedAccess(id)
      } else {
        // The invitation works once: opened again in the browser that
        // used it, it returns to its project.
        const secret = window.location.hash.replace(/^#/, '')
        id = secret ? projectForInvite(await inviteDigest(secret)) : ''
        if (cancelled) return
        if (!id) { setPhase('invite'); return }
        window.history.replaceState(null, '', `${BASE}/shared/project/${encodeURIComponent(id)}`)
        setProjectId(id)
      }
      const kept = guestSession(id) || adoptTabSession(id)
      if (!kept) { setPhase('expired'); return }
      begin(id, kept.token)
      const token = await renewedPass(id, kept.token)
      if (cancelled || !token) return
      if (token !== kept.token) {
        replaceGuestToken(id, kept.token, token)
        begin(id, token)
      }
      setPhase('workspace')
    }
    void open()
    releaseSplash()
    return () => { cancelled = true }
  }, [initialProjectId])

  useEffect(() => {
    if (phase !== 'workspace') return undefined
    let renewing = false
    async function refresh() {
      const { projectId: id, token, since } = pass.current
      if (renewing || !token || document.visibilityState === 'hidden' || Date.now() - since < RENEW_AFTER_MS) return
      renewing = true
      const fresh = await renewedPass(id, token)
      renewing = false
      if (!fresh || pass.current.token !== token) return
      replaceGuestToken(id, token, fresh)
      begin(id, fresh)
    }
    const timer = window.setInterval(refresh, RENEW_CHECK_MS)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [phase])

  useEffect(() => {
    const expired = () => {
      forgetGuestSession(pass.current.projectId, pass.current.token)
      // Taken before the project's screen goes, while its drafts still exist,
      // and only once: every request that meets the ended session reports it,
      // and a later report comes after the screen (and its drafts) are gone.
      setLeftBehind(current => (current.length ? current : unsavedKnowledgeSnapshot()))
      setPhase('expired')
    }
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
      keepGuestSession(payload.project.id, { token: payload.access_token, invite: await inviteDigest(secret) })
      begin(payload.project.id, payload.access_token)
      setProjectId(payload.project.id)
      setProjectSeed(payload.project)
      window.history.replaceState(null, '', `${BASE}/shared/project/${encodeURIComponent(payload.project.id)}`)
      setPhase('workspace')
    } catch (cause) {
      setError(cause?.message || 'This invitation could not be accepted.')
    } finally { setJoining(false) }
  }

  // An invitation opens once, so leaving asks first. Leaving ends the
  // membership on the owner's Möbius, not only in this browser.
  async function leave() {
    if (!(await confirmDialog({
      title: 'Leave this project?',
      message: 'You’ll need a new invitation to come back. Chats you haven’t shared are deleted.',
      confirmLabel: 'Leave',
      tone: 'danger',
    }))) return
    const { projectId: id, token } = pass.current
    for (;;) {
      try {
        if ((await api.projects.leaveProject(id)).ok) break
      } catch (cause) {
        // Already ended; the request layer has shown that.
        if (cause?.message === 'EMBED_AUTH_EXPIRED') return
      }
      if (!(await confirmDialog({
        title: 'Couldn’t leave the project',
        message: 'Check your connection and try again.',
        confirmLabel: 'Try again',
      }))) return
    }
    forgetGuestSession(id, token)
    clearEphemeralAuthSession()
    setPhase('expired')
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
      {leftBehind.length > 0 && <UnsavedTextToCopy drafts={leftBehind} onDone={() => setLeftBehind([])} />}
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
