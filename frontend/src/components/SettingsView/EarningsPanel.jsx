/**
 * Earnings on the Möbius account page: what other people's paid runs of this
 * owner's apps brought in, and getting it out.
 *
 * Presentational, like WalletSection: figures and the reasons a button is off
 * come from the credits service as it worded them, and `useWallet` runs every
 * action. Moving money asks once more first. The payout account itself is
 * connected, changed or disconnected only on the credits service's own
 * signed-in page (`payoutsUrl`, opened in a new tab), so a key in this Möbius
 * can never send the owner's earnings elsewhere.
 */

import { useEffect, useState } from 'react'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import { earningsMoney, sentence } from '../../lib/creditsWallet.js'

const CONFIRM = {
  withdraw: amount => `Send ${amount} to your Stripe account? Stripe then pays it out to your bank on your schedule.`,
  convert: amount => `Turn ${amount} of earnings into credits you can spend? This cannot be turned back into money.`,
}

const CONFIRM_LABEL = { withdraw: 'Send to Stripe', convert: 'Keep as credits' }

/** A button-styled link to the payouts page on mobius.you, in a new tab. */
function PayoutsLink({ url, outline = false, onOpen, children }) {
  const className = `settings__btn settings__btn--sm${outline ? ' settings__btn--outline' : ''}`
  if (!url) return <button type="button" className={className} disabled>{children}</button>
  return (
    <a className={className} href={url} target="_blank" rel="noopener noreferrer" onClick={onOpen}>
      {children}
    </a>
  )
}

/**
 * Which money moves the service allows right now. A confirmation is shown and
 * acted on only while its move is still allowed: a refreshed wallet (a new
 * country, a withdrawal in progress) can take it away while it is open.
 */
export function allowedActions(earnings, busy = '') {
  const idle = !busy
  return {
    withdraw: idle && earnings.payouts_available !== false && Boolean(earnings.withdraw_available),
    convert: idle && Boolean(earnings.convert_available),
  }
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
  earnings, currency, busy = '', notice = null, refusal = null,
  payoutsUrl = '', onOpenPayouts = () => {}, onWithdraw = () => {}, onKeep = () => {},
}) {
  const [confirming, setConfirming] = useState('')
  const [stripeOpen, setStripeOpen] = useState(false)
  const payoutsComing = earnings.payouts_available === false
  const amount = earningsMoney(earnings.withdrawable, currency)
  // Keeping takes everything cleared; a withdrawal sends whole cents only.
  const keepable = Number.isFinite(earnings.keepable_micro)
    ? earningsMoney(earnings.keepable_micro / 1_000_000, currency)
    : amount
  const run = { withdraw: onWithdraw, convert: onKeep }
  const allowed = allowedActions(earnings, busy)
  const active = allowed[confirming] ? confirming : ''
  const stale = Boolean(confirming) && !active
  useEffect(() => {
    if (stale) setConfirming('')
  }, [stale])
  const confirm = () => {
    const action = active
    setConfirming('')
    if (action) run[action]()
  }
  const holdDays = Number(earnings.hold_days) || 0
  const stripeBadge = earnings.stripe_unavailable
    ? <span className="settings-badge settings-badge--warning">Unavailable</span>
    : earnings.transfers_active
      ? <span className="settings-badge settings-badge--success">Connected</span>
      : <span className="settings-badge settings-badge--warning">Checking</span>

  // Why nothing can move right now, in the service's own words.
  let status = null
  if (earnings.withdrawal_unresolved) {
    status = 'A withdrawal is still being confirmed with Stripe. Checking again is safe: it can never send the money twice.'
  } else if (!earnings.convert_available) {
    status = 'Nothing has cleared the hold yet, so there is nothing to withdraw or keep.'
  } else if (!payoutsComing && !earnings.withdraw_available && earnings.withdraw_unavailable_reason) {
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
              ? ` Each payment is held for ${holdDays} days in case a card payment is disputed, then it is ready to withdraw.`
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
          <span className="settings-item__body"><span className="settings-item__title">Ready to withdraw</span></span>
          <span className="settings-item__value">{amount}</span>
        </div>
        {payoutsComing ? (
          <div className="settings-item">
            <span className="settings-item__body">
              <span className="settings-item__title">Payouts</span>
              <span className="settings-item__sub settings-item__sub--wrap">
                {`Payouts to ${countryName(earnings.country)} are coming — your earnings are safe; you can keep them as credits now.`}
              </span>
            </span>
            <span className="settings-item__trail">
              <PayoutsLink url={payoutsUrl} outline onOpen={onOpenPayouts}>Change country</PayoutsLink>
            </span>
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
                Connect your Stripe account on mobius.you, where you are signed in. Withdrawals then go straight into it.
              </span>
            </span>
            <span className="settings-item__trail">
              <PayoutsLink url={payoutsUrl} onOpen={onOpenPayouts}>Connect with Stripe</PayoutsLink>
            </span>
          </div>
        )}
        {!payoutsComing && earnings.connected && stripeOpen && (
          <div className="settings-item-panel" id="credits-earnings-stripe">
            <p className="settings-item-panel__text">Withdrawals go to this Stripe account, and Stripe pays them out to your bank on your schedule. Change or disconnect it on mobius.you.</p>
            <div className="settings-actions">
              <PayoutsLink url={payoutsUrl} outline onOpen={onOpenPayouts}>Manage on mobius.you</PayoutsLink>
            </div>
          </div>
        )}
        <div className="settings-item settings-item--block" role={active ? 'group' : undefined} aria-label={active ? 'Confirm' : undefined}>
          {active ? (
            <>
              <p className="settings-item-panel__text">{CONFIRM[active](active === 'convert' ? keepable : amount)}</p>
              <div className="settings-actions">
                <button type="button" className="settings__btn settings__btn--sm" onClick={confirm}>
                  {CONFIRM_LABEL[active]}
                </button>
                <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={() => setConfirming('')}>
                  Cancel
                </button>
              </div>
            </>
          ) : (
            <>
              {status && <p className="settings-item-panel__text">{status}</p>}
              <div className="settings-actions">
                {!payoutsComing && <button
                  type="button"
                  className="settings__btn settings__btn--sm"
                  disabled={Boolean(busy) || !earnings.withdraw_available}
                  aria-busy={busy === 'withdraw'}
                  onClick={() => (earnings.withdrawal_unresolved ? onWithdraw() : setConfirming('withdraw'))}
                >
                  {busy === 'withdraw' ? 'Working…'
                    : earnings.withdrawal_unresolved ? 'Check withdrawal' : 'Withdraw to Stripe'}
                </button>}
                <button
                  type="button"
                  className="settings__btn settings__btn--outline settings__btn--sm"
                  disabled={Boolean(busy) || !earnings.convert_available}
                  aria-busy={busy === 'convert'}
                  onClick={() => setConfirming('convert')}
                >
                  {busy === 'convert' ? 'Working…' : 'Keep as credits'}
                </button>
              </div>
            </>
          )}
        </div>
      </div>
      {notice && <p className="settings-message" role="status">{notice}</p>}
      {refusal && <p className="settings-message settings-message--error" role="alert">{refusal}</p>}
    </section>
  )
}
