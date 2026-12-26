/* Project sharing on one page: invite, everyone with access, then sending a copy. */
import { useEffect, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import AtSign from 'lucide-react/dist/esm/icons/at-sign.mjs'
import Check from 'lucide-react/dist/esm/icons/check.mjs'
import ChevronDown from 'lucide-react/dist/esm/icons/chevron-down.mjs'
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
import Button from '../ui/Button.jsx'
import '../ui/StatusDot.css'
import ProjectCopyPanel, { activeCopyShareCount, useProjectCopyShares } from './ProjectCopyPanel.jsx'
import ProjectGithubSharing from './ProjectGithubSharing.jsx'
import './ProjectCollaborationPanel.css'
import { confirmDialog } from '../../lib/confirmDialog.js'

export const COLLABORATOR_INTRO = 'Everyone here works on the same project, and changes reach them within seconds.'

// What sharing does to the owner's own agents (backend project_agent_access),
// said while the project is still private.
const SHARING_CHANGES_AGENTS = 'Once someone joins, your agents here stop what they’re doing and start fresh: they work with this project and the web only, and no longer see earlier messages. You still do.'

function initials(name) {
  return String(name || '?').trim().replace(/^@/, '').split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase() || '?'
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

// The short line under a name: your own @handle (unless it is already the
// name), or whether they are here now.
function memberLine(member, ownHandle, name) {
  if (member.you) return ownHandle && name !== `@${ownHandle}` ? `@${ownHandle}` : 'Online'
  if (member.online) return 'Online'
  const joined = formatProjectDate(member.joined_at)
  return joined ? `Joined ${joined}` : ''
}

// A private link to send, shown once: only its digest is kept.
function LinkToCopy({ url, label }) {
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState('')
  async function copy() {
    setError('')
    try { await navigator.clipboard.writeText(url); setCopied(true) }
    catch { setError('Copy failed. Select the link and copy it manually.') }
  }
  return <>
    <div className="share-link">
      <input className="m-input" readOnly value={url} aria-label={label} onFocus={event => event.currentTarget.select()} />
      <Button variant="outline" size="lg" onClick={copy}>{copied ? <><Check size={14} /> Copied</> : <><Copy size={14} /> Copy</>}</Button>
    </div>
    {error && <p className="settings-message settings-message--error" role="alert">{error}</p>}
  </>
}

// One person with access: the owner, or a member (everyone else is one kind
// of member, routes/projects MEMBER_ROLE). The owner removes a member, and
// gives one who joined by link a new link when their browser lost its access.
// `newLink`: that link while it is unused, with its `join_url` where it was made.
function MemberRow({ member, account, onRemove = null, onNewLink = null, newLink = null, onCancelLink = null, busy = false }) {
  // The owner goes by their Möbius @handle, never the local sign-in name.
  const name = member.you && member.role === 'owner' && account.handle ? `@${account.handle}` : member.display_name
  const line = memberLine(member, account.handle, name)
  const picture = member.you ? account.avatarUrl : null
  return <li>
    <span className="share-avatar">{picture ? <img src={picture} alt="" /> : initials(name)}</span>
    <span className="share-people__who">
      <strong>{name}{member.you && <em>You</em>}</strong>
      {line && <small className={member.online && !member.you ? 'is-online' : undefined}>{line}</small>}
    </span>
    <span className="share-people__end">
      {onNewLink && <button type="button" className="share-icon-button share-people__remove" aria-label={`Make a new link for ${member.display_name}`} title="Lost access? Make them a new link" disabled={busy} onClick={onNewLink}><Link2 size={15} /></button>}
      {onRemove && <button type="button" className="share-icon-button share-people__remove" aria-label={`Remove ${member.display_name}`} title="Remove access" disabled={busy} onClick={onRemove}><Trash2 size={15} /></button>}
      <span className="share-people__role">{member.role === 'owner' ? 'Owner' : 'Member'}</span>
    </span>
    {newLink && <div className="share-people__link">
      {newLink.join_url && <LinkToCopy key={newLink.id} url={newLink.join_url} label={`New link for ${member.display_name}`} />}
      <p className="share-note">
        <span>{newLink.join_url
          ? `Send this only to ${member.display_name}: it opens the project as them, with their name and private chats. It works once, expires in 7 days, and stops working if you make another.`
          : `The new link you made for ${member.display_name} hasn’t been used yet. Making another one stops it from working.`}</span>
        <button type="button" className="share-icon-button" aria-label={`Cancel the new link for ${member.display_name}`} title="Cancel link" disabled={busy} onClick={onCancelLink}><X size={15} /></button>
      </p>
    </div>}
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
  const [madeLinks, setMadeLinks] = useState({}) // by invitation id, while this page is open
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const members = collaboration.data?.members || []
  const allInvites = collaboration.data?.invites || []
  const invites = allInvites.filter(invite => !invite.member_id)
  const newLinkFor = memberId => {
    const invite = allInvites.find(each => each.member_id === memberId)
    return invite ? { ...invite, join_url: madeLinks[invite.id] } : null
  }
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
        project_id: project.id, handle: cleanHandle,
      }), 'Invitation failed:'))
      setHandle('')
    })
  }
  const removeMember = async (memberId, name) => {
    if (!(await confirmDialog({ title: `Remove ${name} from this project?`, message: 'They lose access straight away. You can invite them again later.', confirmLabel: 'Remove', tone: 'danger' }))) return
    void act(memberId, 'Could not remove that person.', async () => okOrThrow(await api.projects.revokeMember(project.id, memberId), 'Removal failed:'))
  }
  const makeLink = memberId => act(memberId, 'Could not make that link.', async () => {
    const link = await jsonOrThrow(await api.projects.createMemberLink(project.id, memberId), 'New link failed:')
    setMadeLinks(made => ({ ...made, [link.id]: link.join_url }))
  })
  const trustAgain = async () => {
    if (!(await confirmDialog({ title: 'Trust this project again?', message: 'Its agents get full access, and Möbius runs Git with the settings in its .git folder, including any a collaborator’s agent wrote while it was shared.', confirmLabel: 'Trust again' }))) return
    void act('trust', 'Could not trust this project again.', async () => okOrThrow(await api.projects.trust(project.id), 'Trust failed:'))
  }
  const revokeInvite = inviteId => act(inviteId, 'Could not revoke that invitation.', async () => okOrThrow(await api.projects.revokeInvite(project.id, inviteId), 'Invitation removal failed:'))

  return <>
    <form className="share-invite" onSubmit={sendInvite}>
      <label className="m-input-box share-invite__field">
        <AtSign size={15} aria-hidden="true" />
        <input value={handle} maxLength={40} placeholder="Invite by @handle" aria-label="Their Möbius @handle" autoCapitalize="none" autoCorrect="off" spellCheck={false} onChange={event => setHandle(event.target.value)} />
      </label>
      <Button type="submit" size="lg" disabled={busy === 'invite' || !cleanHandle}>{busy === 'invite' ? 'Sending…' : 'Invite'}</Button>
    </form>
    <InviteResult sentInvite={sentInvite} />
    {collaboration.data?.confined === false && <p className="share-note">{SHARING_CHANGES_AGENTS}</p>}
    {collaboration.data?.confined && members.length === 1 && <div className="share-note share-trust" role="status">
      <p><strong>Agents here still work locked down.</strong> While this project was shared, a collaborator’s agent could change its files and its hidden Git settings, which can run programs. Agents keep limited access, and Möbius ignores those Git settings, until you trust the project again.</p>
      <Button variant="outline" disabled={busy === 'trust'} onClick={trustAgain}><ShieldCheck size={14} aria-hidden="true" /> {busy === 'trust' ? 'Trusting…' : 'Trust this project again'}</Button>
    </div>}
    {linkedProjectAppId(project) && <p className="share-note">This shares the app’s source files. Only you can update the installed app; its data stays separate.</p>}
    {error && <p className="settings-message settings-message--error" role="alert">{error}</p>}

    {collaboration.isError ? <Button variant="outline" onClick={() => collaboration.refetch()}>Retry</Button>
      : collaboration.isLoading ? <p className="share-note">Loading people…</p>
      : <ul className="share-people share-card" aria-label="People with access">
        {members.map(member => <MemberRow key={member.id} member={member} account={account}
          onNewLink={member.by_link ? () => void makeLink(member.id) : null}
          newLink={newLinkFor(member.id)} onCancelLink={() => void revokeInvite(newLinkFor(member.id)?.id)}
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
  // Hide the link once it is revoked or used: it no longer works.
  const live = created && (collaboration.data?.invites || []).some(invite => invite.id === created.id) ? created : null

  async function createLink() {
    if (busy) return
    setBusy(true); setError('')
    try {
      const invite = await jsonOrThrow(await api.projects.createInvite(project.id, { invitee_name: null }), 'Invitation failed:')
      setCreated(invite)
      await collaboration.refetch()
    } catch (cause) {
      setError(cause?.message || 'Could not create that link.')
    } finally { setBusy(false) }
  }

  return <div className="share-way">
    <button type="button" className="share-way__head" disabled={busy} onClick={() => void createLink()}>
      <span className="share-way__icon"><Link2 size={17} aria-hidden="true" /></span>
      <span className="share-way__copy">
        <strong>{busy ? 'Creating link…' : live ? 'Create another invite link' : 'Create an invite link'}</strong>
        <small>For someone without Möbius. Works once and expires in 7 days. Their chats here use your AI subscription.</small>
      </span>
    </button>
    {live && <div className="share-way__body share-link-box">
      <LinkToCopy key={live.id} url={live.join_url} label="Invitation link" />
    </div>}
    {error && <p className="settings-message settings-message--error" role="alert">{error}</p>}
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
      <ChevronDown className="share-way__chevron" size={17} aria-hidden="true" />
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
        status={activeCopies > 0 && <span className="share-way__status"><span className="status-dot__mark" aria-hidden="true" />{activeCopies} copy link{activeCopies === 1 ? '' : 's'} active</span>}>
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
