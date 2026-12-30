/**
 * The Credits page, opened from the Möbius account page's Credits row: the
 * wallet and its earnings (or Connect credits for a Möbius launched from
 * mobius.you that is not connected yet), then the whole history last, in a
 * scrolling window.
 *
 * `credits` is what the model gateway knows of the balance (creditBalance.js).
 * `wallet` is useWallet's state. Settings owns it rather than this page, so a
 * Stripe checkout is still watched, and the payment confirmed, when the owner
 * steps back to the account page meanwhile. The caller renders this for the
 * owner only: a shared-browser guest neither sees nor reads credits.
 */
import { creditsSection } from '../../lib/creditsWallet.js'
import ActivityWindow, { RecentActivity } from './ActivityWindow.jsx'
import WalletSection, { WalletConnect } from './WalletSection.jsx'

export default function AccountCredits({ wallet, credits = null, onAdd }) {
  // The last wallet read stands in until this visit's read lands: its figures
  // are shown as updating, and nothing can be bought or moved with them.
  const summary = wallet.summary || wallet.previous
  const updating = !wallet.summary
  const section = creditsSection(summary)

  if (section === 'connect') {
    return <WalletConnect credits={credits} busy={wallet.busy} refusal={wallet.refusal} onConnect={wallet.pairWithAccount} />
  }
  if (!summary) return <p className="settings-message" role="status">Loading your credits…</p>
  if (section !== 'wallet' && summary.mode !== 'unknown') {
    return <p className="settings-message">Credits are not available on this Möbius.</p>
  }
  return (
    <>
      {summary.mode === 'unknown' ? (
        <p className="settings-message" role="alert">Your credits could not be read just now. Try again in a moment.</p>
      ) : (
        <WalletSection
          summary={summary}
          credits={credits}
          terms={wallet.terms}
          busy={wallet.busy}
          updating={updating}
          notice={wallet.notice}
          refusal={wallet.refusal}
          onAdd={onAdd}
          onReconnect={wallet.pairWithAccount}
          earnings={{
            busy: updating ? 'updating' : wallet.earningsBusy,
            pairing: summary.pairing ?? null,
            payoutsUrl: summary.payouts_url || '',
            serviceHost: summary.service_host || '',
            onQuote: wallet.quoteWithdrawal,
            onRetryQuote: wallet.retryQuote,
            onConfirm: wallet.confirmWithdrawal,
            onCancel: wallet.cancelWithdrawal,
            onCheck: wallet.checkWithdrawal,
            onKeep: wallet.keepAsCredits,
          }}
        />
      )}
      {summary.retryWithdrawal && (
        <div className="settings-list">
          <div className="settings-item">
            <span className="settings-item__body" role="status">
              <span className="settings-item__title settings-item__title--wrap">We could not check your withdrawal status.</span>
              <span className="settings-item__sub settings-item__sub--wrap">Checking again won’t start a withdrawal.</span>
            </span>
            <button
              type="button"
              className="settings__btn settings__btn--outline settings__btn--sm"
              disabled={Boolean(wallet.earningsBusy)}
              aria-busy={wallet.earningsBusy === 'check'}
              onClick={wallet.checkWithdrawal}
            >
              {wallet.earningsBusy === 'check' ? 'Checking…' : 'Check again'}
            </button>
          </div>
        </div>
      )}
      {wallet.earningsNotice && <p className="settings-message" role="status">{wallet.earningsNotice}</p>}
      {wallet.earningsRefusal && <p className="settings-message settings-message--error" role="alert">{wallet.earningsRefusal}</p>}
      {/* Last on the page: it can run long, so nothing sits below it. */}
      {!updating && summary.pairing && (
        <RecentActivity>
          <ActivityWindow
            pairing={summary.pairing}
            currency={summary.activityCurrency || wallet.terms?.currency}
          />
        </RecentActivity>
      )}
    </>
  )
}
