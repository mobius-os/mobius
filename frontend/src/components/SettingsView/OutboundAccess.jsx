/* Settings › Devices › Who has access to your Möbius: other owners' Möbius that may
   run commands on this one. Access goes out as an offer to their @handle (or,
   for a Möbius without one, by pasting its connect command); waiting offers
   and live connections are listed with Withdraw, Full access, Reconnect and
   Revoke. */
import { useState } from 'react'
import { Desktop, Plus } from '@openai/apps-sdk-ui/components/Icon'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { connectionLine, connectionStopped } from '../../lib/devices.js'
import ActionFailure from './ActionFailure.jsx'
import { SharedMobiusSummary } from './DevicesSummary.jsx'
import '../ui/Switch.css'

const BUTTON = 'settings__btn settings__btn--outline settings__btn--sm'
const EMPTY = { handle: '', label: '', command: '', agent: false }
const ICON = <span className="settings-item__icon" aria-hidden="true"><Desktop width={18} height={18} /></span>

function GiveAccess({ access, pending, failureOf, agentSupported, onClose }) {
  const [byHandle, setByHandle] = useState(true)
  const [draft, setDraft] = useState(EMPTY)
  // The action this form last tried; an earlier form's failure is not its own.
  const [tried, setTried] = useState(null)
  const key = byHandle ? 'send-offer' : 'grant-access'
  const failure = tried === key && failureOf(key)
  const set = field => event => setDraft(current => ({ ...current, [field]: field === 'agent' ? event.target.checked : event.target.value }))
  const via = byHandle ? 'handle' : 'command'
  const sending = pending.includes('send-offer')
  const connecting = pending.includes('grant-access')
  // While a grant is out, the draft it was sent from can't change or switch modes.
  const submitting = sending || connecting
  const submit = async event => {
    event.preventDefault()
    setTried(key)
    const sent = byHandle ? access.sendOffer({ ...draft, byHandle }) : access.grantByCommand({ ...draft, byHandle })
    if (await sent) onClose()
  }
  // Full access chosen but no longer offered stays visible so it can be unticked.
  const withdrawn = draft.agent && !agentSupported
  return (
    <form className="settings-item settings-item--block devices-form" onSubmit={submit}>
      <div className="devices-choice" role="group" aria-label="How to give access">
        <button type="button" aria-pressed={byHandle} disabled={submitting} onClick={() => setByHandle(true)}>By @handle</button>
        <button type="button" aria-pressed={!byHandle} disabled={submitting} onClick={() => setByHandle(false)}>Paste command</button>
      </div>
      {byHandle ? (
        <label className="settings-field">
          <span className="settings-field__label">Their Möbius @handle</span>
          <input className="settings-input" value={draft.handle} maxLength={31} autoFocus autoComplete="off" autoCapitalize="none"
            spellCheck={false} placeholder="@alex" disabled={submitting} onChange={set('handle')} />
        </label>
      ) : <>
        <label className="settings-field">
          <span className="settings-field__label">Name</span>
          <input className="settings-input" value={draft.label} maxLength={80} autoFocus placeholder="Alex’s Möbius" disabled={submitting} onChange={set('label')} />
        </label>
        <label className="settings-field">
          <span className="settings-field__label">Their connect command</span>
          <textarea className="settings-input" value={draft.command} rows={2} spellCheck={false} placeholder="curl … | sh" disabled={submitting} onChange={set('command')} />
        </label>
      </>}
      {(agentSupported || draft.agent) && (
        <label className="devices-form__check">
          <input type="checkbox" checked={draft.agent} disabled={submitting} onChange={set('agent')} />
          <span>Full access<small>They can also use this Möbius as your agents do, with owner-level authority.</small></span>
        </label>
      )}
      {withdrawn && <p className="settings-field__hint" role="status">This Möbius isn’t offering full access right now. Untick it to go ahead without.</p>}
      <p className="settings-field__hint">{byHandle ? 'Once they accept, they can run any command here until you revoke it.' : 'They can run any command here until you revoke it.'}</p>
      <ActionFailure place="form" message={failure} />
      <div className="settings-actions">
        <button type="button" className={BUTTON} onClick={onClose} disabled={submitting}>Cancel</button>
        <button type="submit" className="settings__btn settings__btn--sm" disabled={!access.ready({ ...draft, via, byHandle })}>
          {byHandle ? (sending ? 'Sending…' : 'Send offer') : (connecting ? 'Connecting…' : 'Give access')}
        </button>
      </div>
    </form>
  )
}

function SentOffer({ offer, disabled, withdrawing, failure, onWithdraw }) {
  const expired = offer.status === 'expired'
  // delivered_to is recorded only once their Möbius confirmed receiving it.
  const unconfirmed = !expired && !offer.delivered_to
  const full = offer.agent ? ' · full access' : ''
  return (
    <div className="settings-item settings-item--icon-row">
      {ICON}
      <span className="settings-item__body">
        <span className="settings-item__title">@{offer.handle}</span>
        <span className="settings-item__sub settings-item__sub--wrap">
          {expired ? 'Offer expired without being accepted'
            : unconfirmed ? `Offer not confirmed yet; it may still arrive${full}`
              : `Offer sent, waiting for them to accept${full}`}
        </span>
        <ActionFailure place="row" message={failure} />
      </span>
      <span className="settings-item__trail">
        <button type="button" className={BUTTON} onClick={onWithdraw} disabled={disabled || withdrawing}>{withdrawing ? 'Withdrawing…' : 'Withdraw'}</button>
      </span>
    </div>
  )
}

function Connection({ connection, locked, pending, failureOf, agentSupported, access, onFullAccess, onRevoke }) {
  const stopped = connectionStopped(connection)
  const revoking = pending.includes(`revoke:${connection.id}`)
  const reconnecting = pending.includes(`reconnect:${connection.id}`)
  // Doubt about a reconnect ends once the connection is no longer stopped.
  const failure = failureOf(`revoke:${connection.id}`, stopped && `reconnect:${connection.id}`, `agent:${connection.id}`)
  return (
    <div className="settings-item settings-item--icon-row devices-actions">
      {ICON}
      <span className="settings-item__body">
        <span className="settings-item__title" title={connection.label}>{connection.label}</span>
        <span className="settings-item__sub settings-item__sub--wrap">{connectionLine(connection)}</span>
        <ActionFailure place="row" message={failure} />
      </span>
      <span className="settings-item__trail">
        {agentSupported && connection.status === 'active' && (
          <label className="devices-switch">
            Full access
            <Switch className="settings-switch" checked={connection.agent} aria-label={`Full access for ${connection.label}`}
              disabled={locked || pending.includes(`agent:${connection.id}`)} onCheckedChange={value => onFullAccess(connection, value)} />
          </label>
        )}
        {stopped && (
          <button type="button" className={BUTTON} onClick={() => access.reconnect(connection)} disabled={locked || reconnecting || revoking}>
            {reconnecting ? 'Reconnecting…' : 'Reconnect'}
          </button>
        )}
        <button type="button" className="settings__btn settings__btn--danger settings__btn--sm" onClick={() => onRevoke(connection)} disabled={locked || reconnecting || revoking}>
          {revoking ? 'Revoking…' : connection.online ? 'Revoke' : 'Remove'}
        </button>
      </span>
    </div>
  )
}

export default function OutboundAccess({ outbound, offers, access, action, confirm, notice, onOpenSharedMobius }) {
  const [giving, setGiving] = useState(false)
  const { pending, failureOf } = action
  const shown = outbound.status === 'ready' || outbound.status === 'stale'
  const locked = outbound.status !== 'ready'
  const agentSupported = outbound.data?.agent_access === true
  const sent = offers.data?.sent || []
  const offersPaused = offers.status !== 'ready'
  // A withdrawal that may not have arrived can lose its row to the next read.
  const orphaned = action.failureWithoutRow('withdraw')
  const setFullAccess = async (connection, enabled) => {
    if (enabled && !await confirm({
      title: `Give ${connection.label} full access?`, message: 'It can also use this Möbius as your agents do, with owner-level authority.',
      confirmLabel: 'Give full access',
    })) return
    access.setFullAccess(connection, enabled)
  }
  const revoke = async connection => {
    if (!await confirm({
      title: connection.online ? `Revoke ${connection.label}’s access?` : `Remove ${connection.label}?`,
      message: 'It can no longer run commands on this Möbius.', confirmLabel: connection.online ? 'Revoke' : 'Remove', tone: 'danger',
    })) return
    access.revoke(connection)
  }
  return (
    <section className="settings-group" aria-labelledby="devices-access-title">
      <div className="settings-group__head">
        <div className="settings-group__heading devices-heading">
          <h2 className="settings-group__title" id="devices-access-title">Who has access to your Möbius</h2>
          <p className="settings-group__desc">People who sign in, and other Möbius that can run commands here.</p>
        </div>
        {!giving && (
          <button type="button" className={`${BUTTON} settings-group__aside`} onClick={() => setGiving(true)} disabled={locked}>
            <Plus width={15} height={15} aria-hidden="true" />Give access
          </button>
        )}
      </div>
      <div className="settings-list">
        {giving && <GiveAccess access={access} pending={pending} failureOf={failureOf} agentSupported={agentSupported} onClose={() => setGiving(false)} />}
        {/* People who sign in here have their own page. */}
        <SharedMobiusSummary onOpen={onOpenSharedMobius} />
        {sent.map(offer => (
          <SentOffer key={offer.id} offer={offer} disabled={offersPaused || access.settlingWithdrawIds.includes(offer.id)}
            withdrawing={pending.includes(`withdraw:${offer.id}`)} failure={failureOf(`withdraw:${offer.id}`)} onWithdraw={() => access.withdraw(offer)} />
        ))}
        {outbound.items.map(connection => (
          <Connection key={connection.id} connection={connection} locked={locked} pending={pending} failureOf={failureOf}
            agentSupported={agentSupported} access={access} onFullAccess={setFullAccess} onRevoke={revoke} />
        ))}
        {!giving && !sent.length && !outbound.items.length && (
          <div className="settings-item"><span className="settings-item__sub settings-item__sub--wrap">{shown ? 'No other Möbius can run commands here.' : outbound.status === 'failed' ? outbound.error?.message : 'Loading…'}</span></div>
        )}
      </div>
      <ActionFailure place="page" message={orphaned} />
      {notice && <p className="settings-message" role="status">{notice}</p>}
    </section>
  )
}
