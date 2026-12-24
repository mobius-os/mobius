/**
 * How credits and money amounts are written.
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

/** The sign shown before an amount, or '' for a currency shown by its code. */
export function currencySymbol(currency) {
  return { GBP: '£', USD: '$', EUR: '€' }[String(currency || '').toUpperCase()] || ''
}
