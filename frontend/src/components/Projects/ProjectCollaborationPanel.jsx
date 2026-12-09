/* Project sharing on one page: invite, everyone with access, then sending a copy. */
import { useEffect, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import AtSign from 'lucide-react/dist/esm/icons/at-sign.mjs'
import Check from 'lucide-react/dist/esm/icons/check.mjs'
import ChevronRight from 'lucide-react/dist/esm/icons/chevron-right.mjs'
import Copy from 'lucide-react/dist/esm/icons/copy.mjs'
import Files from 'lucide-react/dist/esm/icons/files.mjs'
import Link2 from 'lucide-react/dist/esm/icons/link-2.mjs'
import GitFork from 'lucide-react/dist/esm/icons/git-fork.mjs'
import ShieldCheck from 'lucide-react/dist/esm/icons/shield-check.mjs'
import Trash2 from 'lucide-react/dist/esm/icons/trash-2.mjs'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { linkedProjectAppId } from '../../lib/appSourceProject.js'
import { useMobiusAccountSummary } from '../../hooks/mobiusAccountQueries.js'
import { formatProjectDate } from '../../lib/relativeTime.js'
import ProjectCopyPanel, { activeCopyShareCount, useProjectCopyShares } from './ProjectCopyPanel.jsx'
import ProjectGithubSharing from './ProjectGithubSharing.jsx'
import './ProjectCollaborationPanel.css'

export const COLLABORATOR_INTRO = 'Everyone here works on the same project, and changes reach them within seconds.'

// What each role may do; new invitations join as editors.
const ROLES = [
  { value: 'maintainer', name: 'Maintainer', copy: 'Files, previews, and local commits' },
  { value: 'editor', name: 'Editor', copy: 'Files, previews, and builds' },
  { value: 'viewer', name: 'Viewer', copy: 'Files and built outputs' },
]
const INVITE_ROLE = 'editor'

function initials(name) {
  return String(name || '?').trim().split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase()
}

// A request that answers 204 or an error body: throws the error's message.
async function okOrThrow(response, prefix) {
  if (!response.ok) await jsonOrThrow(response, prefix)
}

// Who has access, refreshed while People is open; the heartbeat marks the
// owner present so members see them online.
function useCollaboration(projectId) {
  const queryClient = useQueryClient()
  const key = useMemo(() => ['projects', 'collaboration', projectId], [projectId])
  const query = useQuery({
    queryKey: key,
    queryFn: async () => jsonOrThrow(await api.projects.collaboration(projectId), 'Project access failed:'),
    refetchInterval: 10_000,
  })
  useEffect(() => {
    let active = true
    const beat = async () => {
      try {
        await api.projects.heartbeat(projectId)
        if (active) queryClient.invalidateQueries({ queryKey: key })
      } catch { /* presence is helpful, never a gate on sharing */ }
    }
    void beat()
    const timer = window.setInterval(beat, 25_000)
    return () => { active = false; window.clearInterval(timer) }
  }, [projectId, queryClient, key])
  return query
}

// The short line under a name: your own @handle, or whether they are here now.
function memberLine(member, ownHandle) {
  if (member.you) return ownHandle ? `@${ownHandle}` : 'Online'
  if (member.online) return 'Online'
  const joined = formatProjectDate(member.joined_at)
  return joined ? `Joined ${joined}` : ''
}

// One person with access. The owner changes a member's role or removes them.
function MemberRow({ member, account, onRole = null, onRemove = null, busy = false }) {
  const line = memberLine(member, account.handle)
  const picture = member.you ? account.avatarUrl : null
  const role = ROLES.find(item => item.value === member.role)
  return <li>
    <span className="share-avatar">{picture ? <img src={picture} alt="" /> : initials(member.display_name)}</span>
    <span className="share-people__who">
      <strong>{member.display_name}{member.you && <em>You</em>}</strong>
      {line && <small className={member.online && !member.you ? 'is-online' : undefined}>{line}</small>}
    </span>
    <span className="share-people__end">
      {onRemove && <button type="button" className="share-icon-button share-people__remove" aria-label={`Remove ${member.display_name}`} title="Remove access" disabled={busy} onClick={onRemove}><Trash2 size={15} /></button>}
      {onRole ? (
        <select className="share-people__role-picker" aria-label={`Role for ${member.display_name}`} title={role?.copy} value={member.role} disabled={busy} onChange={event => onRole(event.target.value)}>
          {ROLES.map(item => <option key={item.value} value={item.value}>{item.name}</option>)}
        </select>
      ) : <span className="share-people__role">{member.role === 'owner' ? 'Owner' : role?.name || member.role}</span>}
    </span>
  </li>
}

// The result note after sending an @handle invite. `POST /project-invites/send`
// answers with `delivery: "unconfirmed"` when the recipient's Möbius never
// confirmed receipt, so warn instead of claiming it arrived; the invite still
// sits under Pending to revoke.
export function InviteResult({ sentInvite }) {
  if (!sentInvite) return null
  if (sentInvite.delivery === 'unconfirmed') {
    return <p className="share-note" role="status">Couldn’t confirm @{sentInvite.handle} received it. It may still have arrived and stays under Pending below — revoke it there if they don’t see it.</p>
  }
  return <p className="share-note share-note--ok" role="status"><Check size={14} aria-hidden="true" /> Invitation sent to @{sentInvite.handle}. They’ll appear below once they accept.</p>
}

function PeopleSection({ project, collaboration }) {
  const account = useMobiusAccountSummary()
  const [handle, setHandle] = useState('')
  const [sentInvite, setSentInvite] = useState(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const members = collaboration.data?.members || []
  const invites = collaboration.data?.invites || []
  const cleanHandle = handle.trim().replace(/^@/, '')

  // Runs one action under `key` (the button it disables), then refreshes the list.
  async function act(key, failure, work) {
    if (busy) return
    setBusy(key); setError('')
    try {
      await work()
      await collaboration.refetch()
    } catch (cause) {
      setError(cause?.message || failure)
    } finally { setBusy('') }
  }

  const sendInvite = event => {
    event.preventDefault()
    if (!cleanHandle) return
    setSentInvite(null)
    void act('invite', 'Could not send that invitation.', async () => {
      setSentInvite(await jsonOrThrow(await api.projects.sendHandleInvite({
        project_id: project.id, handle: cleanHandle, role: INVITE_ROLE,
      }), 'Invitation failed:'))
      setHandle('')
    })
  }
  const changeRole = (memberId, role) => act(memberId, 'Could not update that role.', async () => {
    await jsonOrThrow(await api.projects.updateMember(project.id, memberId, { role }), 'Role update failed:')
  })
  const removeMember = (memberId, name) => {
    if (!window.confirm(`Remove ${name} from this project?`)) return
    void act(memberId, 'Could not remove that person.', async () => okOrThrow(await api.projects.revokeMember(project.id, memberId), 'Removal failed:'))
  }
  const trustAgain = () => {
    if (!window.confirm('Trust this project again? Its agents get full access, and Möbius runs Git with the settings in its .git folder, including any a collaborator’s agent wrote while it was shared.')) return
    void act('trust', 'Could not trust this project again.', async () => okOrThrow(await api.projects.trust(project.id), 'Trust failed:'))
  }
  const revokeInvite = inviteId => act(inviteId, 'Could not revoke that invitation.', async () => okOrThrow(await api.projects.revokeInvite(project.id, inviteId), 'Invitation removal failed:'))

  return <>
    <form className="share-invite" onSubmit={sendInvite}>
      <label className="share-invite__field">
        <AtSign size={15} aria-hidden="true" />
        <input value={handle} maxLength={40} placeholder="Invite by @handle" aria-label="Their Möbius @handle" autoCapitalize="none" autoCorrect="off" spellCheck={false} onChange={event => setHandle(event.target.value)} />
      </label>
      <button type="submit" className="share-button share-button--primary" disabled={busy === 'invite' || !cleanHandle}>{busy === 'invite' ? 'Sending…' : 'Invite'}</button>
    </form>
    <InviteResult sentInvite={sentInvite} />
    {collaboration.data?.confined && members.length === 1 && <div className="share-note share-trust" role="status">
      <p><strong>Agents here still work locked down.</strong> While this project was shared, a collaborator’s agent could change its files and its hidden Git settings, which can run programs. Agents keep limited access, and Möbius ignores those Git settings, until you trust the project again.</p>
      <button type="button" className="share-button" disabled={busy === 'trust'} onClick={trustAgain}><ShieldCheck size={14} aria-hidden="true" /> {busy === 'trust' ? 'Trusting…' : 'Trust this project again'}</button>
    </div>}
    {linkedProjectAppId(project) && <p className="share-note">This shares the app’s source files. Only you can update the installed app; its data stays separate.</p>}
    {error && <p className="share-error" role="alert">{error}</p>}

    {collaboration.isError ? <button type="button" className="share-button" onClick={() => collaboration.refetch()}>Retry</button>
      : collaboration.isLoading ? <p className="share-note">Loading people…</p>
      : <ul className="share-people share-card" aria-label="People with access">
        {members.map(member => <MemberRow key={member.id} member={member} account={account}
          onRole={member.id !== 'owner' ? role => void changeRole(member.id, role) : null}
          onRemove={member.id !== 'owner' ? () => removeMember(member.id, member.display_name) : null} busy={busy === member.id} />)}
        {invites.map(invite => <li key={invite.id} className="is-pending">
          <span className="share-avatar share-avatar--pending">{invite.invitee_name ? initials(invite.invitee_name) : <Link2 size={14} aria-hidden="true" />}</span>
          <span className="share-people__who">
            <strong>{invite.invitee_name || 'Invite link'}</strong>
            <small>Not joined yet</small>
          </span>
          <span className="share-people__end">
            <button type="button" className="share-icon-button share-people__remove" aria-label={`Revoke invitation for ${invite.invitee_name || 'invite link'}`} title="Revoke invitation" disabled={busy === invite.id} onClick={() => void revokeInvite(invite.id)}><X size={15} /></button>
            <span className="share-people__role">Pending</span>
          </span>
        </li>)}
      </ul>}
  </>
}

// A one-time private link for someone without Möbius. Pending links show in
// the people list below, where they are revoked like any other invitation.
function InviteLink({ project, collaboration }) {
  const [created, setCreated] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)
  // Hide the link once it is revoked or used: it no longer works.
  const live = created && (collaboration.data?.invites || []).some(invite => invite.id === created.id) ? created : null

  async function createLink() {
    if (busy) return
    setBusy(true); setError(''); setCopied(false)
    try {
      const invite = await jsonOrThrow(await api.projects.createInvite(project.id, { invitee_name: null, role: INVITE_ROLE }), 'Invitation failed:')
      setCreated(invite)
      await collaboration.refetch()
    } catch (cause) {
      setError(cause?.message || 'Could not create that link.')
    } finally { setBusy(false) }
  }
  async function copyLink() {
    try { await navigator.clipboard.writeText(live.join_url); setCopied(true) }
    catch { setError('Copy failed. Select the link and copy it manually.') }
  }

  return <div className="share-way">
    <button type="button" className="share-way__head" disabled={busy} onClick={() => void createLink()}>
      <span className="share-way__icon"><Link2 size={17} aria-hidden="true" /></span>
      <span className="share-way__copy">
        <strong>{busy ? 'Creating link…' : live ? 'Create another invite link' : 'Create an invite link'}</strong>
        <small>For someone without Möbius. Works once and expires in 7 days.</small>
      </span>
    </button>
    {live && <div className="share-way__body share-link-box">
      <div className="share-link">
        <input readOnly value={live.join_url} aria-label="Invitation link" onFocus={event => event.currentTarget.select()} />
        <button type="button" className={`share-button${copied ? ' is-done' : ''}`} onClick={copyLink}>{copied ? <><Check size={14} /> Copied</> : <><Copy size={14} /> Copy</>}</button>
      </div>
    </div>}
    {error && <p className="share-error" role="alert">{error}</p>}
  </div>
}

// One way to share that opens its controls in place.
function ShareWay({ id, Icon, title, copy, status = null, children }) {
  const [open, setOpen] = useState(false)
  return <div className={`share-way${open ? ' is-open' : ''}`}>
    <button type="button" className="share-way__head" aria-expanded={open} aria-controls={id} onClick={() => setOpen(value => !value)}>
      <span className="share-way__icon"><Icon size={17} aria-hidden="true" /></span>
      <span className="share-way__copy">
        <strong>{title}</strong>
        <small>{copy}</small>
        {status}
      </span>
      <ChevronRight className="share-way__chevron" size={17} aria-hidden="true" />
    </button>
    {open && <div id={id} className="share-way__body">{children}</div>}
  </div>
}

function MoreWays({ project, collaboration, onOpenVersionControl }) {
  const shares = useProjectCopyShares(project.id)
  const activeCopies = activeCopyShareCount(shares.data)
  return <>
    <h3 className="share-pane__label">Other ways to share</h3>
    <div className="share-card">
      <InviteLink project={project} collaboration={collaboration} />
      <ShareWay id="share-way-copy" Icon={Files} title="Send a copy" copy="They get their own copy, not this project."
        status={activeCopies > 0 && <span className="share-way__status"><i className="is-on" aria-hidden="true" />{activeCopies} copy link{activeCopies === 1 ? '' : 's'} active</span>}>
        <ProjectCopyPanel project={project} />
      </ShareWay>
      <ShareWay id="share-way-github" Icon={GitFork} title="Work together with GitHub" copy="They fork it on GitHub and send changes for you to review.">
        <ProjectGithubSharing project={project} onOpenGithub={onOpenVersionControl} />
      </ShareWay>
    </div>
  </>
}

// The project's sharing, the People section of its settings: invite, everyone
// with access, then sending a copy.
export default function ProjectCollaborationPanel({ project, onOpenVersionControl = null }) {
  const collaboration = useCollaboration(project.id)
  return (
    <div className="share-panel">
      <PeopleSection key={project.id} project={project} collaboration={collaboration} />
      <MoreWays key={`ways-${project.id}`} project={project} collaboration={collaboration} onOpenVersionControl={onOpenVersionControl} />
    </div>
  )
}
