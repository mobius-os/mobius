/* Settings › Devices › Shared Möbius › People with access: mobius.you accounts invited
   to use this Möbius in their own browser, with Full access, Invite again and
   Revoke. A revoked row stays while its stop or directory cleanup is still
   unconfirmed, with Retry. */
import { useState } from 'react'
import { Plus, Users } from '@openai/apps-sdk-ui/components/Icon'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { apiFetch } from '../../api/client.js'
import { grantLine, offersFullAccess, shownGrants } from '../../lib/devices.js'
import ActionFailure from './ActionFailure.jsx'
import { serverRefusal } from './useKeyedActions.js'
import '../ui/Switch.css'

const ENDPOINT = '/connect/browser-access'
const BUTTON = 'settings__btn settings__btn--outline settings__btn--sm'
const json = body => ({ headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
export const FULL_ACCESS_NOTE = 'Full access also lets that person, and the agents they start, delete and recover chats and projects, permanently erase uninstalled apps (skipping their recovery window), apply updates or cancel ones not yet applied, restart, stop a chat’s compaction, set app badges and tidy notifications. Settings, your provider, accounts, keys, credit, skills, schedules and sharing stay yours.'

function revokeFallback(grant) {
  if (grant.directory_cleanup_pending) return 'Access here stays revoked. Couldn’t confirm the directory removal; try again when it’s available.'
  if (grant.status === 'revoked') return 'Access stays revoked. Couldn’t confirm that their remaining work stopped; try again when it’s available.'
  return 'Couldn’t confirm that access was revoked. Check the list before trying again.'
}

function Invite({ locked, inviting, failureOf, onInvite, onCancel }) {
  const [handle, setHandle] = useState('')
  // Whom this form last tried to invite; an earlier failure is not its own.
  const [tried, setTried] = useState(null)
  const recipient = handle.trim()
  const failure = tried === recipient && failureOf(`invite:${recipient}`)
  return (
    <form className="settings-item settings-item--block devices-form" onSubmit={async event => {
      event.preventDefault()
      setTried(recipient)
      if (await onInvite(recipient)) onCancel()
    }}>
      <div className="devices-form__line">
        <label className="settings-field">
          <span className="settings-field__label">mobius.you handle</span>
          <input className="settings-input" value={handle} maxLength={31} placeholder="your-friend" autoComplete="off" autoFocus
            autoCapitalize="none" spellCheck={false} disabled={locked} onChange={event => setHandle(event.target.value)} />
        </label>
        <button type="button" className={BUTTON} onClick={onCancel} disabled={inviting(recipient)}>Cancel</button>
        <button type="submit" className="settings__btn settings__btn--sm" disabled={locked || !recipient}>{inviting(recipient) ? 'Inviting…' : 'Invite'}</button>
      </div>
      <ActionFailure place="form" message={failure} />
      <p className="settings-field__hint">They can read what’s here and take powerful actions, including running commands on your devices. Invite only someone you trust.</p>
    </form>
  )
}

function Person({ grant, locked, pending, failureOf, onFullAccess, onInviteAgain, onRevoke }) {
  const name = grant.kind === 'account' ? grant.recipient_handle || 'Account recipient' : grant.label
  const revoking = pending.includes(`revoke:${grant.id}`)
  return (
    <div className="settings-item settings-item--icon-row devices-actions">
      <span className="settings-item__icon" aria-hidden="true"><Users width={18} height={18} /></span>
      <span className="settings-item__body">
        <span className="settings-item__title" title={name}>{name}</span>
        <span className="settings-item__sub settings-item__sub--wrap">{grantLine(grant)}</span>
        {grant.stop_pending && <span className="settings-item__sub settings-item__sub--wrap devices-block__text--warning" role="status">Access revoked. Some of their work is still stopping.</span>}
        {grant.directory_cleanup_pending && <span className="settings-item__sub settings-item__sub--wrap devices-block__text--warning" role="status">Access revoked. The listing may still show in their account until the directory removes it, but it can’t let them in.</span>}
        <ActionFailure place="row" message={failureOf(`revoke:${grant.id}`, `full:${grant.id}`, `invite:${grant.id}`)} />
      </span>
      {grant.status === 'revoked' ? (
        <button type="button" className={BUTTON} onClick={() => onRevoke(grant, false)} disabled={locked}>
          {revoking ? 'Retrying…' : 'Try again'}
        </button>
      ) : (
        <span className="settings-item__trail">
          {offersFullAccess(grant) && (
            <label className="devices-switch" title={FULL_ACCESS_NOTE}>
              Full access
              <Switch className="settings-switch" checked={grant.full_access} aria-label={`Full access for ${name}`}
                disabled={locked} onCheckedChange={value => onFullAccess(grant, value)} />
            </label>
          )}
          {grant.kind === 'account' && (grant.status === 'inactive' || grant.status === 'pending') && (
            <button type="button" className={BUTTON} onClick={() => onInviteAgain(grant)} disabled={locked}>
              {pending.includes(`invite:${grant.id}`) ? 'Inviting…' : 'Invite again'}
            </button>
          )}
          <button type="button" className="settings__btn settings__btn--danger settings__btn--sm" onClick={() => onRevoke(grant, true)} disabled={locked}>
            {revoking ? 'Revoking…' : 'Revoke'}
          </button>
        </span>
      )}
    </div>
  )
}

export default function PeopleWithAccess({ grants, action, confirm }) {
  const [inviting, setInviting] = useState(false)
  const { run, pending, failureOf } = action
  const hasList = grants.status === 'ready' || grants.status === 'stale'
  const locked = grants.status !== 'ready' || pending.length > 0
  const shown = shownGrants(grants.items)

  const putGrant = grant => grants.update(items => items.some(item => item.id === grant.id)
    ? items.map(item => item.id === grant.id ? grant : item)
    : [grant, ...items])

  // Keyed by the form's handle, or by the row it was tapped on, so it shows there.
  const invite = (recipient, about = recipient) => run(`invite:${about}`, async () => {
    const response = await apiFetch(`${ENDPOINT}/accounts`, { method: 'POST', ...json({ recipient_handle: recipient }) })
    if (!response.ok) throw await serverRefusal(response)
    const { grant } = await response.json()
    if (!grant?.id || grant.kind !== 'account') throw new Error('Unexpected response')
    // A new invitation revokes any inactive grant for the same person, as the
    // server does. A pending grant is retried under its reserved id instead.
    grants.update(items => items.map(item => (
      item.id !== grant.id && item.kind === 'account' && item.status === 'inactive' && item.recipient_handle === grant.recipient_handle
    ) ? { ...item, status: 'revoked' } : item))
    putGrant(grant)
  }, 'Couldn’t confirm the invitation was added. Check the list before trying again.')

  const setFullAccess = async (grant, enabled) => {
    const name = grant.recipient_handle || grant.label
    if (enabled && !await confirm({ title: `Give ${name} full access?`, message: FULL_ACCESS_NOTE, confirmLabel: 'Give full access' })) return
    run(`full:${grant.id}`, async () => {
      const response = await apiFetch(`${ENDPOINT}/${encodeURIComponent(grant.id)}`, { method: 'PATCH', ...json({ full_access: enabled }) })
      if (!response.ok) throw await serverRefusal(response)
      const updated = (await response.json())?.grant
      if (updated?.id !== grant.id || updated.full_access !== enabled) throw new Error('Unexpected response')
      putGrant(updated)
    }, 'Couldn’t confirm the Full access change. Check the list before trying again.')
  }

  const revoke = async (grant, ask) => {
    const name = grant.recipient_handle || grant.label
    if (ask && !await confirm({
      title: `Revoke ${name}’s access?`, message: 'Their sessions end and work they started here is stopped. Coming back needs a new invitation.',
      confirmLabel: 'Revoke', tone: 'danger',
    })) return
    run(`revoke:${grant.id}`, async () => {
      const response = await apiFetch(`${ENDPOINT}/${encodeURIComponent(grant.id)}`, { method: 'DELETE' })
      if (!response.ok) throw await serverRefusal(response)
      // 202: revoked here, but some follow-up work is unconfirmed.
      const result = response.status === 202 ? await response.json() : { revoked: true }
      if (result?.revoked !== true) throw new Error('Unexpected response')
      putGrant({
        ...grant, status: 'revoked',
        stop_pending: Boolean(result.pending_commands?.length || result.pending_chat_ids?.length || result.stop_incomplete),
        directory_cleanup_pending: result.directory_cleanup_pending === true,
      })
    }, revokeFallback(grant))
  }

  return (
    <section className="settings-group" aria-labelledby="shared-people-title">
      <div className="settings-group__head">
        <div className="settings-group__heading devices-heading">
          <h2 className="settings-group__title" id="shared-people-title">People with access</h2>
          <p className="settings-group__desc">They sign in to this Möbius with their mobius.you account.</p>
        </div>
        {hasList && !inviting && (
          <button type="button" className={`${BUTTON} settings-group__aside`} onClick={() => setInviting(true)} disabled={locked}>
            <Plus width={15} height={15} aria-hidden="true" />Invite
          </button>
        )}
      </div>
      <div className="settings-list">
        {inviting && <Invite locked={locked} inviting={recipient => pending.includes(`invite:${recipient}`)} failureOf={failureOf} onInvite={recipient => invite(recipient)} onCancel={() => setInviting(false)} />}
        {shown.map(grant => (
          <Person key={grant.id} grant={grant} locked={locked} pending={pending} failureOf={failureOf}
            onFullAccess={setFullAccess} onInviteAgain={grant => invite(grant.recipient_handle, grant.id)} onRevoke={revoke} />
        ))}
        {!inviting && !shown.length && (
          <div className="settings-item"><span className="settings-item__sub settings-item__sub--wrap">
            {hasList ? 'No one else has access.' : grants.status === 'failed' ? grants.error?.message : 'Loading…'}
          </span></div>
        )}
      </div>
      {hasList && shown.some(offersFullAccess) && <p className="settings-group__foot">{FULL_ACCESS_NOTE}</p>}
    </section>
  )
}
