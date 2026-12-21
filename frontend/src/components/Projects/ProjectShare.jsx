import { useEffect, useRef, useState } from 'react'
import LogOut from 'lucide-react/dist/esm/icons/log-out.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import {
  api, BASE, clearEphemeralAuthSession, jsonOrThrow, setEphemeralAuthSession,
} from '../../api/client.js'
import { cancelConfirmDialog, confirmDialog } from '../../lib/confirmDialog.js'
import {
  adoptRenewedToken, enterGuestSession, forgetGuestSession, guestSession, inviteDigest, openGuestSession,
  projectForInvite, RENEW_CHECK_MS, renewalDue,
} from '../../lib/projectGuestSession.js'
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

// A member's own Möbius opens their accepted project as
// `/shared/project/<id>#access=<token>`. Keep that pass at once so it
// leaves the address bar and history; this tab works with it whether or not
// the browser could keep it. '' when none was handed over.
function adoptHandedAccess(projectId) {
  try {
    const match = /^#access=([A-Za-z0-9._-]{20,4096})$/.exec(window.location.hash)
    if (!projectId || !match) return ''
    enterGuestSession(projectId, { token: match[1] })
    window.history.replaceState(null, '', window.location.pathname + window.location.search)
    return match[1]
  } catch {
    return ''
  }
}

// What renewing the pass came to: `{ token }`, a fresh one while the
// membership lasts; `{ ended: true }` once the session has ended (the request
// layer has then reported it); or `{}` when the owner's Möbius gave no usable
// answer in time, and the pass in hand goes on working.
async function renewal(projectId) {
  try {
    const response = await api.projects.renewMemberAccess(projectId)
    const fresh = response.ok ? (await response.json())?.access_token : ''
    return typeof fresh === 'string' && fresh ? { token: fresh } : {}
  } catch (cause) {
    return cause?.message === 'EMBED_AUTH_EXPIRED' ? { ended: true } : {}
  }
}

// How one attempt to leave with the pass `pass` holds ended: 'left' once
// the owner's Möbius confirms the membership ended; 'ended' when it refused
// this pass, as it does after an earlier attempt whose answer was lost (the
// request layer has then reported that the session ended); 'replaced' when
// it refused the pass sent and the page has renewed it since, so only the
// current pass can answer; 'unknown' otherwise (no answer in time, or a
// refusal that does not show the pass was replaced), so the membership may
// or may not have ended.
async function leaveOutcome(pass) {
  const sent = pass.current.token
  try {
    const response = await api.projects.leaveProject(pass.current.projectId)
    if (response.ok) return 'left'
    const renewed = !!pass.current.token && pass.current.token !== sent
    return response.status === 401 && renewed ? 'replaced' : 'unknown'
  } catch (cause) {
    return cause?.message === 'EMBED_AUTH_EXPIRED' ? 'ended' : 'unknown'
  }
}

// The pass a tab works with: it renews, forgets or leaves only that one.
// `renewedAt` is when it was issued or last renewed (0: not known), and
// `triedAt` when renewing it was last attempted.
function holdPass(pass, projectId, token, renewedAt = 0) {
  pass.current = { projectId, token, renewedAt, triedAt: 0 }
  setEphemeralAuthSession(token, null)
  // Which session this tab holds, written as it starts, while the tab's
  // storage has room: its end screen still knows it after a reload, however
  // full the tab is by the time it ends (`endSession`).
  try {
    sessionStorage.setItem(endedKey(projectId), JSON.stringify({ session: guestDraftSession(token), open: [] }))
  } catch { /* no room even now: a reload of its end screen offers nothing */ }
}

// The session is over (ended, or left): an answer still on its way for the
// pass, a renewal's or Leave's, finds no pass to go on with.
function endPass(pass) {
  pass.current = { ...pass.current, token: '' }
}

// Renew the pass a tab holds; true once the session has ended.
async function renewHeldPass(pass) {
  const held = pass.current
  held.triedAt = Date.now()
  const outcome = await renewal(held.projectId)
  if (outcome.token && pass.current === held) {
    holdPass(pass, held.projectId, adoptRenewedToken(held.projectId, held.token, outcome.token), Date.now())
  }
  return !!outcome.ended
}

// The text a guest still has unsaved as their session ends: what the open
// editors held (`open`), and file typing that session kept in this tab
// (lib/projectFileDrafts.js) that none held, such as a file not reopened
// since a reload. A kept copy is left out only when it is an earlier copy of
// an open editor's text: that editor wrote it for the same path, or reopened
// it. A path alone never says so: a draft kept for a file moved elsewhere
// can name the path another file is open at now, and is offered on its own.
const supersedes = (open, kept) => (open.writer && open.writer === kept.writer && open.path === kept.path)
  || (open.adopted && open.adopted === kept.key)
function unsavedTextToCopy(open, kept) {
  return [...open, ...kept.filter(entry => !open.some(held => supersedes(held, entry)))]
}
// Tells entries apart on the end screen: a kept copy by its record, open
// text by its label (an Instructions draft and a file's typing can be for
// the same file) and path.
const unsavedKeyOf = entry => entry.key ?? `${entry.label}\u0000${entry.path}`

// The guest session of this tab (`holdPass`), so a reload of its end screen
// lists exactly its text: its identity, and once it ended, the open editors'
// text as it was then, newer than what was last kept and gone from memory on
// a reload.
function endedKey(projectId) {
  return `mobius:project-ended:${projectId}`
}

// The guest's session (its pass `token`, '' when unknown) ended: the text
// to copy. Written here, once, rather than by the editors, which stop
// writing as their access ends. A renewed pass is the same session.
function endSession(projectId, token) {
  const open = unsavedTextSnapshot()
  if (!projectId) return open
  const session = token ? guestDraftSession(token) : sessionHeld(projectId)
  try {
    sessionStorage.setItem(endedKey(projectId), JSON.stringify({ session, open }))
  } catch {
    // Too large for this tab's storage: at least which session ended, so a
    // reload lists its kept typing, as last written. The ending may have
    // freed room for that (its pass is gone); if not, the session as it
    // started stays (`holdPass`).
    try { sessionStorage.setItem(endedKey(projectId), JSON.stringify({ session, open: [] })) } catch { /* ignore */ }
  }
  return unsavedTextToCopy(open, session ? endGuestFileDrafts(projectId, session) : [])
}

// Done with the end screen: the project's guest text in this tab goes.
function forgetEndedSession(projectId) {
  forgetGuestFileDrafts(projectId)
  try { sessionStorage.removeItem(endedKey(projectId)) } catch { /* ignore */ }
}

function readEnded(projectId) {
  try { return JSON.parse(sessionStorage.getItem(endedKey(projectId)) || 'null') } catch { return null }
}

// The session this tab held, as written when it started (`holdPass`).
function sessionHeld(projectId) {
  return readEnded(projectId)?.session || null
}

// The end screen reloaded: the ended session's text, and nothing when it is
// not known which session ended.
function endedSessionText(projectId) {
  const ended = readEnded(projectId)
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
  // Read once: the page rewrites its own address as it opens a project.
  const [initialProjectId] = useState(routeProjectId)
  const [phase, setPhase] = useState('boot')
  const [projectId, setProjectId] = useState(initialProjectId)
  const [projectSeed, setProjectSeed] = useState(null)
  const [displayName, setDisplayName] = useState('')
  const [error, setError] = useState('')
  const [joining, setJoining] = useState(false)
  // Unsaved text the guest had typed when their session ended: the end
  // screen shows it to copy, with no project data or access.
  const [leftBehind, setLeftBehind] = useState([])
  // Whether that text was taken: once, before the project's screen goes,
  // while its editors still hold it. Every request that meets the ended
  // session reports it, and a later report comes after the screen is gone.
  const tookLeftBehind = useRef(false)
  // The pass this tab works with (`holdPass`).
  const pass = useRef({ projectId: '', token: '', renewedAt: 0, triedAt: 0 })
  const leaving = useRef(false)

  useEffect(() => {
    let cancelled = false
    async function open() {
      let id = initialProjectId
      let chosen = ''
      if (id) {
        chosen = adoptHandedAccess(id)
      } else {
        // The invitation works once: opened again in the browser that
        // used it, it returns to its project.
        const secret = window.location.hash.replace(/^#/, '')
        id = secret ? projectForInvite(await inviteDigest(secret)) : ''
        if (cancelled) return
        if (!id) { setPhase('invite'); return }
        window.history.replaceState(null, '', `${BASE}/shared/project/${encodeURIComponent(id)}`)
        setProjectId(id)
        chosen = guestSession(id)?.token || ''
      }
      const token = openGuestSession(id, chosen)
      if (!token) {
        // The ended session's text outlives a reload of the end screen.
        setLeftBehind(endedSessionText(id))
        setPhase('expired')
        return
      }
      holdPass(pass, id, token)
      if (await renewHeldPass(pass) || cancelled) return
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
      if (renewing || document.visibilityState === 'hidden' || !renewalDue(pass.current, Date.now())) return
      renewing = true
      await renewHeldPass(pass)
      renewing = false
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
      const { projectId: id, token } = pass.current
      forgetGuestSession(id, token)
      endPass(pass)
      // A Leave still asking has nothing left to ask about.
      if (leaving.current) cancelConfirmDialog()
      takeLeftBehind(id, token)
      setPhase('expired')
    }
    window.addEventListener('mobius:ephemeral-auth-expired', expired)
    return () => window.removeEventListener('mobius:ephemeral-auth-expired', expired)
  }, [])

  function takeLeftBehind(id, token) {
    if (tookLeftBehind.current) return
    tookLeftBehind.current = true
    setLeftBehind(endSession(id, token))
  }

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
      enterGuestSession(payload.project.id, { token: payload.access_token, invite: await inviteDigest(secret) })
      holdPass(pass, payload.project.id, payload.access_token, Date.now())
      setProjectId(payload.project.id)
      setProjectSeed(payload.project)
      window.history.replaceState(null, '', `${BASE}/shared/project/${encodeURIComponent(payload.project.id)}`)
      setPhase('workspace')
    } catch (cause) {
      setError(cause?.message || 'This invitation could not be accepted.')
    } finally { setJoining(false) }
  }

  // An invitation opens once, so leaving asks first. Leaving ends the
  // membership on the owner's Möbius, not only in this browser: the guest
  // stays signed in until it confirms, and one Leave runs at a time.
  async function leave() {
    if (leaving.current) return
    leaving.current = true
    try {
      if (!(await confirmDialog({
        title: 'Leave this project?',
        message: 'You’ll need a new invitation to come back. Chats you haven’t shared are deleted.',
        confirmLabel: 'Leave',
        tone: 'danger',
      }))) return
      const id = pass.current.projectId
      for (;;) {
        const outcome = await leaveOutcome(pass)
        if (outcome === 'left') break
        // The session ended while leaving waited: the end screen says so.
        if (outcome === 'ended' || !pass.current.token) return
        if (outcome === 'replaced') continue
        if (!(await confirmDialog({
          title: 'Couldn’t confirm you left',
          message: 'You’re still signed in here. Check your connection and try again.',
          confirmLabel: 'Try again',
        })) || !pass.current.token) return
      }
      // The pass held now: a renewal may have replaced it while leaving.
      const token = pass.current.token
      forgetGuestSession(id, token)
      endPass(pass)
      takeLeftBehind(id, token)
      clearEphemeralAuthSession()
      setPhase('left')
    } finally {
      leaving.current = false
    }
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
  if (phase === 'expired' || phase === 'left') return (
    <main className="project-share project-share--center">
      <section className="project-share__join" role="alert">
        <span className="project-share__mark"><Users size={22} /></span>
        <p>Project access</p><h1>{phase === 'left' ? 'You left this project' : 'This session has ended'}</h1>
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
