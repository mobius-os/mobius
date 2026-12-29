/**
 * Rules for the credits wallet a paired Möbius keeps on its credits service.
 *
 * Settings → Credits shows that wallet whenever this Möbius is paired, because
 * it is the balance apps spend from. These are the decisions that screen
 * takes, kept here so they are tested rather than eyeballed.
 */

import { openerThemeToken } from '../utils/authWindow.js'
import { creditsMoney, currencySymbol } from './creditsMoney.js'
import { formatCredit } from './mobiusAccount.js'

/** Statuses after which a purchase will not change again on its own. */
const SETTLED = new Set(['paid', 'rejected', 'expired', 'needs_review'])

function pause(ms, signal) {
  return new Promise(resolve => {
    const done = () => {
      clearTimeout(timer)
      signal?.removeEventListener('abort', done)
      resolve()
    }
    const timer = setTimeout(done, ms)
    signal?.addEventListener('abort', done, { once: true })
    if (signal?.aborted) done()
  })
}


/**
 * Wait for a purchase to settle after Stripe's window closes.
 *
 * Reading a purchase makes the service confirm its checkout with Stripe, so a
 * few reads are enough even before the webhook lands. Resolves to the last
 * status seen; `pending` means it had not settled yet, which is not a failure.
 * The checkout lifecycle supplies a signal to stop reads and sleeps together.
 */
export async function settleTopup(topupId, read, {
  attempts = 6, waitMs = 1_500, sleep = pause, signal,
} = {}) {
  let status = 'pending'
  for (let attempt = 0; attempt < attempts && !signal?.aborted; attempt += 1) {
    try {
      status = (await read(topupId))?.status || status
    } catch {
      // A read that fails says nothing about the payment; keep looking.
    }
    if (signal?.aborted || SETTLED.has(status)) return status
    if (attempt + 1 < attempts) await sleep(waitMs, signal)
  }
  return status
}

/**
 * Stripe Checkout refuses to load in a frame and a new window must open inside
 * the tap, before its address is known, or the browser blocks it as a popup.
 * `noopener` would hide that window from us, so the link back to this window
 * is cut by hand: the page that loads there cannot reach or redirect Möbius.
 */
export function openStripeWindow() {
  const popup = window.open('about:blank', 'mobius-stripe-checkout', 'width=560,height=780')
  if (!popup) return null
  try {
    popup.opener = null
  } catch {
    // Never navigate a window whose link back to Möbius could not be cut.
    try { popup.close() } catch { /* The browser may deny this too. */ }
    return null
  }
  try {
    popup.document.title = 'Opening Stripe…'
    // A blank page outside Möbius: borrow the opener's live theme tokens.
    popup.document.body.style.margin = '0'
    popup.document.body.style.background = openerThemeToken('--bg')
    popup.document.body.style.color = openerThemeToken('--muted')
    popup.document.body.style.fontFamily = openerThemeToken('--font')
    popup.document.body.style.fontSize = '16px'
    popup.document.body.innerHTML = '<p style="padding:28px;margin:0">Opening Stripe…</p>'
  } catch {
    // A browser may forbid writing into it; the window still works.
  }
  return popup
}

/**
 * The checkout address to open, or null. The server already accepts only
 * Stripe's own page; this keeps the window, which starts on Möbius's origin,
 * from ever being sent anywhere else if that changes: only an https page on
 * Stripe Checkout's host, with no credentials or port.
 */
export function checkoutPage(address) {
  let page
  try {
    page = new URL(address)
  } catch {
    return null
  }
  const stripes = page.protocol === 'https:' && page.hostname === 'checkout.stripe.com'
    && !page.username && !page.password && !page.port
  return stripes ? page.href : null
}

/**
 * The purchase terms to show and buy with, or null.
 *
 * Terms are one credits service's: its currency, amounts and waiver rule.
 * Pairing again may point this Möbius at another service, so terms read under
 * any pairing but the summary's current one are never shown or bought with.
 */
export function termsFor(terms, summary) {
  const pairing = summary?.mode === 'customer' ? summary.pairing : null
  return pairing && terms?.pairing === pairing ? terms : null
}

/** US dollars of Möbius model usage one credit buys here, or 0 when it buys none. */
export function modelRate(terms) {
  const funding = terms?.model_funding
  const rate = Number(funding?.usd_per_credit)
  return funding?.available === true && rate > 0 ? rate : 0
}

const FUNDING_CREDITS = [1, 5, 10]

/**
 * The amounts of credits offered for Möbius models, smallest first: round ones
 * the balance covers, then everything in it. `{ micro, label }`.
 */
export function fundingChoices(balance) {
  const all = balance?.available_micro
  if (!Number.isSafeInteger(all) || all <= 0) return []
  const round = FUNDING_CREDITS.map(credits => credits * 1_000_000).filter(micro => micro < all)
  return [
    ...round.map(micro => ({ micro, label: microMoney(micro, balance.currency) })),
    { micro: all, label: round.length ? `All ${microMoney(all, balance.currency)}` : microMoney(all, balance.currency) },
  ]
}

/**
 * Why credits can't be used for models now, and what the Credits page is opened
 * for; null when they can. Buying is named only where credits are sold.
 */
export function fundingBlock(balance, forSale = true) {
  if (!balance) return { text: 'Your credits could not be read just now.', action: 'See your credits' }
  if (balance.owed_micro > 0) return { text: 'You owe credits after a card payment was refunded or disputed. Pay that first, then you can use credits here.', action: 'See your credits' }
  if (balance.restriction) return { text: 'One of your card payments is being disputed. You can use credits here once that is settled.', action: 'See your credits' }
  if (fundingChoices(balance).length) return null
  return forSale
    ? { text: 'You have no credits to use. Buy some first, then add them here.', action: 'Buy credits' }
    : { text: 'You have no credits to use.', action: 'See your credits' }
}

/** Micro-credits in the ledger's currency: "£5", or "£2.25" and "£0.004" in full. */
export function microMoney(micro, currency) {
  const fraction = String(micro % 1_000_000).padStart(6, '0').replace(/0+$/, '')
  const whole = Math.floor(micro / 1_000_000)
  return creditsMoney(fraction ? `${whole}.${fraction.padEnd(2, '0')}` : whole, currency)
}

/**
 * What came of moving credits to Möbius models: `{ text }`, `{ refusal }`, or
 * `{ unsure: true, text }` when nobody confirmed it either way. Asking again
 * with the same key then answers for the first try, and never moves more.
 */
export function fundingOutcome(result, currency) {
  const amount = Number.isSafeInteger(result?.amount_micro) ? microMoney(result.amount_micro, currency) : ''
  // What the service says it gave, not what was shown before.
  const given = Number.isSafeInteger(result?.granted_usd_micro) ? `${formatCredit(result.granted_usd_micro)} of model credit` : 'model credit'
  if (result?.status === 'funded' && amount) {
    return { text: `Done. ${amount} of credits became ${given}.` }
  }
  if (result?.status === 'pending' && amount) {
    return { text: `${amount} of credits is on its way to becoming ${given}. This can take a few minutes.` }
  }
  if (result?.status === 'reversed') {
    return { refusal: 'Möbius models could not take that just now, so your credits are back in your wallet.' }
  }
  return fundingUnsure()
}

export function fundingUnsure() {
  return { unsure: true, text: 'We could not confirm that your credits moved. Check again to find out. They are never taken twice.' }
}

/**
 * Whether the Credits page has earnings to show. While this service has the
 * creator market off (or has not said yet), only for someone with earnings,
 * payout details or withdrawals already there, so nobody new is asked to set
 * up payouts that cannot happen.
 */
export function showsEarnings(earnings, terms) {
  if (!earnings) return false
  if (terms && terms.creator_market_enabled !== false) return true
  return Boolean(Number(earnings.earned) > 0 || earnings.recipient || earnings.withdrawals?.length
    || earnings.quote || earnings.withdrawal_unresolved)
}

/**
 * Which Credits section Settings shows: the wallet once paired, the one-tap
 * connect card for an unpaired Möbius launched from mobius.you, or none (an
 * unpaired self-hosted Möbius pairs with a key from its credits operator).
 */
export function creditsSection(summary) {
  if (summary?.mode === 'customer') return 'wallet'
  if (summary?.mode === 'unpaired' && summary.can_pair_with_account === true) return 'connect'
  return null
}

/**
 * Whether the wallet offers to reconnect: the service refuses the key this
 * Möbius holds (revoked, or retired by a later connect), and the launcher can
 * issue a new one. A key that may still work is never replaced.
 */
export function canReconnect(summary) {
  return summary?.mode === 'customer'
    && summary.can_pair_with_account === true
    && ['key_refused', 'invalid_api_key'].includes(summary.error?.code)
}

/**
 * Whether the account page shows its Credits row. A Möbius without credits
 * shows none, as Settings showed no wallet before; a wallet that could not be
 * read keeps its row, so the Credits page can say so.
 */
export function showsCreditsRow(summary) {
  return creditsSection(summary) !== null || summary?.mode === 'unknown'
}

/**
 * What the account page's Credits row shows at a glance: the spendable
 * balance, a debt, or that credits are not connected yet. Null when there is
 * nothing trustworthy to show (still loading or unreadable).
 */
export function walletGlance(summary) {
  if (creditsSection(summary) === 'connect') return { kind: 'unconnected' }
  const balance = summary?.mode === 'customer' ? summary.balance : null
  if (!balance) return null
  if (balance.owed_micro > 0) return { kind: 'owed', figure: creditsMoney(balance.owed, balance.currency) }
  return typeof balance.available === 'string'
    ? { kind: 'balance', figure: creditsMoney(balance.available, balance.currency) }
    : null
}

/** The time of day a line of activity happened, for rows under a day heading. */
export function activityTime(at, locale = undefined) {
  const date = new Date(at)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit' })
}

/**
 * Wallet history grouped under day headings, newest first: "Today",
 * "Yesterday", then "9 November" (with the year once it is not this year).
 * Entries keep their order; a day that continues across pages stays one group.
 */
export function activityDays(entries, now = new Date(), locale = undefined) {
  const startOf = d => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  const today = startOf(now)
  const days = []
  for (const entry of entries) {
    const date = new Date(entry.at)
    const key = Number.isNaN(date.getTime()) ? 'unknown' : String(startOf(date))
    let day = days[days.length - 1]
    if (!day || day.key !== key) {
      const gap = key === 'unknown' ? null : Math.round((today - Number(key)) / 86_400_000)
      const label = gap === null ? 'Earlier'
        : gap === 0 ? 'Today'
          : gap === 1 ? 'Yesterday'
            : date.toLocaleDateString(locale, {
              day: 'numeric', month: 'long',
              ...(date.getFullYear() === now.getFullYear() ? {} : { year: 'numeric' }),
            })
      day = { key, label, entries: [] }
      days.push(day)
    }
    day.entries.push(entry)
  }
  return days
}

// The service writes a line for each place money moves out of and into, so one
// event can have two for the same amount. These are the second of each pair.
const MIRRORED = new Set([
  'earnings:kept_as_credits', 'debt:debt_repaid', 'held:dispute_hold', 'held:dispute_released',
])

/** Whether a line of the service's history is shown, or only repeats another. */
export function showsActivity(entry) {
  return !MIRRORED.has(`${entry?.bucket}:${entry?.kind}`)
}

/**
 * One line of wallet activity, in words.
 *
 * A charge is described by the service as "Used <seller>/<app>/<action>" and
 * a sale as "Sold <seller>/<app>/<action>"; the action names an internal id,
 * so the line keeps the app, and who was paid.
 */
export function activityLabel(entry) {
  const description = String(entry?.description || '')
  if (entry?.bucket === 'debt') {
    return entry.amount_micro > 0 ? 'Owed after a refund or lost dispute' : 'Debt reduced'
  }
  if (entry?.kind === 'app_call') {
    const match = /^Used ([^/]+)\/([^/]+)\//.exec(description)
    if (match) return `Paid @${match[1]} in ${match[2]}`
  }
  if (entry?.kind === 'sale') {
    const match = /^Sold [^/]+\/([^/]+)\//.exec(description)
    if (match) return `Sale in ${match[1]}`
  }
  if (entry?.kind === 'topup') return 'Bought credits'
  if (entry?.kind === 'kept_as_credits') return 'Kept earnings as credits'
  if (entry?.kind === 'debt_repaid') return 'Paid toward what you owed'
  if (entry?.kind === 'dispute_released') return 'Held credits returned'
  if (entry?.kind === 'dispute_lost' && entry.bucket === 'held') return 'Dispute lost, held credits taken'
  return description || 'Credits moved'
}

/**
 * The amount beside a line of activity: `{ text, way }`, `way` being what it
 * did to the owner's money: 'in', 'out', or '' for a change that moved none
 * now (a debt, and held credits, which left the balance when they were held).
 * An amount under a cent is written in full rather than as £0.00.
 */
export function activityAmount(entry, currency) {
  const raw = String(entry?.amount ?? '')
  const micro = Math.abs(Number(entry?.amount_micro) || 0)
  const size = micro > 0 && micro < 10_000
    ? String((micro / 1_000_000).toFixed(6)).replace(/0+$/, '')
    : raw.replace(/^-/, '')
  const text = creditsMoney(size, currency)
  if (entry?.bucket === 'debt' || entry?.bucket === 'held') return { text, way: '' }
  const out = raw.startsWith('-')
  return { text: `${out ? '−' : '+'}${text}`, way: out ? 'out' : 'in' }
}

/**
 * An earnings or payout amount the service gives as decimal credits ("8.004"),
 * rounded half up to the cent in its currency ("$8.00", as the wallet writes
 * its balance). One credit is one unit of that currency. Rounding reads the
 * decimal digits themselves, so "1.005" is $1.01 rather than a binary float's
 * $1.00.
 */
export function earningsMoney(credits, currency) {
  return amountMoney(centsOf(credits), currency)
}

/** Minor units as an amount with its cents, e.g. 7500 gbp -> "£75.00". */
export function amountMoney(minorUnits, currency) {
  return creditsMoney((Number(minorUnits) / 100).toFixed(2), currency)
}

function centsOf(credits) {
  const match = /^(-?)(\d+)(?:\.(\d*))?$/.exec(String(credits ?? '').trim())
  if (!match) return Math.round(Number(credits) * 100)
  const [, sign, whole, fraction = ''] = match
  const digits = fraction.padEnd(3, '0')
  const cents = Number(whole) * 100 + Number(digits.slice(0, 2)) + (Number(digits[2]) >= 5 ? 1 : 0)
  return sign ? -cents : cents
}

// Stripe's own minor units: https://docs.stripe.com/currencies#zero-decimal
const ZERO_DECIMAL = new Set(['BIF', 'CLP', 'DJF', 'GNF', 'JPY', 'KMF', 'KRW', 'MGA', 'PYG', 'RWF', 'VND', 'VUV', 'XAF', 'XOF', 'XPF'])
const THREE_DECIMAL = new Set(['BHD', 'JOD', 'KWD', 'OMR', 'TND'])

/** An amount in the bank account's own currency, e.g. "341.23 BAM", or ''. */
export function receivedMoney(minorUnits, currency) {
  if (!Number.isSafeInteger(minorUnits) || typeof currency !== 'string' || !currency) return ''
  const code = currency.toUpperCase()
  const decimals = ZERO_DECIMAL.has(code) ? 0 : THREE_DECIMAL.has(code) ? 3 : 2
  const amount = (minorUnits / 10 ** decimals).toFixed(decimals)
  const symbol = currencySymbol(code)
  return symbol ? `${symbol}${amount}` : `${amount} ${code}`
}

/** An amount typed by the owner ("150", "150.5", "150,50") in minor units, or null. */
export function typedMinor(text) {
  const match = /^(\d{1,7})(?:[.,](\d{1,2}))?$/.exec(String(text ?? '').trim())
  return match ? Number(match[1]) * 100 + Number((match[2] || '').padEnd(2, '0')) : null
}

/**
 * What keeping `amount` as credits asks. The service takes what is owed when
 * the owner answers, which may be more than `owed` (as last read, or ''), so
 * this never says the whole amount can be spent.
 */
export function keepQuestion(amount, owed) {
  return `Turn ${amount} of earnings into credits? Anything you owe${owed && ` (${owed} now)`} is paid first, and only what is left is added to what you can spend. This cannot be turned back into money.`
}

/** What each withdrawal in the wallet's list is called. */
export function withdrawalLabel(status) {
  return {
    quoted: 'Waiting for you to confirm', pending: 'Being sent', sent: 'Sent',
    returned: 'Returned by your bank', canceled: 'Cancelled', needs_review: 'Being checked by Möbius',
  }[status] || 'Withdrawal'
}

/**
 * What to tell the owner after a step of a withdrawal or keeping earnings as
 * credits, as `{ text, provisional }`. What is said about a withdrawal Stripe
 * has not confirmed is provisional: the next wallet read states where it
 * stands instead (useWallet).
 *
 * A quote sends nothing and shows itself, so it has nothing more to say. Asked
 * for again (`requote`), it may have ended elsewhere meanwhile, and says so. A
 * confirmation that answers another quote sent nothing either: the exchange
 * rate ran out, and the owner confirms the new one on its own.
 *
 * Only an answer that says so means a withdrawal was sent, cancelled or
 * returned. Any other (a missing or unrecognised status, an unreadable reply,
 * a lost connection: `payoutUncertain`) may still have moved money, so it is
 * told as unknown and provisional until the wallet is read again.
 *
 * The service pays any credits owed out of a conversion before the rest
 * becomes spendable, and its receipt names the whole amount converted, so
 * that amount is never promised as spendable.
 */
export function payoutOutcome(action, result, currency) {
  if (action === 'quote') {
    return result?.payout_id ? { provisional: true, text: null } : payoutUncertain(action)
  }
  if (action === 'requote' && (result?.quote || result?.status === 'quoted')) {
    return result.quote ? { provisional: true, text: null } : payoutUncertain(action)
  }
  if (action === 'convert') {
    if (result?.status !== 'done') return payoutUncertain(action)
    const stated = /^\d+(?:\.\d+)?$/.test(String(result.amount ?? '').trim())
    return { provisional: false,
      text: `${stated ? `${earningsMoney(result.amount, currency)} of earnings` : 'Your earnings'} became credits, after paying off any credits you owed.` }
  }
  if (result?.quote) {
    return { provisional: false, text: 'The exchange rate ran out, so nothing was sent. Check the new amounts, then confirm again.' }
  }
  switch (result?.status) {
    case 'sent': {
      const received = receivedMoney(result.receive_amount_minor, result.receive_currency)
      return { provisional: false, text: `${received || 'Your withdrawal'} is on its way to your bank.` }
    }
    case 'pending':
      return { provisional: true, text: 'Your withdrawal is being sent. Your money is safe; check again in a moment.' }
    case 'needs_review':
      return { provisional: true, text: 'This withdrawal is being checked with Stripe by a person at Möbius. '
        + 'It is usually settled within two working days.' }
    case 'canceled':
      return { provisional: false, text: action === 'cancel'
        ? 'Withdrawal cancelled. The money is back in your earnings.'
        : 'This withdrawal was not sent. The money is back in your earnings.' }
    case 'returned':
      return { provisional: false, text: 'Your bank returned this withdrawal. The money is back in your earnings, less Stripe’s fee.' }
    default:
      return payoutUncertain(action)
  }
}

/** An outcome nobody confirmed either way: never a failure, never a send again. */
export function payoutUncertain(action) {
  return {
    provisional: true,
    text: {
      quote: 'We could not load the fee for this withdrawal. Nothing was sent.',
      requote: 'We could not load the fee for this withdrawal. Check where it stands below.',
      convert: 'We could not confirm whether these earnings became credits. Your wallet below shows where they stand.',
      cancel: 'We could not confirm whether this withdrawal was cancelled. Your wallet below shows where it stands.',
    }[action] || 'We could not confirm whether this withdrawal was sent. Check it before trying again; checking never starts another.',
  }
}

/**
 * Whether a failed payout request may still have moved money: no answer at
 * all, or a server-side failure other than one that says the request was never
 * sent (`payouts_unsupported`) or that the service returned the earnings
 * (`withdrawal_refused`). A 4xx refusal is definite.
 */
export function payoutErrorUncertain(error) {
  const status = Number(error?.status)
  if (!status) return true
  return status >= 500 && !['payouts_unsupported', 'withdrawal_refused'].includes(error?.code)
}

/** The service's reason a button is off, as a sentence. */
export function sentence(reason) {
  const text = String(reason || '').trim()
  if (!text) return ''
  return `${text[0].toUpperCase()}${text.slice(1)}${/[.!?]$/.test(text) ? '' : '.'}`
}
