/**
 * Model credit on the Möbius models page: what is left for Möbius models, and
 * adding to it from the owner's Möbius credits.
 *
 * `credits` is null while credits can't pay for models here; otherwise
 * `{ balance, terms, funding, onUse, onOpen }`, `funding` and `onUse` being
 * useWallet's last move and the way to make one. When there is nothing to use
 * (no credits, a debt, a dispute) Add says why and leads to the Credits page.
 */
import { useEffect, useRef, useState } from 'react'
import { Sparkle } from '@openai/apps-sdk-ui/components/Icon'
import { creditsMoney } from '../../lib/creditsMoney.js'
import { fundingBlock, fundingChoices, microMoney, modelRate } from '../../lib/creditsWallet.js'
import { canBuyCredits } from '../../lib/nativePurchases.js'
import { formatCredit } from '../../lib/mobiusAccount.js'
import { AmountChoices } from './WalletSection.jsx'

const PANEL = 'mobius-model-credit-add'

export default function ModelCredit({ units, credits = null }) {
  const [adding, setAdding] = useState(false)
  const addButton = useRef(null)
  const funding = credits?.funding
  // A finished move closes its amounts again.
  useEffect(() => { if (funding?.text) setAdding(false) }, [funding?.text])
  const empty = units <= 0
  const close = () => { setAdding(false); addButton.current?.focus() }

  return (
    <>
      <div className="settings-item">
        <span className="settings-item__icon"><Sparkle width={18} height={18} aria-hidden="true" /></span>
        <span className="settings-item__body">
          <span className="settings-item__title">Model credit</span>
          <span className="settings-item__sub settings-item__sub--wrap">
            {credits ? `${formatCredit(units)} available`
              : empty ? 'Your credit has run out. Ask your Möbius provider to add more.'
                : 'Available for Möbius models in chats and agents.'}
          </span>
        </span>
        <span className="settings-item__trail">
          {!credits ? (empty
            ? <span className="settings-badge settings-badge--warning">No credit</span>
            : <span className="settings-item__value mobius-account__credit">{formatCredit(units)}</span>
          ) : funding?.unsure ? (
            <button type="button" className="settings__btn settings__btn--outline settings__btn--sm"
              disabled={funding.busy} aria-busy={funding.busy} onClick={() => credits.onUse()}>
              {funding.busy ? 'Checking…' : 'Check again'}
            </button>
          ) : (
            <button ref={addButton} type="button" className="settings__btn settings__btn--outline settings__btn--sm"
              aria-label="Add model credit" aria-expanded={adding} aria-controls={adding ? PANEL : undefined}
              onClick={() => setAdding(open => !open)}>
              Add
            </button>
          )}
        </span>
      </div>
      {credits && adding && !funding?.unsure && <AddModelCredit key={credits.terms.pairing} credits={credits} onCancel={close} />}
      {!funding?.busy && ((funding?.text && !adding) || funding?.refusal) && (
        <div className="settings-item-panel">
          <p className={`settings-item-panel__text mobius-account__outcome${funding.refusal ? ' settings-message--error' : ''}`}
            role={funding.refusal ? 'alert' : 'status'}>{funding.refusal || funding.text}</p>
        </div>
      )}
    </>
  )
}

/** How much of the owner's credits to use, and what that gives. */
export function AddModelCredit({ credits, onCancel, forSale = canBuyCredits() }) {
  const { balance, terms, funding, onUse, onOpen } = credits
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
  const busy = Boolean(funding?.busy)
  const submit = event => {
    event.preventDefault()
    if (!busy) onUse({ amountMicro: chosen.micro })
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
