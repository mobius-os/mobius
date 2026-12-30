/**
 * The owner's credits on the Credits page: one balance (lib/creditBalance.js)
 * for Möbius models and for apps that charge. Buying opens under it, where
 * credits are sold (`canBuyCredits`); the history lives in ActivityWindow, last
 * on the page.
 *
 * Earnings, and the bank account they are withdrawn to, follow the wallet
 * in `EarningsPanel`.
 */
import { useEffect, useRef, useState } from 'react'
import { ArrowBottomLeftSm, ArrowTopRightSm } from '@openai/apps-sdk-ui/components/Icon'
import { creditsText, money } from '../../lib/creditsMoney.js'
import { creditBalance, freeCreditsNote, unusableCreditsNote } from '../../lib/creditBalance.js'
import { activityAmount, activityLabel, canReconnect } from '../../lib/creditsWallet.js'
import { canBuyCredits } from '../../lib/nativePurchases.js'
import EarningsPanel from './EarningsPanel.jsx'
import './WalletSection.css'

// The service counts a dollar as a million micro units.
const MICRO_PER_CENT = 10_000

// Asked only when Stripe's own page does not ask it (`waiver_required`).
const WAIVER = 'I want my credits now, and understand I lose the right to cancel any I use.'

/* What credits pay for. Only a gateway that takes them for models sends `credits`. */
const creditsUse = models => (models && !models.loading ? 'For Möbius models and apps that charge per use.' : 'For apps that charge per use.')

export default function WalletSection({
  summary, credits = null, terms, busy = false, updating = false, notice = null, refusal = null,
  onBuy = () => {}, onReconnect = () => {}, earnings = {}, forSale = canBuyCredits(),
}) {
  const [buying, setBuying] = useState(false)
  const addButton = useRef(null)
  // A finished purchase closes the amounts again.
  useEffect(() => { if (notice === 'paid') setBuying(false) }, [notice])
  const balance = summary?.balance
  const total = creditBalance(summary, credits)
  const loading = updating || Boolean(total ? total.freeLoading : credits?.loading)
  const owed = balance?.owed_micro > 0
  const held = balance?.held_micro > 0
  const canBuy = forSale && Boolean(balance && terms?.amounts_cents?.length)
  const notices = {
    checking: 'Checking your payment…',
    paid: 'Payment received. Your credits are in.',
    late: "Stripe has not confirmed that payment yet. If you paid, your credits appear within a minute or two — please don't buy again.",
    paused: 'Payment checking has stopped for now. If you paid, return to Settings to refresh your balance before buying again.',
  }

  return (
    <>
      <section className="settings-group" aria-labelledby="settings-credits-title">
        <div className="settings-group__head">
          <div className="settings-group__heading">
            <h2 className="settings-group__title" id="settings-credits-title">Balance</h2>
            <p className="settings-group__desc">{creditsUse(summary?.payouts_url ? credits : null)}</p>
          </div>
        </div>
        <div className="settings-list">
          <div className="settings-item">
            <span className="settings-item__body">
              <span className="settings-item__title settings-item__title--wrap">
                {total ? `${creditsText(total.micro)} available` : 'Balance unavailable'}
              </span>
              <span className="settings-item__sub settings-item__sub--wrap">
                {loading ? 'Updating…' : total
                  ? [
                    freeCreditsNote(total),
                    unusableCreditsNote(total),
                    // Named only when it is not Möbius's own service.
                    !summary.payouts_url && `Kept by ${summary.service_host}.`,
                    'Credits you buy never expire.',
                  ].filter(Boolean).join(' ')
                  : summary?.error?.message
                    ? `Your balance could not be read just now: ${summary.error.message}`
                    : 'Your balance could not be read just now. Try again in a moment.'}
              </span>
            </span>
            <span className="settings-item__trail">
              {canBuy && (
                <button
                  ref={addButton}
                  type="button"
                  className="settings__btn settings__btn--outline settings__btn--sm"
                  aria-expanded={buying}
                  aria-controls={buying ? 'settings-credits-buy' : undefined}
                  onClick={() => setBuying(open => !open)}
                >
                  Add credits
                </button>
              )}
            </span>
          </div>
          {owed && (
            <WalletBlock badge="Owed" title={`You owe ${creditsText(balance.owed_micro)}`}>
              A card payment was refunded or disputed after its credits were used. The next
              credits you buy or earnings you keep pay this first. While you owe, you can’t
              pay creators with credits.
            </WalletBlock>
          )}
          {(held || (balance?.restriction && !owed)) && (
            <WalletBlock badge="On hold"
              title={held ? `${creditsText(balance.held_micro)} on hold` : 'A card payment is disputed'}>
              {held && 'One of your card payments is being disputed. These credits come back if the dispute goes your way. '}
              Until it’s settled you can’t spend credits you bought or withdraw.
            </WalletBlock>
          )}
          {!balance && canReconnect(summary) && (
            <div className="settings-item settings-item--block">
              <div className="settings-actions">
                <ConnectButton busy={busy} label="Reconnect credits" onClick={onReconnect} />
              </div>
            </div>
          )}
          {canBuy && buying ? (
            // A choice or waiver for one service never carries over to another.
            <WalletBuyForm key={terms.pairing} terms={terms} owed={owed ? creditsText(balance.owed_micro) : ''} busy={busy} onBuy={onBuy} onCancel={() => { setBuying(false); addButton.current?.focus() }} />
          ) : null}
        </div>
        {notices[notice] && <p className="settings-message" role="status">{notices[notice]}</p>}
        {refusal && <p className="settings-message settings-message--error" role="alert">{refusal}</p>}
      </section>
      {summary?.earnings ? (
        <EarningsPanel
          earnings={summary.earnings}
          currency={balance?.currency || summary.activityCurrency || terms?.currency}
          {...earnings}
        />
      ) : null}
    </>
  )
}

/** Money that stops the wallet from paying or withdrawing, and why. */
function WalletBlock({ badge, title, children }) {
  return (
    <div className="settings-item">
      <span className="settings-item__body">
        <span className="settings-item__title settings-item__title--wrap">{title}</span>
        <span className="settings-item__sub settings-item__sub--wrap">{children}</span>
      </span>
      <span className="settings-item__trail">
        <span className="settings-badge settings-badge--warning">{badge}</span>
      </span>
    </div>
  )
}

/** One line of wallet activity: which way the money went, what, when, how much. */
export function ActivityRow({ entry, when, currency }) {
  const { text, way } = activityAmount(entry, currency)
  const out = way !== 'in'
  const Arrow = out ? ArrowTopRightSm : ArrowBottomLeftSm
  return (
    <li className="settings-item">
      <span className={`settings-item__icon settings-item__icon--round wallet-activity__icon${out ? '' : ' wallet-activity__icon--in'}`} aria-hidden="true">
        <Arrow width={16} height={16} />
      </span>
      <span className="settings-item__body">
        <span className="settings-item__title">{activityLabel(entry)}</span>
        <span className="settings-item__sub">{when}</span>
      </span>
      <span className={`wallet-activity__amount${out ? '' : ' wallet-activity__amount--in'}`}>
        {way && <span className="wallet-activity__sr">{out ? 'Spent ' : 'Added '}</span>}
        {text}
      </span>
    </li>
  )
}

/** Credits for a Möbius launched from mobius.you that is not connected yet. */
export function WalletConnect({ credits = null, busy = false, refusal = null, onConnect = () => {}, forSale = canBuyCredits() }) {
  const total = creditBalance(null, credits)
  return (
    <section className="settings-group" aria-labelledby="settings-credits-title">
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id="settings-credits-title">Balance</h2>
          <p className="settings-group__desc">{creditsUse(credits)}</p>
        </div>
      </div>
      <div className="settings-list">
        <div className="settings-item">
          <span className="settings-item__body">
            <span className="settings-item__title">{total?.micro > 0 ? `${creditsText(total.micro)} available` : 'Not connected'}</span>
            <span className="settings-item__sub settings-item__sub--wrap">
              {freeCreditsNote(total)} Connect this Möbius to your mobius.you credits to {forSale && 'buy credits and '}use
              apps that charge per use.
            </span>
          </span>
          <span className="settings-item__trail">
            <ConnectButton busy={busy} label="Connect credits" onClick={onConnect} />
          </span>
        </div>
      </div>
      {refusal && <p className="settings-message settings-message--error" role="alert">{refusal}</p>}
    </section>
  )
}

function ConnectButton({ busy, label, onClick }) {
  return (
    <button type="button" className="settings__btn settings__btn--sm" disabled={busy} aria-busy={busy} onClick={onClick}>
      {busy ? 'Connecting…' : label}
    </button>
  )
}

export function WalletBuyForm({ terms, owed = '', busy, onBuy, onCancel }) {
  const amounts = terms.amounts_cents
  const [cents, setCents] = useState(amounts[0])
  const [waiver, setWaiver] = useState(false)
  const chosen = amounts.includes(cents) ? cents : amounts[0]

  const submit = event => {
    event.preventDefault()
    onBuy({ amountCents: chosen, waiverAccepted: waiver })
  }

  return (
    <form className="settings-item-panel" id="settings-credits-buy" onSubmit={submit}>
      <div className="settings-actions credits__amounts-row" role="radiogroup" aria-label="Amount">
        {amounts.map(value => (
          <button
            key={value}
            type="button"
            role="radio"
            aria-checked={value === chosen}
            className={`settings__btn settings__btn--outline settings__btn--sm credits__amount-choice${value === chosen ? ' credits__amount-choice--on' : ''}`}
            onClick={() => setCents(value)}
          >
            {money(value, terms.currency)}
          </button>
        ))}
      </div>
      <p className="settings-item-panel__text">
        {creditsText(chosen * MICRO_PER_CENT)} for {money(chosen, terms.currency)}, paid securely through Stripe
        {terms.stripe_mode === 'test' ? ' (test mode — no real money moves)' : ''}.
        {owed && ` What you owe (${owed}) is taken from it first.`}
      </p>
      {terms.waiver_required && (
        <label className="credits__waiver settings-item-panel__text">
          <input
            name="waiver"
            type="checkbox"
            checked={waiver}
            onChange={event => setWaiver(event.target.checked)}
          />
          <span>{WAIVER}</span>
        </label>
      )}
      <div className="settings-actions">
        <button type="submit" className="settings__btn settings__btn--sm" disabled={busy} aria-busy={busy}>
          {busy ? 'Finish in the Stripe window…' : `Buy ${creditsText(chosen * MICRO_PER_CENT)}`}
        </button>
        {!busy && (
          <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={onCancel}>
            Cancel
          </button>
        )}
      </div>
    </form>
  )
}
