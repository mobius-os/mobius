/* Settings › Devices › Shared Möbius › Shared with me: other owners' Möbius this
   owner's mobius.you account was invited to. Accept agrees, Not now marks an
   invitation read and keeps Accept; Open signs in there. Leave and Decline
   open the sharing Möbius, which asks to confirm and checks the account: the
   recipient never has to wait for its owner. */
import { Globe } from '@openai/apps-sdk-ui/components/Icon'
import { apiFetch } from '../../api/client.js'
import { addressHost } from '../../lib/devices.js'
import ActionFailure from './ActionFailure.jsx'
import { serverRefusal } from './useKeyedActions.js'

const BUTTON = 'settings__btn settings__btn--outline settings__btn--sm'
const sameShare = (a, b) => a?.grant_id === b.grant_id && a?.origin === b.origin

export default function SharedWithMe({ shared, action, onLinkAccount }) {
  const { run, pending, failureOf } = action
  const unlinked = shared.error?.code === 'account_unlinked'
  const ready = shared.status === 'ready'
  const locked = !ready || pending.length > 0

  const respond = (instance, choice) => run(`${choice}:${instance.grant_id}`, async () => {
    const response = await apiFetch('/connect/browser-access/shared/respond', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ origin: instance.origin, grant_id: instance.grant_id, action: choice }),
    })
    if (!response.ok) throw await serverRefusal(response)
    const updated = (await response.json())?.instance
    if (!sameShare(updated, instance)) throw new Error('Unexpected response')
    shared.update(items => items.map(item => sameShare(item, instance) ? updated : item))
  }, 'Couldn’t confirm your answer. Try again.')

  const quiet = unlinked ? null
    : shared.status === 'loading' ? 'Loading…'
      : shared.status === 'failed' ? 'Couldn’t load what’s shared with you. Möbius will try again.'
        : ready && !shared.items.length ? 'Nothing is shared with you yet.' : null

  return (
    <section className="settings-group" aria-labelledby="shared-with-me-title">
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id="shared-with-me-title">Shared with me</h2>
        </div>
      </div>
      <div className="settings-list">
        {unlinked && (
          <div className="settings-item">
            <span className="settings-item__body"><span className="settings-item__sub settings-item__sub--wrap">Link your mobius.you account to see the Möbius shared with you.</span></span>
            <button type="button" className={BUTTON} onClick={onLinkAccount}>Link account</button>
          </div>
        )}
        {quiet && <div className="settings-item"><span className="settings-item__sub settings-item__sub--wrap">{quiet}</span></div>}
        {shared.items.map(instance => {
          const invited = instance.status === 'invited'
          const answering = choice => pending.includes(`${choice}:${instance.grant_id}`)
          // A lost answer that did arrive shows as the row's new state, so the
          // doubt about it shows only while that answer is still to be given.
          const failure = invited && failureOf(`accept:${instance.grant_id}`, instance.unread && `later:${instance.grant_id}`)
          return (
            <div className="settings-item settings-item--icon-row devices-actions" key={`${instance.origin}/${instance.grant_id}`}>
              <span className="settings-item__icon" aria-hidden="true"><Globe width={18} height={18} /></span>
              <span className="settings-item__body">
                <span className="settings-item__title" title={instance.name}>{instance.name}</span>
                <span className="settings-item__sub settings-item__sub--wrap">{invited ? 'Invitation from' : 'Shared by'} {instance.owner_handle} · {addressHost(instance.origin)}</span>
                <ActionFailure place="row" message={failure} />
              </span>
              <span className="settings-item__trail">
                {invited && instance.unread && <button type="button" className={BUTTON} disabled={locked} onClick={() => respond(instance, 'later')}>{answering('later') ? 'Saving…' : 'Not now'}</button>}
                {instance.leave_url && ready && (
                  <a className={BUTTON} href={instance.leave_url} target="_blank" rel="noopener noreferrer"
                    title={`Give up your access to ${instance.name}. You won’t need to wait for ${instance.owner_handle || 'its owner'}.`}>
                    {invited ? 'Decline' : 'Leave'}
                  </a>
                )}
                {invited
                  ? <button type="button" className="settings__btn settings__btn--sm" disabled={locked} onClick={() => respond(instance, 'accept')}>
                    {answering('accept') ? 'Saving…' : 'Accept'}
                  </button>
                  : instance.status === 'accepted' && ready && <a className={BUTTON} href={instance.open_url} target="_blank" rel="noopener noreferrer">Open</a>}
              </span>
            </div>
          )
        })}
      </div>
    </section>
  )
}
