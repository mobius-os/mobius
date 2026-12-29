import { useEffect, useRef, useState } from 'react'
import LogOut from 'lucide-react/dist/esm/icons/log-out.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import {
  api, BASE, clearEphemeralAuthSession, jsonOrThrow, setEphemeralAuthSession,
} from '../../api/client.js'
import { writeClipboardText } from '../../runtime/clipboard.js'
import { cancelConfirmDialog, confirmDialog } from '../../lib/confirmDialog.js'
import {
  adoptRenewedToken, enterGuestSession, forgetGuestSession, guestSession, inviteDigest, openGuestSession,
  passMember, projectForInvite, RENEW_CHECK_MS, renewalDue,
} from '../../lib/projectGuestSession.js'
import { forgetLeftTyping, guestTyping } from '../../lib/typingCopies.js'
import { forgetDrafts } from '../../lib/projectDraftStore.js'
import { unsavedKnowledgeSnapshot } from '../../lib/unsavedKnowledge.js'
import Button from '../ui/Button.jsx'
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

function secretInAddress() {
  return window.location.hash.replace(/^#/, '')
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
// `triedAt` when renewing it was last attempted. `memberId` stays known once
// the pass is gone: it says whose unsaved typing is left.
function holdPass(pass, projectId, token, renewedAt = 0) {
  pass.current = { projectId, token, renewedAt, triedAt: 0, memberId: passMember(token) }
  setEphemeralAuthSession(token, null)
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

function releaseSplash() {
  const splash = document.getElementById('splash')
  if (!splash) return
  splash.style.pointerEvents = 'none'
  splash.style.opacity = '0'
  window.setTimeout(() => splash.remove(), 400)
}

// What a link opens, asked before anything is: `{ name }`, the member it is
// a new link for ('' for someone new), or `{ problem }` when it opens nothing:
// it was used or ran out (410), or its project was deleted (404). No answer in
// time leaves the ordinary form, which asks again on joining.
async function inviteOpens(secret) {
  if (!secret) return { name: '' }
  try {
    const response = await api.projects.checkInvite(secret)
    if (response.status === 404) return { problem: 'The project it was for has been deleted.' }
    if (response.status === 410) return { problem: (await response.json())?.detail || 'Ask the project owner for a new one.' }
    return { name: response.ok ? (await response.json())?.member_name || '' : '' }
  } catch {
    return { name: '' }
  }
}

// The text a guest had not saved when their session ended, to copy before it
// is gone. Read-only: nothing here reads or writes the project.
export function UnsavedTextToCopy({ drafts, onDone }) {
  const [copied, setCopied] = useState('')
  const [failed, setFailed] = useState('')
  async function copy(entry) {
    const done = await writeClipboardText(entry.text)
    setCopied(done ? entry.key : '')
    setFailed(done ? '' : entry.key)
  }
  return (
    <section className="project-share__unsaved" aria-labelledby="project-share-unsaved-title">
      <h2 id="project-share-unsaved-title">Your unsaved text</h2>
      <p>This wasn’t saved before your access ended. Copy anything you want to keep before you leave this page.</p>
      {drafts.map(entry => ({ ...entry, key: entry.key || entry.path })).map(entry => (
        <div key={entry.key} className="project-share__unsaved-item">
          <label htmlFor={`unsaved-${entry.key}`}>{entry.label} <code>{entry.path}</code></label>
          <textarea id={`unsaved-${entry.key}`} readOnly rows={6} value={entry.text} onFocus={event => event.target.select()} />
          <Button variant="outline" onClick={() => void copy(entry)}>{copied === entry.key ? 'Copied' : 'Copy'}</Button>
          {failed === entry.key && <div className="project-share__error" role="alert">Couldn’t copy. Select the text above and copy it from there.</div>}
        </div>
      ))}
      <Button className="project-share__unsaved-done" onClick={onDone}>Done</Button>
    </section>
  )
}

export default function ProjectShare() {
  // Read once: the page rewrites its own address as it opens a project.
  const [initialProjectId] = useState(routeProjectId)
  // The invitation this page is about, from the address.
  const [secret, setSecret] = useState(() => (initialProjectId ? '' : secretInAddress()))
  const [phase, setPhase] = useState('boot')
  const [projectId, setProjectId] = useState(initialProjectId)
  const [projectSeed, setProjectSeed] = useState(null)
  const [displayName, setDisplayName] = useState('')
  const [error, setError] = useState('')
  const [joining, setJoining] = useState(false)
  // Who the link is for, when it is a member's own new link.
  const [returningAs, setReturningAs] = useState('')
  // Text the guest had typed and not saved when their session ended: the end
  // screen shows it to copy, with no project data or access.
  const [leftBehind, setLeftBehind] = useState([])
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
        id = secret ? projectForInvite(await inviteDigest(secret)) : ''
        if (cancelled) return
        if (!id) {
          const { name = '', problem = '' } = await inviteOpens(secret)
          if (cancelled) return
          setReturningAs(name); setError(problem)
          setPhase(problem ? 'unusable' : 'invite')
          return
        }
        window.history.replaceState(null, '', `${BASE}/shared/project/${encodeURIComponent(id)}`)
        setProjectId(id)
        chosen = guestSession(id)?.token || ''
      }
      const token = openGuestSession(id, chosen)
      // No pass is left here (a browser that cleared it, or an end screen
      // opened again): what was typed and never saved may still be.
      if (!token) { pass.current.projectId = id; endWorkspace('expired'); return }
      holdPass(pass, id, token)
      if (await renewHeldPass(pass) || cancelled) return
      setPhase('workspace')
    }
    void open()
    releaseSplash()
    return () => { cancelled = true }
  }, [initialProjectId, secret])

  // Another link opened in this tab changes only the end of the address, so
  // the browser doesn't load the page again: the page starts over with that
  // one, unless it is just joining with the one it has.
  useEffect(() => {
    if ((phase !== 'invite' && phase !== 'unusable') || joining) return undefined
    function follow() {
      const opened = secretInAddress()
      if (opened === secret) return
      setPhase('boot')
      setSecret(opened)
    }
    follow() // opened while the page was busy
    window.addEventListener('hashchange', follow)
    return () => window.removeEventListener('hashchange', follow)
  }, [phase, joining, secret])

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
      forgetGuestSession(pass.current.projectId, pass.current.token)
      endPass(pass)
      // A Leave still asking has nothing left to ask about.
      if (leaving.current) cancelConfirmDialog()
      endWorkspace('expired')
    }
    window.addEventListener('mobius:ephemeral-auth-expired', expired)
    return () => window.removeEventListener('mobius:ephemeral-auth-expired', expired)
  }, [])

  // The project's screen is over, by leaving or by its session ending: what the
  // guest had not saved goes to the end screen to copy. Typing in files is
  // kept in this browser until they are done with it, so a phone discarding
  // the page doesn't lose it, and a new link offers it again in the project.
  // Every request that meets an ended session reports it, so a later call
  // keeps what is there.
  function endWorkspace(next) {
    const { projectId: ended, memberId } = pass.current
    const unsaved = [
      ...unsavedKnowledgeSnapshot(),
      ...guestTyping(ended, memberId).map(copy => ({ ...copy, label: 'File', typed: true })),
    ]
    setLeftBehind(current => (current.length ? current : unsaved))
    forgetDrafts(pass.current.projectId)
    setPhase(next)
  }

  function doneWithText() {
    leftBehind.filter(entry => entry.typed).forEach(forgetLeftTyping)
    setLeftBehind([])
  }

  // The unsaved text may live only in this tab now: closing or reloading it asks.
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
    if ((!name && !returningAs) || !secret || joining) return
    setJoining(true); setError('')
    try {
      const payload = await jsonOrThrow(await api.projects.redeemInvite({
        invite: secret, ...(returningAs ? {} : { display_name: name }),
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
      forgetGuestSession(id, pass.current.token)
      endPass(pass)
      clearEphemeralAuthSession()
      endWorkspace('left')
    } finally {
      leaving.current = false
    }
  }

  if (phase === 'boot') return <div className="project-share project-share--center" aria-busy="true" />
  if (phase === 'invite') return (
    <main className="project-share project-share--center">
      <section className="project-share__join" aria-labelledby="project-share-join-title">
        <span className="project-share__mark"><Users size={22} /></span>
        <p>{returningAs ? 'Your new project link' : 'Private project invitation'}</p>
        <h1 id="project-share-join-title">{returningAs ? `Welcome back, ${returningAs}` : 'Work together, right here'}</h1>
        <span>{returningAs
          ? `This link opens the project as ${returningAs}, with your chats and your place in it as you left them.`
          : 'Your access is limited to the project in this invitation. The owner can remove your access at any time.'}</span>
        {returningAs ? <form onSubmit={join}>
          <Button type="submit" size="lg" block disabled={joining}>{joining ? 'Opening…' : 'Open project'}</Button>
        </form> : <form onSubmit={join}>
          <label htmlFor="project-share-name">Your name</label>
          <input id="project-share-name" className="m-input" autoFocus autoComplete="name" maxLength={128} value={displayName} placeholder="How collaborators will see you" onChange={event => setDisplayName(event.target.value)} />
          <Button type="submit" size="lg" block disabled={joining || !displayName.trim() || !secret}>{joining ? 'Joining…' : 'Join project'}</Button>
        </form>}
        {error && <div className="project-share__error" role="alert">{error}</div>}
      </section>
    </main>
  )
  if (phase === 'unusable') return (
    <main className="project-share project-share--center">
      <section className="project-share__join" role="alert">
        <span className="project-share__mark"><Users size={22} /></span>
        <p>Project access</p><h1>This link doesn’t work any more</h1>
        <span>{error}</span>
      </section>
    </main>
  )
  if (phase === 'expired' || phase === 'left') return (
    <main className="project-share project-share--center">
      <section className="project-share__join" role="alert">
        <span className="project-share__mark"><Users size={22} /></span>
        <p>Project access</p><h1>{phase === 'left' ? 'You left this project' : 'This session has ended'}</h1>
        <span>{phase === 'left'
          ? 'Ask the project owner for a new invitation if you want to come back.'
          : 'Ask the project owner for a new link if you still need access. If you’re still listed in the project’s Settings › People, the link they make beside your name brings back your chats too.'}</span>
      </section>
      {leftBehind.length > 0 && <UnsavedTextToCopy drafts={leftBehind} onDone={doneWithText} />}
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
