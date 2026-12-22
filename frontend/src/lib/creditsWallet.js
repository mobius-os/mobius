/**
 * Rules for the credits wallet a paired Möbius keeps on its credits service.
 *
 * Settings → Credits shows that wallet whenever this Möbius is paired, because
 * it is the balance apps spend from. These are the decisions that screen
 * takes, kept here so they are tested rather than eyeballed.
 */

import { openerThemeToken } from '../utils/authWindow.js'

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
  if (typeof balance.balance === 'string' && balance.balance.startsWith('-')) {
    return { kind: 'owed', figure: creditsMoney(balance.balance.slice(1), balance.currency) }
  }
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

/**
 * One line of wallet activity, in words.
 *
 * A charge is described by the service as "Used <seller>/<app>/<action>"; the
 * action names an internal id, so the line keeps the seller and the app.
 */
export function activityLabel(entry) {
  const description = String(entry?.description || '')
  if (entry?.kind === 'app_call') {
    const match = /^Used ([^/]+)\/([^/]+)\//.exec(description)
    if (match) return `Paid @${match[1]} in ${match[2]}`
  }
  if (entry?.kind === 'topup') return 'Bought credits'
  return description || 'Credits moved'
}

/** Minor units in the currency the service sells in, e.g. 500 usd -> "$5". */
export function money(minorUnits, currency) {
  const symbol = currencySymbol(currency)
  const amount = (Number(minorUnits) / 100).toFixed(2).replace(/\.00$/, '')
  return symbol ? `${symbol}${amount}` : `${amount} ${currency || ''}`.trim()
}

/** A service-formatted credits figure in the balance's currency. */
export function creditsMoney(value, currency) {
  const raw = String(value ?? '').trim()
  if (!raw) return ''
  const negative = raw.startsWith('-')
  const amount = negative ? raw.slice(1) : raw
  const symbol = currencySymbol(currency)
  const shown = symbol ? `${symbol}${amount}` : `${amount} ${currency || ''}`.trim()
  return negative ? `-${shown}` : shown
}

function currencySymbol(currency) {
  return { GBP: '£', USD: '$', EUR: '€' }[String(currency || '').toUpperCase()] || ''
}


/**
 * An earnings or payout amount the service gives as decimal credits ("8.004"),
 * rounded half up to the cent in its currency, whole amounts without ".00"
 * ("$8"). One credit is one unit of that currency. Rounding reads the decimal
 * digits themselves, so "1.005" is $1.01 rather than a binary float's $1.
 */
export function earningsMoney(credits, currency) {
  return money(centsOf(credits), currency)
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
