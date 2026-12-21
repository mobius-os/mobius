/**
 * Earnings on the Möbius account page: what other people's paid runs of this
 * owner's apps brought in, and getting it out.
 *
 * Presentational, like WalletSection: figures and the reasons a button is off
 * come from the credits service as it worded them, and `useWallet` runs every
 * action. Moving money asks once more first, and that answer holds only for
 * the amount, payout account and pairing it showed. The payout account itself
 * is connected, changed or disconnected only on the credits service's side:
 * on mobius.you (`payoutsUrl`, opened in a new tab) when the paired service is
 * Möbius's own site, so a key in this Möbius can never send the owner's
 * earnings elsewhere.
 */

import { useEffect, useState } from 'react'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import { creditsMoney, earningsMoney, sentence } from '../../lib/creditsWallet.js'

// The service repays any credits owed from cleared earnings first. A
// withdrawal's amount is already what is left after that, and is sent whole;
// a conversion's is the gross amount, so the debt comes out of it.
export const CONFIRM = {
  withdraw: (amount, account) => `Send ${amount} to your Stripe account${account ? ` (${account})` : ''}? Any credits you owe are repaid from your cleared earnings first; this is what is left, and Stripe receives all of it. Stripe then pays it out to your bank on your schedule.`,
  convert: amount => `Turn ${amount} of earnings into credits? Any credits you owe are paid from it first, and the rest is added to what you can spend. This cannot be turned back into money.`,
}

const CONFIRM_LABEL = { withdraw: 'Send to Stripe', convert: 'Keep as credits' }

// A conversion can include fractions of a cent. Show exactly what will be
// sent, even when the ordinary earnings display rounds to the nearest cent.
export function confirmedMoney(micro, currency) {
  const whole = Math.floor(micro / 1_000_000)
  const fraction = String(micro % 1_000_000).padStart(6, '0').replace(/0+$/, '')
  return creditsMoney(fraction ? `${whole}.${fraction.padEnd(2, '0')}` : whole, currency)
}

/** A button-styled link to the payouts page on mobius.you, in a new tab. */
function PayoutsLink({ url, outline = false, children }) {
  const className = `settings__btn settings__btn--sm${outline ? ' settings__btn--outline' : ''}`
  return (
    <a className={className} href={url} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  )
}

/**
 * Which money moves the service allows right now. A withdrawal still being
 * confirmed allows only a check of it, never a new one.
 */
export function allowedActions(earnings, busy = '') {
  const available = amount => !busy && Number.isSafeInteger(amount) && amount > 0
  return {
    withdraw: available(earnings.withdrawable_micro)
      && typeof earnings.destination_ref === 'string' && Boolean(earnings.destination_ref.trim())
      && earnings.payouts_available !== false && Boolean(earnings.withdraw_available)
      && !earnings.withdrawal_unresolved,
    convert: available(earnings.keepable_micro) && Boolean(earnings.convert_available),
  }
}

/**
 * What a confirmation for `action` shows, from the wallet as it is read now:
 * the amount, the payout account it goes to, and the pairing they came from.
 * The service checks the amount and account again before moving money.
 */
export function confirmationTerms(action, earnings, pairing) {
  return action === 'withdraw'
    ? { action, pairing, amount_micro: earnings.withdrawable_micro,
      destination: earnings.destination ?? null, destination_ref: earnings.destination_ref }
    : { action, pairing, amount_micro: earnings.keepable_micro }
}

/**
 * Whether an open confirmation may still be shown and acted on: its move is
 * still allowed and a refreshed wallet shows exactly what it showed.
 */
export function confirmationHolds(confirmation, earnings, pairing, busy = '') {
  if (!pairing || !confirmation || !allowedActions(earnings, busy)[confirmation.action]) return false
  const now = confirmationTerms(confirmation.action, earnings, pairing)
  return Object.keys(now).every(field => now[field] === confirmation[field])
}

function countryName(code) {
  try {
    return new Intl.DisplayNames(['en'], { type: 'region' }).of(code) || code
  } catch {
    return code
  }
}

function stripeStatus(earnings) {
  if (earnings.stripe_unavailable) {
    return 'Stripe could not be checked just now. Your earnings above are unaffected.'
  }
  const account = earnings.destination ? ` (${earnings.destination})` : ''
  return earnings.transfers_active
    ? `Linked to your Stripe account${account}.`
    : `Linked to your Stripe account${account}, but Stripe is still checking it. See your Stripe dashboard.`
}

export default function EarningsPanel({
  earnings, currency, pairing = null, busy = '',
  payoutsUrl = '', serviceHost = '',
  onWithdraw = () => {}, onCheck = () => {}, onKeep = () => {},
}) {
  const [confirming, setConfirming] = useState(null)
  const [stripeOpen, setStripeOpen] = useState(false)
  const payoutsUnavailable = earnings.payouts_available === false
  const allowed = allowedActions(earnings, busy)
  const amount = earningsMoney(earnings.withdrawable, currency)
  // Keeping takes everything cleared; a withdrawal sends whole cents only.
  const keepable = Number.isFinite(earnings.keepable_micro)
    ? earningsMoney(earnings.keepable_micro / 1_000_000, currency)
    : amount
  // Only mobius.you, Möbius's own site, is named as where the owner is
  // signed in; any other paired service is named by its host, with no link.
  const elsewhere = serviceHost ? `the credits service at ${serviceHost}` : 'your credits service'
  const run = { withdraw: onWithdraw, convert: onKeep }
  const active = confirmationHolds(confirming, earnings, pairing, busy) ? confirming.action : ''
  const stale = Boolean(confirming) && !active
  useEffect(() => {
    if (stale) setConfirming(null)
  }, [stale])
  const confirm = () => {
    const terms = active ? confirming : null
    setConfirming(null)
    if (terms) run[terms.action](terms)
  }
  const ask = action => setConfirming(confirmationTerms(action, earnings, pairing))
  const checking = Boolean(earnings.withdrawal_unresolved)
  const holdDays = Number(earnings.hold_days) || 0
  const stripeBadge = earnings.stripe_unavailable
    ? <span className="settings-badge settings-badge--warning">Unavailable</span>
    : earnings.transfers_active
      ? <span className="settings-badge settings-badge--success">Connected</span>
      : <span className="settings-badge settings-badge--warning">Checking</span>

  // Why nothing can move right now, in the service's own words.
  let status = null
  if (checking) {
    // The service says why a withdrawal it can no longer retry is waiting
    // (held for a person to check, credits owing); one it can retry is
    // checked by reading its state again, which never starts another.
    status = earnings.withdraw_available
      ? 'A withdrawal is still being confirmed with Stripe. Checking it reads where it stands and never starts another.'
      : `Withdrawing: ${sentence(earnings.withdraw_unavailable_reason
        || 'a withdrawal is still open, so nothing more can be withdrawn until it is settled')}`
  } else if (!busy && !payoutsUnavailable && earnings.withdraw_available && !allowed.withdraw) {
    status = 'Your credits service could not provide the details needed to confirm a withdrawal.'
  } else if (!earnings.convert_available) {
    status = 'Nothing has cleared the hold yet, so there is nothing to withdraw or keep.'
  } else if (!payoutsUnavailable && !earnings.withdraw_available && earnings.withdraw_unavailable_reason) {
    status = `Withdrawing: ${sentence(earnings.withdraw_unavailable_reason)}`
  }

  return (
    <section className="settings-group" aria-labelledby="credits-earnings-title">
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id="credits-earnings-title">Earnings</h2>
          <p className="settings-group__desc">
            What people pay when they use your priced apps.
            {holdDays > 0
              ? ` Each payment is held for ${holdDays} days in case a card payment is disputed.`
              : ''}
          </p>
        </div>
      </div>
      <div className="settings-list">
        <div className="settings-item">
          <span className="settings-item__body"><span className="settings-item__title">Earned</span></span>
          <span className="settings-item__value">{earningsMoney(earnings.earned, currency)}</span>
        </div>
        <div className="settings-item">
          <span className="settings-item__body"><span className="settings-item__title">{payoutsUnavailable ? 'Cleared earnings' : 'Ready to withdraw'}</span></span>
          <span className="settings-item__value">{payoutsUnavailable ? keepable : amount}</span>
        </div>
        {payoutsUnavailable ? (
          <div className="settings-item">
            <span className="settings-item__body">
              <span className="settings-item__title">Payouts</span>
              <span className="settings-item__sub settings-item__sub--wrap">
                {`Payouts to ${countryName(earnings.country)} are unavailable.`}
                {earnings.convert_available && ' You can keep cleared earnings as credits now.'}
              </span>
            </span>
            {payoutsUrl && (
              <span className="settings-item__trail">
                <PayoutsLink url={payoutsUrl} outline>Change country</PayoutsLink>
              </span>
            )}
          </div>
        ) : earnings.connected ? (
          <button type="button" className="settings-item" aria-expanded={stripeOpen} aria-controls="credits-earnings-stripe" onClick={() => setStripeOpen(open => !open)}>
            <span className="settings-item__body">
              <span className="settings-item__title">Stripe</span>
              <span className="settings-item__sub settings-item__sub--wrap">{stripeStatus(earnings)}</span>
            </span>
            <span className="settings-item__trail">
              {stripeBadge}
              <ChevronDown className="settings-item__chevron" width={16} height={16} aria-hidden="true" />
            </span>
          </button>
        ) : (
          <div className="settings-item">
            <span className="settings-item__body">
              <span className="settings-item__title">Stripe</span>
              <span className="settings-item__sub settings-item__sub--wrap">
                {payoutsUrl
                  ? 'Connect your Stripe account on mobius.you, where you are signed in. Withdrawals then go straight into it.'
                  : `Connect your Stripe account with ${elsewhere}. Withdrawals then go straight into it.`}
              </span>
            </span>
            {payoutsUrl && (
              <span className="settings-item__trail">
                <PayoutsLink url={payoutsUrl}>Connect with Stripe</PayoutsLink>
              </span>
            )}
          </div>
        )}
        {!payoutsUnavailable && earnings.connected && stripeOpen && (
          <div className="settings-item-panel" id="credits-earnings-stripe">
            <p className="settings-item-panel__text">
              {`Withdrawals go to this Stripe account, and Stripe pays them out to your bank on your schedule. Change or disconnect it ${payoutsUrl ? 'on mobius.you' : `with ${elsewhere}`}.`}
            </p>
            {payoutsUrl && (
              <div className="settings-actions">
                <PayoutsLink url={payoutsUrl} outline>Manage on mobius.you</PayoutsLink>
              </div>
            )}
          </div>
        )}
        <div className="settings-item settings-item--block" role={active ? 'group' : undefined} aria-label={active ? 'Confirm' : undefined}>
          {active ? (
            <>
              <p className="settings-item-panel__text">{CONFIRM[active](confirmedMoney(confirming.amount_micro, currency), confirming.destination)}</p>
              <div className="settings-actions">
                <button type="button" className="settings__btn settings__btn--sm" onClick={confirm}>
                  {CONFIRM_LABEL[active]}
                </button>
                <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={() => setConfirming(null)}>
                  Cancel
                </button>
              </div>
            </>
          ) : (
            <>
              {status && <p className="settings-item-panel__text">{status}</p>}
              <div className="settings-actions">
                {!payoutsUnavailable && <button
                  type="button"
                  className="settings__btn settings__btn--sm"
                  disabled={checking ? Boolean(busy) || !earnings.withdraw_available : !pairing || !allowed.withdraw}
                  aria-busy={busy === 'withdraw' || busy === 'check'}
                  onClick={() => (checking ? onCheck() : ask('withdraw'))}
                >
                  {busy === 'check' ? 'Checking…' : busy === 'withdraw' ? 'Working…'
                    : checking ? 'Check withdrawal' : 'Withdraw to Stripe'}
                </button>}
                <button
                  type="button"
                  className="settings__btn settings__btn--outline settings__btn--sm"
                  disabled={!pairing || !allowed.convert}
                  aria-busy={busy === 'convert'}
                  onClick={() => ask('convert')}
                >
                  {busy === 'convert' ? 'Working…' : 'Keep as credits'}
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </section>
  )
}
