/* Settings › Devices › Offered to you: another owner's offer to let this
   Möbius control theirs. Accepting adds it to Devices you control. Shown only while
   an offer is waiting. */
import { Desktop } from '@openai/apps-sdk-ui/components/Icon'
import ActionFailure from './ActionFailure.jsx'

export default function ReceivedOffers({ offers, locked, action, onAccept, onDecline }) {
  const { pending, failureOf } = action
  if (!offers.length) return null
  return (
    <section className="settings-group" aria-labelledby="devices-offers-title">
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id="devices-offers-title">Offered to you</h2>
        </div>
      </div>
      <div className="settings-list">
        {offers.map(offer => {
          const expired = offer.status === 'expired'
          const accepting = pending.includes(`accept:${offer.id}`)
          // Accepting and declining one offer are exclusive answers.
          const answering = accepting || pending.includes(`decline:${offer.id}`)
          return (
            <div className="settings-item settings-item--icon-row devices-actions" key={offer.id}>
              <span className="settings-item__icon" aria-hidden="true"><Desktop width={18} height={18} /></span>
              <span className="settings-item__body">
                <span className="settings-item__title">@{offer.from_handle}’s Möbius</span>
                <span className="settings-item__sub settings-item__sub--wrap">
                  {expired ? 'This offer expired. Ask them to send a new one.'
                    : `Lets this Möbius run commands there${offer.agent ? ', with full access' : ''}.`}
                </span>
                <ActionFailure place="row" message={failureOf(`accept:${offer.id}`, `decline:${offer.id}`)} />
              </span>
              <span className="settings-item__trail">
                <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={() => onDecline(offer)} disabled={locked || answering}>
                  {expired ? 'Remove' : 'Decline'}
                </button>
                {!expired && (
                  <button type="button" className="settings__btn settings__btn--sm" onClick={() => onAccept(offer)} disabled={locked || answering}>
                    {accepting ? 'Accepting…' : 'Accept'}
                  </button>
                )}
              </span>
            </div>
          )
        })}
      </div>
    </section>
  )
}
