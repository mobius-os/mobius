/**
 * Model credit on the Möbius models page: what is left for Möbius models, and
 * adding to it from the owner's Möbius credits.
 *
 * `credits` is null while credits can't pay for models here; otherwise
 * `{ balance, terms, onOpen }`. When there is nothing to use (no credits, a
 * debt, a dispute) Add says why and leads to the Credits page. `funding` and
 * `onUse` are useWallet's last move and the way to make or check one; what came
 * of it is said even without `credits`. `units` is null when it can't be read.
 */
import { useEffect, useRef, useState } from 'react'
import { Sparkle } from '@openai/apps-sdk-ui/components/Icon'
import { creditsMoney } from '../../lib/creditsMoney.js'
import { fundingBlock, fundingChoices, microMoney, modelRate } from '../../lib/creditsWallet.js'
import { canBuyCredits } from '../../lib/nativePurchases.js'
import { formatCredit } from '../../lib/mobiusAccount.js'
import { AmountChoices } from './WalletSection.jsx'

const PANEL = 'mobius-model-credit-add'

export default function ModelCredit({ units = null, credits = null, funding = null, onUse = () => {} }) {
  const [adding, setAdding] = useState(false)
  const action = useRef(null)
  const busy = Boolean(funding?.busy)
  const wasBusy = useRef(busy)
  // A finished move closes its amounts. The pressed button went with them or
  // was off meanwhile, so keyboard focus moves to what can be done next.
  useEffect(() => {
    if (wasBusy.current && !busy) {
      if (funding?.text) setAdding(false)
      const at = document.activeElement
      if (!at || at === document.body || (funding?.text && document.getElementById(PANEL)?.contains(at))) action.current?.focus()
    }
    wasBusy.current = busy
  }, [busy, funding?.text])
  const empty = units !== null && units <= 0
  // To be checked, or under way when the wallet could no longer be read.
  const unsettled = Boolean(funding?.unsure || (busy && !credits))
  const close = () => { setAdding(false); action.current?.focus() }

  return (
    <>
      <div className="settings-item">
        <span className="settings-item__icon"><Sparkle width={18} height={18} aria-hidden="true" /></span>
        <span className="settings-item__body">
          <span className="settings-item__title">Model credit</span>
          <span className="settings-item__sub settings-item__sub--wrap">
            {units === null ? 'What is left could not be read just now.'
              : credits || unsettled ? `${formatCredit(units)} available`
                : empty ? 'Your credit has run out. Ask your Möbius provider to add more.'
                  : 'Available for Möbius models in chats and agents.'}
          </span>
        </span>
        <span className="settings-item__trail">
          {unsettled ? (
            <button ref={action} type="button" className="settings__btn settings__btn--outline settings__btn--sm"
              disabled={busy} aria-busy={busy} onClick={() => onUse()}>
              {!busy ? 'Check again' : funding.unsure ? 'Checking…' : 'Adding…'}
            </button>
          ) : credits ? (
            <button ref={action} type="button" className="settings__btn settings__btn--outline settings__btn--sm"
              aria-label="Add model credit" aria-expanded={adding} aria-controls={adding ? PANEL : undefined}
              onClick={() => setAdding(open => !open)}>
              Add
            </button>
          ) : empty ? <span className="settings-badge settings-badge--warning">No credit</span>
            : units !== null && <span className="settings-item__value mobius-account__credit">{formatCredit(units)}</span>}
        </span>
      </div>
      {credits && adding && !funding?.unsure && (
        <AddModelCredit key={credits.terms.pairing} credits={credits} busy={busy} onUse={onUse} onCancel={close} />
      )}
      {!busy && ((funding?.text && !adding) || funding?.refusal) && (
        <div className="settings-item-panel">
          <p className={`settings-item-panel__text mobius-account__outcome${funding.refusal ? ' settings-message--error' : ''}`}
            role={funding.refusal ? 'alert' : 'status'}>{funding.refusal || funding.text}</p>
        </div>
      )}
    </>
  )
}

/** How much of the owner's credits to use, and what that gives. */
export function AddModelCredit({ credits, busy = false, onUse, onCancel, forSale = canBuyCredits() }) {
  const { balance, terms, onOpen } = credits
  const [micro, setMicro] = useState(null)
  const blocked = fundingBlock(balance, forSale)
  if (blocked) {
    return (
      <div className="settings-item-panel" id={PANEL}>
        <p className="settings-item-panel__text">{blocked.text}</p>
        <div className="settings-actions">
          <button type="button" className="settings__btn settings__btn--sm" onClick={onOpen}>{blocked.action}</button>
          <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={onCancel}>Cancel</button>
        </div>
      </div>
    )
  }
  const { currency } = balance
  const choices = fundingChoices(balance)
  const chosen = choices.find(choice => choice.micro === micro) || choices[0]
  const submit = event => {
    event.preventDefault()
    if (!busy) onUse({ amountMicro: chosen.micro, rate: terms.model_funding.usd_per_credit })
  }
  return (
    <form className="settings-item-panel" id={PANEL} onSubmit={submit}>
      <p className="settings-item-panel__text">{`You have ${creditsMoney(balance.available, currency)} in credits. How much do you want to use?`}</p>
      <AmountChoices label="Credits to use" choices={choices.map(choice => ({ value: choice.micro, label: choice.label }))}
        chosen={chosen.micro} disabled={busy} onChoose={setMicro} />
      <p className="settings-item-panel__text">
        {`This adds ${formatCredit(Math.floor(chosen.micro * modelRate(terms)))} of model credit. It can’t be turned back into credits.`}
      </p>
      <div className="settings-actions">
        <button type="submit" className="settings__btn settings__btn--sm" disabled={busy} aria-busy={busy}>
          {busy ? 'Adding…' : `Use ${microMoney(chosen.micro, currency)} of credits`}
        </button>
        {!busy && (
          <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={onCancel}>Cancel</button>
        )}
      </div>
    </form>
  )
}
