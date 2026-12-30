/**
 * Buying credits, on its own page opened from the Credits page: a pack, the
 * cancellation waiver and Stripe's checkout, which `useWallet` runs. Settings
 * opens it only where credits are sold (`canBuyCredits`). `onDone` returns to
 * the Credits page: when the owner cancels, once a payment made here lands, or
 * if there is nothing to buy any more (the wallet or its terms went away).
 */
import { useEffect, useState } from 'react'
import CreditCoin from '../ui/CreditCoin.jsx'
import { creditsFigure, creditsText, money } from '../../lib/creditsMoney.js'
import { paymentDisputed } from '../../lib/creditsWallet.js'
import { canBuyCredits } from '../../lib/nativePurchases.js'
import { radioKeys } from './radioKeys.js'
import { creditsUse, WalletNotices } from './WalletSection.jsx'
import './WalletSection.css'

// Asked only when Stripe's own page does not ask it (`waiver_required`).
const WAIVER = 'I want my credits now, and understand I lose the right to cancel any I use.'
// The service counts a dollar as a million micro units.
const MICRO_PER_CENT = 10_000
const MOST_COINS = 4

export default function AddCredits({ wallet, credits = null, onDone, forSale = canBuyCredits() }) {
  const { terms, notice, busy, clearRefusal } = wallet
  const balance = wallet.summary?.balance
  const nothingToBuy = !forSale || !terms?.amounts_cents?.length || !balance
  // A payment that landed before this page opened is old news here; one still
  // at Stripe when it opened is not.
  const [bought, setBought] = useState(Boolean(busy))
  const buy = purchase => { setBought(true); wallet.buy(purchase) }
  const leave = nothingToBuy || (bought && notice === 'paid')
  useEffect(() => { if (leave) onDone() }, [leave, onDone])
  // What stopped a purchase here says nothing on the page it returns to.
  useEffect(() => clearRefusal, [clearRefusal])
  if (nothingToBuy) return null
  return (
    <>
      {/* A choice or waiver for one service never carries over to another. */}
      <CreditPacks key={terms.pairing} terms={terms} use={creditsUse(wallet.summary.payouts_url ? credits : null, terms)} busy={busy} onBuy={buy} onCancel={onDone}
        owed={balance.owed_micro > 0 ? creditsText(balance.owed_micro) : ''} disputed={paymentDisputed(balance)} />
      <WalletNotices notice={notice === 'paid' ? null : notice} refusal={wallet.refusal} />
    </>
  )
}

export function CreditPacks({ terms, use, owed = '', disputed = false, busy, onBuy, onCancel }) {
  const amounts = terms.amounts_cents
  const [cents, setCents] = useState(amounts[0])
  const [waiver, setWaiver] = useState(false)
  const chosen = amounts.includes(cents) ? cents : amounts[0]
  const count = value => creditsFigure(value * MICRO_PER_CENT)

  const submit = event => {
    event.preventDefault()
    onBuy({ amountCents: chosen, waiverAccepted: waiver })
  }

  return (
    <form className="credits-packs" onSubmit={submit}>
      <p className="credits-packs__intro">{`${use && `Use them ${use}. `}They never expire.`}</p>
      <div className="credits-packs__grid" role="radiogroup" aria-label="Credits to buy">
        {amounts.map((value, index) => (
          <button key={value} type="button" role="radio" aria-checked={value === chosen} disabled={busy}
            tabIndex={value === chosen ? 0 : -1} onKeyDown={event => radioKeys(event, amounts, index, setCents)}
            aria-label={`${count(value)} credits for ${money(value, terms.currency)}`}
            className={`credits-pack${value === chosen ? ' credits-pack--on' : ''}`} onClick={() => setCents(value)}>
            <span className="credits-pack__coins">
              {Array.from({ length: Math.min(index + 1, MOST_COINS) }, (_, coin) => <CreditCoin key={coin} size={34} />)}
            </span>
            <span className="credits-pack__count">{count(value)}</span>
            <span className="credits-pack__price">{money(value, terms.currency)}</span>
          </button>
        ))}
      </div>
      {owed && <p className="credits-packs__text">{`The ${owed} you owe come out of it first.`}</p>}
      {disputed && (
        <p className="credits-packs__text credits-packs__text--hold">
          One of your card payments is being disputed. You can’t spend credits you buy now until that’s settled.
        </p>
      )}
      {terms.waiver_required && (
        <label className="credits__waiver credits-packs__text">
          <input
            name="waiver"
            type="checkbox"
            checked={waiver}
            onChange={event => setWaiver(event.target.checked)}
          />
          <span>{WAIVER}</span>
        </label>
      )}
      <button type="submit" className="settings__btn credits__main" disabled={busy} aria-busy={busy}>
        {busy ? 'Finish in the Stripe window…' : `Buy ${count(chosen)} credits for ${money(chosen, terms.currency)}`}
      </button>
      {!busy && <button type="button" className="settings__btn credits__cancel" onClick={onCancel}>Cancel</button>}
      <p className="credits-packs__foot">
        {`${money(100, terms.currency)} = ${creditsText(100 * MICRO_PER_CENT)}. Paid securely through Stripe${terms.stripe_mode === 'test' ? ' (test mode, no real money moves)' : ''}.`}
      </p>
    </form>
  )
}
