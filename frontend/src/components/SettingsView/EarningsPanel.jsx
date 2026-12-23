/**
 * Earnings on the Möbius account page: what other people's paid runs of this
 * owner's apps brought in, and getting it out.
 *
 * Presentational, like WalletSection: figures and the reasons a button is off
 * come from the credits service as it worded them, and `useWallet` runs every
 * action. A withdrawal takes two steps, because Stripe's fee comes out of it:
 * the service quotes an amount (reserving it), and only confirming that exact
 * quote sends it. An open quote is part of the wallet, so it is still here
 * after leaving the page. What the owner is asked holds only for the bank
 * details, amount and pairing it showed. The payout details themselves are set
 * up, changed or removed only on the credits service's side: on mobius.you
 * (`payoutsUrl`, opened in a new tab) when the paired service is Möbius's own
 * site, so a key in this Möbius can never send the owner's earnings elsewhere.
 */

import { useEffect, useState } from 'react'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import { creditsMoney, money } from '../../lib/creditsMoney.js'
import { amountMoney, earningsMoney, receivedMoney, sentence, typedMinor, withdrawalLabel } from '../../lib/creditsWallet.js'

const MICRO_PER_MINOR = 10_000
const SHOWN_WITHDRAWALS = 3

// A conversion can include fractions of a cent. Show exactly what will be
// kept, even when the ordinary earnings display rounds to the nearest cent.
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
 * Which money moves the service allows right now. A withdrawal still open
 * (quoted, being sent, or held) allows no new one.
 */
export function allowedActions(earnings, busy = '') {
  const available = amount => !busy && Number.isSafeInteger(amount) && amount > 0
  return {
    withdraw: available(earnings.withdrawable_micro)
      && typeof earnings.destination_ref === 'string' && Boolean(earnings.destination_ref.trim())
      && Boolean(earnings.recipient?.ready) && earnings.payouts_available !== false
      && Boolean(earnings.withdraw_available) && !earnings.withdrawal_unresolved && !earnings.quote,
    convert: available(earnings.keepable_micro) && Boolean(earnings.convert_available),
  }
}

/**
 * What an open question for `action` was about, from the wallet as it is read
 * now: the bank details and pairing of a withdrawal, whose amount is typed
 * and checked as it stands; the exact amount of a conversion.
 */
export function confirmationTerms(action, earnings, pairing) {
  return action === 'withdraw'
    ? { action, pairing, destination_ref: earnings.destination_ref }
    : { action, pairing, amount_micro: earnings.keepable_micro }
}

/**
 * Whether an open question may still be shown and acted on: its move is
 * still allowed and a refreshed wallet shows exactly what it showed.
 */
export function confirmationHolds(confirmation, earnings, pairing, busy = '') {
  if (!pairing || !confirmation || !allowedActions(earnings, busy)[confirmation.action]) return false
  const now = confirmationTerms(confirmation.action, earnings, pairing)
  return Object.keys(now).every(field => now[field] === confirmation[field])
}

/** The typed amount as `{ minor }`, or `{ problem }` saying why it cannot be withdrawn. */
export function checkAmount(text, earnings, currency) {
  const minor = typedMinor(text)
  const most = Math.floor(earnings.withdrawable_micro / MICRO_PER_MINOR)
  const least = earnings.minimum_withdrawal_minor || 1
  if (minor === null) return { problem: 'Enter an amount, such as 150 or 150.50.' }
  if (minor > most) return { problem: `You have ${money(most, currency)} ready to withdraw.` }
  if (minor < least) return { problem: `The smallest withdrawal is ${money(least, currency)}.` }
  return { minor }
}

function countryName(code) {
  try {
    return new Intl.DisplayNames(['en'], { type: 'region' }).of(code) || code
  } catch {
    return code
  }
}

function payoutStatus(earnings) {
  const { country, currency, ready } = earnings.recipient
  const bank = `your bank account in ${countryName(country)}${currency ? ` (${currency.toUpperCase()})` : ''}`
  if (earnings.stripe_unavailable) {
    return 'Your payout details could not be checked with Stripe just now. Your earnings above are unaffected.'
  }
  return ready
    ? `Withdrawals go to ${bank}.`
    : `Not ready yet: Stripe is still checking ${bank}, or its form isn’t finished.`
}

/** One line of what a quote does to the money. */
function QuoteRow({ title, value }) {
  return (
    <div className="settings-item">
      <span className="settings-item__body"><span className="settings-item__title">{title}</span></span>
      <span className="settings-item__value">{value}</span>
    </div>
  )
}

export default function EarningsPanel({
  earnings, currency, pairing = null, busy = '',
  payoutsUrl = '', serviceHost = '',
  onQuote = () => {}, onRetryQuote = () => {}, onConfirm = () => {}, onCancel = () => {}, onCheck = () => {}, onKeep = () => {},
}) {
  const [asking, setAsking] = useState(null)
  const [typed, setTyped] = useState('')
  const [detailsOpen, setDetailsOpen] = useState(false)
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
  const active = confirmationHolds(asking, earnings, pairing, busy) ? asking.action : ''
  const stale = Boolean(asking) && !active
  useEffect(() => {
    if (stale) setAsking(null)
  }, [stale])
  const ask = action => {
    setAsking(confirmationTerms(action, earnings, pairing))
    if (action === 'withdraw') setTyped((earnings.withdrawable_micro / MICRO_PER_MINOR / 100).toFixed(2))
  }
  const entered = active === 'withdraw' ? checkAmount(typed, earnings, currency) : {}
  const submit = event => {
    event.preventDefault()
    if (!active || entered.problem) return
    setAsking(null)
    onQuote({ pairing, amount_minor: entered.minor, destination_ref: asking.destination_ref })
  }
  const keep = () => {
    const terms = active ? asking : null
    setAsking(null)
    if (terms) onKeep(terms)
  }
  const { recipient, quote } = earnings
  const withdrawals = earnings.withdrawals || []
  // A quote whose amounts Stripe has not answered yet still reserves earnings.
  const unread = !quote && withdrawals.find(row => row.status === 'quoted')
  // Without it a quote is incomplete: what Stripe sends, in the currency of the
  // earnings, is not what the bank gets, so there is nothing to agree to.
  const received = receivedMoney(quote?.receive?.amount_minor, quote?.receive?.currency)
  const checking = Boolean(earnings.withdrawal_unresolved)
  // What a refund or lost dispute left owing; it comes out of earnings first.
  const owed = earnings.owed_micro > 0 ? creditsMoney(earnings.owed, currency) : ''
  const holdDays = Number(earnings.hold_days) || 0
  const badge = earnings.stripe_unavailable
    ? <span className="settings-badge settings-badge--warning">Unavailable</span>
    : recipient?.ready
      ? <span className="settings-badge settings-badge--success">Ready</span>
      : <span className="settings-badge settings-badge--warning">Checking</span>

  // Why nothing can move right now, in the service's own words.
  let status = null
  if (checking) {
    status = `Withdrawing: ${sentence(earnings.withdraw_unavailable_reason
      || 'a withdrawal is still open, so nothing more can be withdrawn until it is settled')}`
  } else if (!busy && !payoutsUnavailable && earnings.withdraw_available && !allowed.withdraw) {
    status = 'Your credits service could not provide the details needed for a withdrawal.'
  } else if (!earnings.convert_available) {
    status = owed
      ? `Nothing has cleared the hold yet. When it does, the ${owed} you owe comes out first.`
      : 'Nothing has cleared the hold yet, so there is nothing to withdraw or keep.'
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
        {owed && (
          <div className="settings-item">
            <span className="settings-item__body">
              <span className="settings-item__title">You owe</span>
              <span className="settings-item__sub settings-item__sub--wrap">
                A card payment was refunded or disputed. This comes out of your earnings as they clear, never out of your bank.
              </span>
            </span>
            <span className="settings-item__value">{`−${owed}`}</span>
          </div>
        )}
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
        ) : recipient ? (
          <button type="button" className="settings-item" aria-expanded={detailsOpen} aria-controls="credits-earnings-payouts" onClick={() => setDetailsOpen(open => !open)}>
            <span className="settings-item__body">
              <span className="settings-item__title">Payouts</span>
              <span className="settings-item__sub settings-item__sub--wrap">{payoutStatus(earnings)}</span>
            </span>
            <span className="settings-item__trail">
              {badge}
              <ChevronDown className="settings-item__chevron" width={16} height={16} aria-hidden="true" />
            </span>
          </button>
        ) : (
          <div className="settings-item">
            <span className="settings-item__body">
              <span className="settings-item__title">Payouts</span>
              <span className="settings-item__sub settings-item__sub--wrap">
                {payoutsUrl
                  ? 'Tell Stripe which bank account to pay on mobius.you, where you are signed in. You don’t need a Stripe account.'
                  : `Set up your payout details with ${elsewhere}.`}
              </span>
            </span>
            {payoutsUrl && (
              <span className="settings-item__trail">
                <PayoutsLink url={payoutsUrl}>Set up payouts</PayoutsLink>
              </span>
            )}
          </div>
        )}
        {!payoutsUnavailable && recipient && detailsOpen && (
          <div className="settings-item-panel" id="credits-earnings-payouts">
            <p className="settings-item-panel__text">
              {`Stripe keeps your bank details and sends your withdrawals there. ${recipient.ready ? 'Change or remove them' : 'Finish or change them'} ${payoutsUrl ? 'on mobius.you' : `with ${elsewhere}`}.`}
            </p>
            {payoutsUrl && (
              <div className="settings-actions">
                <PayoutsLink url={payoutsUrl} outline>Manage on mobius.you</PayoutsLink>
              </div>
            )}
          </div>
        )}
        {quote && (
          <>
            <QuoteRow title="From your earnings" value={amountMoney(quote.send_minor + quote.fee_minor, currency)} />
            <QuoteRow title="Stripe’s fee" value={`−${amountMoney(quote.fee_minor, currency)}`} />
            <QuoteRow title="Your bank receives" value={received || 'Unknown'} />
          </>
        )}
        {quote || unread ? (
          <div className="settings-item settings-item--block" role="group" aria-label="Confirm withdrawal">
            <p className="settings-item-panel__text">
              {quote && !received
                ? 'This money is set aside, but Stripe hasn’t said what your bank would receive, so it can’t be confirmed. Nothing was sent. Cancel to put it back in your earnings.'
                : quote
                ? `Nothing is sent until you confirm. This money is set aside for 30 minutes, then goes back to your earnings. If the exchange rate changes first, you’ll see the new amounts to check.${
                  quote.fee_minor > 0 ? ` If your bank sends the money back later, Stripe keeps its ${amountMoney(quote.fee_minor, currency)} fee and the rest returns to your earnings.` : ''}`
                : 'This money is set aside, but Stripe’s fee could not be loaded. Nothing was sent. Try again, or cancel to put it back in your earnings.'}
            </p>
            <div className="settings-actions">
              {quote ? received && (
                <button type="button" className="settings__btn settings__btn--sm" disabled={!pairing || Boolean(busy)} aria-busy={busy === 'confirm'}
                  onClick={() => onConfirm({ pairing, payout_id: quote.payout_id, quote_version: quote.quote_version })}>
                  {busy === 'confirm' ? 'Sending…' : 'Confirm withdrawal'}
                </button>
              ) : (
                <button type="button" className="settings__btn settings__btn--sm" disabled={!pairing || Boolean(busy)} aria-busy={busy === 'requote'}
                  onClick={() => onRetryQuote({ pairing, payout_id: unread.id })}>
                  {busy === 'requote' ? 'Loading…' : 'Try again'}
                </button>
              )}
              <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" disabled={!pairing || Boolean(busy)} aria-busy={busy === 'cancel'}
                onClick={() => onCancel({ pairing, payout_id: quote ? quote.payout_id : unread.id })}>
                {busy === 'cancel' ? 'Cancelling…' : 'Cancel'}
              </button>
            </div>
          </div>
        ) : active === 'withdraw' ? (
          <form className="settings-item settings-item--block" aria-label="Withdraw" onSubmit={submit}>
            <div className="settings-field">
              <label className="settings-field__label" htmlFor="credits-withdraw-amount">
                {`Amount to withdraw${currency ? ` (${currency.toUpperCase()})` : ''}`}
              </label>
              <input id="credits-withdraw-amount" className="settings-input" type="text" inputMode="decimal" autoComplete="off"
                value={typed} aria-invalid={Boolean(entered.problem)} aria-describedby="credits-withdraw-hint"
                onChange={event => setTyped(event.target.value)} />
              <p className={`settings-field__hint${entered.problem ? ' settings-field__hint--error' : ''}`} id="credits-withdraw-hint">
                {entered.problem || 'Stripe’s fee comes out of this. You’ll see the fee and what reaches your bank before anything is sent.'}
              </p>
            </div>
            <div className="settings-actions">
              <button type="submit" className="settings__btn settings__btn--sm" disabled={Boolean(entered.problem)}>See the fee</button>
              <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={() => setAsking(null)}>
                Cancel
              </button>
            </div>
          </form>
        ) : active === 'convert' ? (
          <div className="settings-item settings-item--block" role="group" aria-label="Confirm">
            <p className="settings-item-panel__text">
              {`Turn ${confirmedMoney(asking.amount_micro, currency)} of earnings into credits? ${owed ? `The ${owed} you owe comes out first, and the rest is added to`
                // A service that doesn't say what is owed still collects it.
                : earnings.owed_micro === 0 ? 'They are added to'
                : 'Any credits you owe are paid from it first, and the rest is added to'} what you can spend. This cannot be turned back into money.`}
            </p>
            <div className="settings-actions">
              <button type="button" className="settings__btn settings__btn--sm" onClick={keep}>Keep as credits</button>
              <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={() => setAsking(null)}>
                Cancel
              </button>
            </div>
          </div>
        ) : (
          <div className="settings-item settings-item--block">
            {status && <p className="settings-item-panel__text">{status}</p>}
            <div className="settings-actions">
              {!payoutsUnavailable && <button
                type="button"
                className="settings__btn settings__btn--sm"
                disabled={checking ? Boolean(busy) : !pairing || !allowed.withdraw}
                aria-busy={busy === 'quote' || busy === 'check'}
                onClick={() => (checking ? onCheck() : ask('withdraw'))}
              >
                {busy === 'check' ? 'Checking…' : busy === 'quote' ? 'Loading the fee…'
                  : checking ? 'Check withdrawal' : 'Withdraw'}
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
          </div>
        )}
        {withdrawals.filter(row => row.status !== 'quoted').slice(0, SHOWN_WITHDRAWALS).map((row, index) => (
          <div className="settings-item" key={row.id}>
            <span className="settings-item__body">
              <span className="settings-item__title">{`Withdrawal · ${withdrawalLabel(row.status)}`}</span>
              <span className="settings-item__sub settings-item__sub--wrap">
                {[new Date(row.created_at).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }),
                  ['pending', 'sent'].includes(row.status)
                    && receivedMoney(row.receive_amount_minor, row.receive_currency),
                  // Stripe keeps its fee of money that left and came back.
                  row.status === 'returned' && Number.isSafeInteger(row.amount_minor)
                    && `${amountMoney(row.amount_minor - (row.fee_minor || 0), currency)} back in your earnings`].filter(Boolean).join(' · ')}
              </span>
              {row.bank_details_reason && (
                <span className="settings-item__sub settings-item__sub--wrap">
                  {row.bank_details_reason}{index === 0 && ' Change your bank details before you withdraw again.'}
                </span>
              )}
            </span>
            <span className="settings-item__value">{amountMoney(row.amount_minor, currency)}</span>
          </div>
        ))}
      </div>
    </section>
  )
}
