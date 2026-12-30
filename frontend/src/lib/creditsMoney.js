/**
 * How credits and money amounts are written.
 *
 * Credits are what the owner spends, so they are written as credits; money is
 * what they pay with and what their earnings are withdrawn as. The credits
 * service counts in micro units of its currency, 1,000 of which show as one
 * credit: $1 buys 1,000 credits.
 *
 * Kept apart from the wallet's rules (creditsWallet.js), which only Settings
 * needs: the sheet for an app's charge is part of the shell's first download,
 * and it needs these amounts alone.
 */

/** Minor units in the currency the service sells in, e.g. 500 usd -> "$5". */
export function money(minorUnits, currency) {
  const symbol = currencySymbol(currency)
  const amount = (Number(minorUnits) / 100).toFixed(2).replace(/\.00$/, '')
  return symbol ? `${symbol}${amount}` : `${amount} ${currency || ''}`.trim()
}

export const MICRO_PER_CREDIT = 1_000

/**
 * Micro units as a credits figure, "1,250": whole credits from 10 up, two
 * decimals below. A `price` keeps every decimal it has, since that exact
 * amount is charged; what `toSpend` covers a price is rounded down.
 */
export function creditsFigure(micro, as = '') {
  let credits = Number(micro) / MICRO_PER_CREDIT
  if (!Number.isFinite(credits)) return ''
  if (as === 'toSpend' && credits >= 0.01) credits = credits >= 10 ? Math.floor(credits) : Math.floor(Number(micro) / 10) / 100
  if (as !== 'price' && credits > 0 && credits < 0.01) return `<${new Intl.NumberFormat().format(0.01)}`
  const maximumFractionDigits = as === 'price' ? 3 : Math.abs(credits) < 10 ? 2 : 0
  return new Intl.NumberFormat(undefined, { maximumFractionDigits }).format(credits)
}

/** The same with its unit: "1,250 credits", "1 credit". */
export function creditsText(micro, as = '') {
  const figure = creditsFigure(micro, as)
  return figure && `${figure} ${figure === '1' ? 'credit' : 'credits'}`
}

/** A service-formatted amount in the balance's currency. */
export function creditsMoney(value, currency) {
  const raw = String(value ?? '').trim()
  if (!raw) return ''
  const negative = raw.startsWith('-')
  const amount = negative ? raw.slice(1) : raw
  const symbol = currencySymbol(currency)
  const shown = symbol ? `${symbol}${amount}` : `${amount} ${currency || ''}`.trim()
  return negative ? `-${shown}` : shown
}

/** The sign shown before an amount, or '' for a currency shown by its code. */
export function currencySymbol(currency) {
  return { GBP: '£', USD: '$', EUR: '€' }[String(currency || '').toUpperCase()] || ''
}
