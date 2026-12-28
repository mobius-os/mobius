import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ExternalLink from 'lucide-react/dist/esm/icons/external-link.mjs'
import LogOut from 'lucide-react/dist/esm/icons/log-out.mjs'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { isSharedWithYou, leaveReceivedProject, receivedInvitesQuery, removeReceivedInvite } from '../../lib/receivedProjectInvites.js'
import ProjectIdentityIcon from './ProjectIdentityIcon.jsx'
import Button from '../ui/Button.jsx'
import '../SettingsView/SettingsPage.css'
import './ProjectInvitations.css'

// Members are one kind (routes/projects MEMBER_ROLE, sent as maintainer); a
// Möbius from before still may invite someone as a viewer or editor.
function roleLabel(role) {
  if (!role || role === 'maintainer') return 'Member'
  return role[0].toUpperCase() + role.slice(1)
}

// The shared workspace lives on the inviter's Möbius. Open its tab during the
// click itself so a popup blocker allows it, then point it at the URL once the
// server has answered (or close it if that failed).
async function openInNewTab(loadUrl) {
  const tab = window.open('about:blank', '_blank')
  try {
    const url = await loadUrl()
    if (tab) {
      tab.opener = null
      tab.location.replace(url)
    } else {
      window.location.assign(url)
    }
  } catch (cause) {
    tab?.close()
    throw cause
  }
}

// Invitations other people sent to this Möbius by @handle, and the projects
// they have shared that were accepted here. The project stays on their Möbius:
// nothing is copied. When their Möbius offers remote projects, it opens here
// in its own tab (`onOpenRemote`); otherwise it opens on theirs in a new tab.
export default function ProjectInvitations({ onOpenRemote }) {
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const queryClient = useQueryClient()
  const query = useQuery({
    ...receivedInvitesQuery,
    refetchInterval: 60_000,
    refetchOnWindowFocus: true,
  })
  const rows = Array.isArray(query.data) ? query.data : []
  const pending = rows.filter(row => row.status === 'pending')
  const shared = rows.filter(isSharedWithYou)
  // Expired invitations stay listed until removed, but nothing is waiting on them.
  const waiting = pending.filter(row => !row.expired).length
  if (!pending.length && !shared.length) return null

  async function act(row, kind, run) {
    if (busy) return
    setBusy(`${kind}:${row.id}`); setError('')
    try {
      await run()
    } catch (cause) {
      setError(cause?.message || 'That didn’t work. Try again.')
    } finally {
      setBusy('')
      void query.refetch()
    }
  }

  const accept = row => act(row, 'accept', row.remote_project
    ? async () => onOpenRemote?.(await jsonOrThrow(await api.projects.acceptReceivedInvite(row.id), 'Accept failed:'))
    : () => openInNewTab(async () => (
      await jsonOrThrow(await api.projects.acceptReceivedInvite(row.id), 'Accept failed:')
    ).open_url))
  const open = row => act(row, 'open', row.remote_project
    ? async () => onOpenRemote?.(row)
    : () => openInNewTab(async () => (
      await jsonOrThrow(await api.projects.openReceivedProject(row.id), 'Open failed:')
    ).url))
  const decline = row => act(row, 'decline', async () => {
    const response = await api.projects.declineReceivedInvite(row.id)
    // Its sender withdrew it meanwhile.
    if (!response.ok && response.status !== 404) await jsonOrThrow(response, 'Decline failed:')
  })
  const remove = row => act(row, 'remove', () => removeReceivedInvite(queryClient, row))
  const leave = row => act(row, 'leave', () => leaveReceivedProject(queryClient, row))

  return (
    <div className="project-invitations projects-collection">
      {pending.length > 0 && <section aria-labelledby="project-invitations-heading">
        <h2 className="drawer__label drawer__label--section projects-directory__label" id="project-invitations-heading">Invitations {waiting > 0 && <span>{waiting}</span>}</h2>
        <div className="project-invitations__list">
          {pending.map(row => (
            <div className="project-invitations__invite" key={row.id}>
              <ProjectIdentityIcon project={{ kind: row.project_type }} size={36} />
              <span className="projects-collection__copy">
                <strong className="settings-item__title">{row.project_name}</strong>
                <small className="settings-item__sub">{row.expired ? `@${row.from_handle}’s invitation expired` : `@${row.from_handle} invited you · ${roleLabel(row.role)}`}</small>
              </span>
              <span className="project-invitations__actions">
                {row.expired
                  ? <Button size="sm" variant="outline" disabled={!!busy} onClick={() => void remove(row)}>Remove</Button>
                  : <>
                    <Button size="sm" disabled={!!busy} onClick={() => void accept(row)}>{busy === `accept:${row.id}` ? 'Joining…' : 'Accept'}</Button>
                    <Button size="sm" variant="outline" disabled={!!busy} onClick={() => void decline(row)}>Decline</Button>
                  </>}
              </span>
            </div>
          ))}
        </div>
      </section>}

      {shared.length > 0 && <section aria-labelledby="project-shared-heading">
        <h2 className="drawer__label drawer__label--section projects-directory__label" id="project-shared-heading">Shared with you</h2>
        <div className="projects-collection--list">
          {shared.map(row => (
            <div className="projects-collection__row" key={row.id}>
              <button type="button" className="projects-collection__main" disabled={!!busy || row.access_expired} onClick={() => void open(row)}>
                <ProjectIdentityIcon project={{ kind: row.project_type }} size={36} />
                <span className="projects-collection__copy">
                  <strong className="settings-item__title">{row.project_name}</strong>
                  <small className="settings-item__sub">{row.access_expired ? `@${row.from_handle}’s project · access ended` : `@${row.from_handle}’s project · ${roleLabel(row.role)}`}</small>
                </span>
                {!row.access_expired && !row.remote_project && <ExternalLink className="project-invitations__external" size={15} aria-label="Opens in a new tab" />}
              </button>
              <button
                type="button"
                className="project-invitations__remove"
                aria-label={row.access_expired ? `Remove ${row.project_name} from your list` : `Leave ${row.project_name}`}
                title={row.access_expired ? 'Remove from your list' : 'Leave project'}
                disabled={!!busy}
                onClick={() => void leave(row)}
              >{row.access_expired ? <X size={15} /> : <LogOut size={15} />}</button>
            </div>
          ))}
        </div>
      </section>}
      {error && <p className="projects-error" role="alert">{error}</p>}
    </div>
  )
}
