import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import Check from 'lucide-react/dist/esm/icons/check.mjs'
import ChevronDown from 'lucide-react/dist/esm/icons/chevron-down.mjs'
import Copy from 'lucide-react/dist/esm/icons/copy.mjs'
import Link2 from 'lucide-react/dist/esm/icons/link-2.mjs'
import LogOut from 'lucide-react/dist/esm/icons/log-out.mjs'
import RefreshCw from 'lucide-react/dist/esm/icons/refresh-cw.mjs'
import Trash2 from 'lucide-react/dist/esm/icons/trash-2.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import {
  api, BASE, beginEphemeralAuth, clearEphemeralAuthSession, getToken, jsonOrThrow,
  setEphemeralAuthSession,
} from '../../api/client.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import { assembleProjectHtmlPreview } from '../../lib/projectPreview.js'
import { BackLink } from './BackLink.jsx'
import Button from '../ui/Button.jsx'
import SettingsFold from '../SettingsView/SettingsFold.jsx'
import PersonRow, { PeopleList } from './PersonRow.jsx'
import SharedAppFrame from './SharedAppFrame.jsx'
import useMenuKeys from './useMenuKeys.js'
import './SharedApp.css'


function routeInstanceId() {
  try {
    const prefix = `${BASE}/shared/app/`
    return window.location.pathname.startsWith(prefix)
      ? decodeURIComponent(window.location.pathname.slice(prefix.length).split('/')[0])
      : ''
  } catch { return '' }
}

function sessionKey(instanceId) {
  return `mobius:shared-app-session:${instanceId}`
}

function releaseSplash() {
  const splash = document.getElementById('splash')
  if (!splash) return
  splash.style.pointerEvents = 'none'
  splash.style.opacity = '0'
  window.setTimeout(() => splash.remove(), 400)
}

const ROLES = { editor: 'Can edit', viewer: 'Can view' }

// What one person may do, picked from Möbius's own menu.
function RoleMenu({ person, onChange }) {
  const id = `role-${useId().replace(/\W/g, '')}`
  const [open, setOpen] = useState(false)
  const popoverRef = useRef(null)
  const close = useCallback(() => popoverRef.current?.hidePopover(), [])
  const { menuRef, onKeyDown } = useMenuKeys(open, close)
  return <>
    <button type="button" className="shared-app__role" style={{ anchorName: `--${id}` }} popoverTarget={id} aria-haspopup="menu" aria-expanded={open} aria-label={`Role for ${person.display_name}: ${ROLES[person.role]}`}>
      {ROLES[person.role]}<ChevronDown size={14} aria-hidden="true" />
    </button>
    <div ref={popoverRef} id={id} popover="auto" className="m-menu shared-app__role-menu" style={{ positionAnchor: `--${id}` }} onToggle={event => setOpen(event.newState === 'open')}>
      <div ref={menuRef} role="menu" aria-label={`Role for ${person.display_name}`} onKeyDown={onKeyDown}>
        {Object.entries(ROLES).map(([role, label]) => (
          <button key={role} type="button" className="m-menu__row" role="menuitemradio" aria-checked={person.role === role} onClick={() => { close(); if (role !== person.role) onChange(role) }}>
            <span>{label}</span>{person.role === role && <Check size={16} aria-hidden="true" />}
          </button>
        ))}
      </div>
    </div>
  </>
}

export default function SharedApp() {
  const initialId = routeInstanceId()
  const [phase, setPhase] = useState('boot')
  const [instanceId, setInstanceId] = useState(initialId)
  const [seed, setSeed] = useState(null)
  const [displayName, setDisplayName] = useState('')
  const [error, setError] = useState('')
  const [joining, setJoining] = useState(false)
  const [doc, setDoc] = useState('')
  const [docError, setDocError] = useState('')
  const [inviteName, setInviteName] = useState('')
  const [invite, setInvite] = useState(null)
  const [copyState, setCopyState] = useState('')
  const [notice, setNotice] = useState('')
  const [publishing, setPublishing] = useState(false)

  useEffect(() => {
    if (!initialId) {
      setPhase('invite')
    } else {
      let guestToken = ''
      try { guestToken = sessionStorage.getItem(sessionKey(initialId)) || '' } catch { /* ignore */ }
      if (guestToken) {
        beginEphemeralAuth()
        setEphemeralAuthSession(guestToken, null)
      }
      setPhase(guestToken || getToken() ? 'workspace' : 'expired')
    }
    releaseSplash()
  }, [initialId])

  useEffect(() => {
    const expired = () => {
      if (instanceId) {
        try { sessionStorage.removeItem(sessionKey(instanceId)) } catch { /* ignore */ }
      }
      setPhase('expired')
    }
    window.addEventListener('mobius:ephemeral-auth-expired', expired)
    return () => window.removeEventListener('mobius:ephemeral-auth-expired', expired)
  }, [instanceId])

  const instanceQuery = useQuery({
    queryKey: ['shared-app', instanceId],
    queryFn: async () => jsonOrThrow(await api.sharedApps.detail(instanceId), 'Shared app failed:'),
    enabled: phase === 'workspace' && !!instanceId,
    initialData: seed || undefined,
  })
  const stateQuery = useQuery({
    queryKey: ['shared-app', instanceId, 'state'],
    queryFn: async () => jsonOrThrow(await api.sharedApps.state(instanceId), 'Shared data failed:'),
    enabled: phase === 'workspace' && !!instanceId,
  })
  const peopleQuery = useQuery({
    queryKey: ['shared-app', instanceId, 'people'],
    queryFn: async () => jsonOrThrow(await api.sharedApps.collaboration(instanceId), 'People failed:'),
    enabled: phase === 'workspace' && !!instanceId,
    refetchInterval: 5_000,
  })

  useEffect(() => {
    if (!instanceQuery.data?.entry_path || phase !== 'workspace') return undefined
    const controller = new AbortController()
    let active = true
    setDocError('')
    ;(async () => {
      try {
        const entry = instanceQuery.data.entry_path
        const response = await api.sharedApps.output(instanceId, entry, { signal: controller.signal })
        if (!response.ok) throw new Error(`The shared build could not be loaded (${response.status}).`)
        const html = await response.text()
        const loadText = async path => {
          const dep = await api.sharedApps.output(instanceId, path, { signal: controller.signal })
          if (!dep.ok) throw new Error(`dependency ${path} failed (${dep.status})`)
          return dep.text()
        }
        const loadDataUri = async path => {
          const dep = await api.sharedApps.output(instanceId, path, { signal: controller.signal })
          if (!dep.ok) throw new Error(`asset ${path} failed (${dep.status})`)
          const blob = await dep.blob()
          return await new Promise((resolve, reject) => {
            const reader = new FileReader()
            reader.onload = () => resolve(reader.result)
            reader.onerror = () => reject(reader.error)
            reader.readAsDataURL(blob)
          })
        }
        const assembled = await assembleProjectHtmlPreview(html, entry, loadText, loadDataUri, 'shared')
        if (active) setDoc(assembled)
      } catch (cause) {
        if (active && cause?.name !== 'AbortError') setDocError(cause?.message || 'The shared build could not be loaded.')
      }
    })()
    return () => { active = false; controller.abort() }
  }, [instanceId, instanceQuery.data?.entry_path, instanceQuery.data?.updated_at, phase])

  async function join(event) {
    event.preventDefault()
    const secret = window.location.hash.replace(/^#/, '').split('?')[0]
    if (!displayName.trim() || !secret || joining) return
    setJoining(true); setError('')
    try {
      const payload = await jsonOrThrow(await api.sharedApps.redeemInvite({
        invite: secret, display_name: displayName.trim(),
      }), 'Invitation failed:')
      setEphemeralAuthSession(payload.access_token, null)
      try { sessionStorage.setItem(sessionKey(payload.instance.id), payload.access_token) } catch { /* tab remains usable */ }
      setInstanceId(payload.instance.id)
      setSeed(payload.instance)
      window.history.replaceState(null, '', `${BASE}/shared/app/${encodeURIComponent(payload.instance.id)}`)
      setPhase('workspace')
    } catch (cause) {
      setError(cause?.message || 'This invitation could not be accepted.')
    } finally { setJoining(false) }
  }

  async function createInvite() {
    try {
      setError('')
      setCopyState('')
      setInvite(await jsonOrThrow(await api.sharedApps.createInvite(instanceId, {
        invitee_name: inviteName.trim() || null, role: 'editor',
      }), 'Invitation failed:'))
      await peopleQuery.refetch()
    } catch (cause) { setError(cause?.message || 'Could not create an invitation.') }
  }

  async function publishLatest() {
    if (publishing) return
    setPublishing(true); setError(''); setNotice('')
    try {
      await jsonOrThrow(await api.sharedApps.publishRelease(instanceId), 'Publish failed:')
      await instanceQuery.refetch()
      setNotice('Latest build published. Shared data was kept.')
    } catch (cause) {
      setError(cause?.message || 'Could not publish the latest build.')
    } finally { setPublishing(false) }
  }

  async function revokeInvite(inviteId) {
    setError('')
    try {
      const response = await api.sharedApps.revokeInvite(instanceId, inviteId)
      if (!response.ok) throw new Error(`Invitation update failed (${response.status}).`)
      await peopleQuery.refetch()
    } catch (cause) { setError(cause?.message || 'Could not revoke the invitation.') }
  }

  async function changeMemberRole(memberId, role) {
    setError('')
    try {
      await jsonOrThrow(
        await api.sharedApps.updateMember(instanceId, memberId, { role }),
        'Role update failed:',
      )
      await peopleQuery.refetch()
    } catch (cause) { setError(cause?.message || 'Could not update this person.') }
  }

  async function removeMember(memberId, name) {
    if (!(await confirmDialog({ title: `Remove ${name} from this app?`, message: 'They lose access straight away. You can invite them again later.', confirmLabel: 'Remove', tone: 'danger' }))) return
    setError('')
    try {
      const response = await api.sharedApps.removeMember(instanceId, memberId)
      if (!response.ok) throw new Error(`Remove failed (${response.status}).`)
      await peopleQuery.refetch()
    } catch (cause) { setError(cause?.message || 'Could not remove this person.') }
  }

  async function copyInvite() {
    if (!invite?.join_url) return
    try { await navigator.clipboard.writeText(invite.join_url); setCopyState('Copied') }
    catch { setCopyState('Select the link') }
  }

  function leave() {
    try { sessionStorage.removeItem(sessionKey(instanceId)) } catch { /* ignore */ }
    clearEphemeralAuthSession()
    setPhase('expired')
  }

  if (phase === 'boot') return <main className="shared-app shared-app--center" aria-busy="true" />
  if (phase === 'invite') return <main className="shared-app shared-app--center" data-mobius-visual-state="settled"><section className="shared-app__join">
    <span className="shared-app__join-mark"><Users size={22} /></span>
    <p>Private app invitation</p><h1>Use this app together</h1>
    <span>You can use the shared app and its live data. Its source project stays private.</span>
    <form onSubmit={join}><label htmlFor="shared-app-name">Your name</label><input id="shared-app-name" className="m-input" autoFocus maxLength="128" value={displayName} onChange={event => setDisplayName(event.target.value)} /><Button type="submit" size="lg" block disabled={joining || !displayName.trim()}>{joining ? 'Joining…' : 'Join app'}</Button></form>
    {error && <div className="shared-app__error" role="alert">{error}</div>}
  </section></main>
  if (phase === 'expired') return <main className="shared-app shared-app--center" data-mobius-visual-state="settled"><section className="shared-app__join" role="alert"><h1>This app session has ended</h1><span>Ask the app owner for a new invitation.</span></section></main>

  const instance = instanceQuery.data
  if (instanceQuery.isLoading || stateQuery.isLoading) return <main className="shared-app shared-app--center"><p role="status">Opening shared app…</p></main>
  if (!instance || instanceQuery.isError || stateQuery.isError) return <main className="shared-app shared-app--center" data-mobius-visual-state="settled"><section className="shared-app__join" role="alert"><h1>Couldn’t open this app</h1><span>{instanceQuery.error?.message || stateQuery.error?.message}</span></section></main>
  const people = peopleQuery.data?.members || []
  const isOwner = instance.role === 'owner'
  return <main className="shared-app" data-mobius-visual-state="settled">
    <header className="shared-app__header">
      {isOwner && instance.project_id && <BackLink to="Project" onClick={() => window.location.assign(`${BASE}/shell/?project=${encodeURIComponent(instance.project_id)}`)} />}
      <div className="shared-app__identity"><span>Live shared app</span><h1>{instance.name}</h1></div>
      <span className="shared-app__people"><Users size={15} />{people.length || 1}</span>
      {isOwner && <Button className="shared-app__publish" aria-label={publishing ? 'Publishing…' : 'Publish latest'} disabled={publishing} onClick={publishLatest}><RefreshCw size={15} />{publishing ? 'Publishing…' : 'Publish latest'}</Button>}
      {!isOwner && <button type="button" className="shared-app__icon-button" aria-label="Leave app" onClick={leave}><LogOut size={18} /></button>}
    </header>
    {isOwner && <section className="shared-app__invite" aria-label="Invite someone to this app">
      <input className="m-input" value={inviteName} maxLength="128" placeholder="Collaborator name (optional)" aria-label="Collaborator name" onChange={event => setInviteName(event.target.value)} />
      <Button size="lg" onClick={createInvite}>Invite</Button>
      {invite?.join_url && <div className="shared-app__invite-link"><input className="m-input" readOnly value={invite.join_url} aria-label="App invitation link" onFocus={event => event.currentTarget.select()} /><Button size="lg" variant="outline" onClick={copyInvite}><Copy size={14} />{copyState || 'Copy'}</Button></div>}
      <div className="settings-list shared-app__access"><SettingsFold title={`People · ${people.length}`}>
        <PeopleList label="People with access" bare>
          {people.map(person => <PersonRow key={person.id} name={person.display_name} you={person.you}
            role={person.id === 'owner' ? 'Owner' : <RoleMenu person={person} onChange={role => changeMemberRole(person.id, role)} />}
            actions={person.id !== 'owner' && <button type="button" className="share-icon-button share-people__remove" aria-label={`Remove ${person.display_name}`} title="Remove access" onClick={() => removeMember(person.id, person.display_name)}><Trash2 size={15} /></button>} />)}
          {(peopleQuery.data?.invites || []).map(pending => <PersonRow key={pending.id} pending
            name={pending.invitee_name || 'Invite link'} mark={pending.invitee_name ? null : <Link2 size={14} aria-hidden="true" />}
            line="Not joined yet" role="Pending"
            actions={<button type="button" className="share-icon-button share-people__remove" aria-label={`Revoke invitation for ${pending.invitee_name || 'invite link'}`} title="Revoke invitation" onClick={() => revokeInvite(pending.id)}><X size={15} /></button>} />)}
        </PeopleList>
      </SettingsFold></div>
    </section>}
    {notice && <p className="shared-app__notice" role="status">{notice}</p>}
    {error && <p className="shared-app__error" role="alert">{error}</p>}
    <section className="shared-app__surface">
      {docError ? <div className="shared-app__empty" role="alert">{docError}</div> : doc ? <SharedAppFrame instanceId={instanceId} srcDoc={doc} initialState={stateQuery.data} title={`${instance.name} shared app`} /> : <div className="shared-app__empty" role="status">Preparing shared app…</div>}
    </section>
  </main>
}
