/**
 * The owner's credits on the Credits page: one balance (lib/creditBalance.js)
 * for Möbius models and for apps that charge. Add credits opens the page that
 * sells them (`AddCredits`), where credits are sold (`canBuyCredits`); the
 * history lives in ActivityWindow, last on the page.
 *
 * Earnings, and the bank account they are withdrawn to, follow the wallet
 * in `EarningsPanel`.
 */
import { ArrowBottomLeftSm, ArrowTopRightSm } from '@openai/apps-sdk-ui/components/Icon'
import CreditCoin from '../ui/CreditCoin.jsx'
import { creditsFigure, creditsText } from '../../lib/creditsMoney.js'
import { creditBalance, freeCreditsNote, unusableCreditsNote } from '../../lib/creditBalance.js'
import { activityAmount, activityLabel, canReconnect, paymentDisputed, showsEarnings } from '../../lib/creditsWallet.js'
import { canBuyCredits } from '../../lib/nativePurchases.js'
import EarningsPanel from './EarningsPanel.jsx'
import './WalletSection.css'

/**
 * What credits pay for, "for Möbius models", or '' until that is known. Only a
 * gateway that takes them for models sends `credits`, and only a
 * service with its creator market on lets apps charge.
 */
export function creditsUse(credits, terms) {
  const models = credits && !credits.loading
  const apps = terms && terms.creator_market_enabled !== false
  if (!terms || !(models || apps)) return ''
  return `for ${[models && 'Möbius models', apps && 'apps that charge'].filter(Boolean).join(' and ')}`
}

export default function WalletSection({
  summary, credits = null, terms, busy = false, updating = false, notice = null, refusal = null,
  onAdd = () => {}, onReconnect = () => {}, earnings = {}, forSale = canBuyCredits(),
}) {
  const balance = summary?.balance
  const total = creditBalance(summary, credits)
  const loading = updating || Boolean(total ? total.freeLoading : credits?.loading)
  const owed = balance?.owed_micro > 0
  const held = balance?.held_micro > 0
  const disputed = paymentDisputed(balance)
  const reconnect = !balance && canReconnect(summary)
  const canBuy = forSale && Boolean(balance && terms?.amounts_cents?.length)
  const creators = terms?.creator_market_enabled !== false
  const count = total && creditsFigure(total.micro)

  return (
    <>
      <section className="settings-group" aria-label="Balance">
        <div className="credits-hero">
          <div className="credits-hero__balance">
            <CreditCoin size={60} className="credits-hero__coin" />
            <div className="credits-hero__text">
              <p className={`credits-hero__count${total ? '' : ' credits-hero__count--unknown'}`}>
                {count || 'Balance unavailable'}
              </p>
              <p className="credits-hero__sub">
                {total ? `${count === '1' ? 'credit' : 'credits'} ${loading ? '· updating…' : creditsUse(summary.payouts_url ? credits : null, terms)}`.trim()
                  : loading ? 'Updating…'
                    : summary?.error?.message
                      ? `Your balance could not be read just now: ${summary.error.message}`
                      : 'Your balance could not be read just now. Try again in a moment.'}
              </p>
            </div>
          </div>
          {total && (
            <p className="credits-hero__sub credits-hero__note">
              {[
                freeCreditsNote(total),
                unusableCreditsNote(total),
                // Named only when it is not Möbius's own service.
                !summary.payouts_url && `Kept by ${summary.service_host}.`,
                'Credits you buy never expire.',
              ].filter(Boolean).join(' ')}
            </p>
          )}
          {canBuy && (
            <button type="button" className="settings__btn credits__main" onClick={onAdd}>Add credits</button>
          )}
        </div>
        {(owed || disputed || reconnect) && (
          <div className="settings-list credits-hero__more">
            {owed && (
              <WalletBlock badge="Owed" title={`You owe ${creditsText(balance.owed_micro)}`}>
                A card payment was refunded or disputed after its credits were used. The next
                credits you buy {creators && 'or earnings you keep '}pay this first.
                {creators && ' While you owe, you can’t pay creators with credits.'}
              </WalletBlock>
            )}
            {disputed && (
              <WalletBlock badge="On hold"
                title={held ? `${creditsText(balance.held_micro)} on hold` : 'A card payment is disputed'}>
                {held && 'One of your card payments is being disputed. These credits come back if the dispute goes your way. '}
                Until it’s settled you can’t spend credits you bought{creators && ' or withdraw'}.
              </WalletBlock>
            )}
            {reconnect && (
              <div className="settings-item settings-item--block">
                <div className="settings-actions">
                  <ConnectButton busy={busy} label="Reconnect credits" onClick={onReconnect} />
                </div>
              </div>
            )}
          </div>
        )}
        <WalletNotices notice={notice} refusal={refusal} />
      </section>
      {showsEarnings(summary?.earnings, terms) ? (
        <EarningsPanel
          earnings={summary.earnings}
          currency={balance?.currency || summary.activityCurrency || terms?.currency}
          payoutsOpen={creators}
          {...earnings}
        />
      ) : null}
    </>
  )
}

const NOTICES = {
  checking: 'Checking your payment…',
  paid: 'Payment received. Your credits are in.',
  late: "Stripe has not confirmed that payment yet. If you paid, your credits appear within a minute or two — please don't buy again.",
  paused: 'Payment checking has stopped for now. If you paid, return to Settings to refresh your balance before buying again.',
}

/** Where the last purchase stands, on the Credits page and the one that sells them. */
export function WalletNotices({ notice, refusal }) {
  return (
    <>
      {NOTICES[notice] && <p className="settings-message" role="status">{NOTICES[notice]}</p>}
      {refusal && <p className="settings-message settings-message--error" role="alert">{refusal}</p>}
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
  const { text, way, credits } = activityAmount(entry, currency)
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
        {credits && <><span className="wallet-activity__sr"> credits</span><CreditCoin size={15} /></>}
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
          <p className="settings-group__desc">{credits ? 'For Möbius models.' : 'For use in Möbius.'}</p>
        </div>
      </div>
      <div className="settings-list">
        <div className="settings-item">
          <span className="settings-item__body">
            <span className="settings-item__title">{total?.micro > 0 ? `${creditsText(total.micro)} available` : 'Not connected'}</span>
            <span className="settings-item__sub settings-item__sub--wrap">
              {freeCreditsNote(total)} Connect this Möbius to your mobius.you credits to {forSale && 'buy and '}use them here.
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
