/**
 * The tax Stripe adds when it sells the credits (`tax_rates_bps` in the
 * purchase terms: basis points by country). A price has to be shown whole
 * before the buyer reaches Stripe's page, which has the last word on both the
 * country and the tax.
 */

// What a buyer there calls it, where it isn't VAT.
const NAMES = { AU: 'GST', NZ: 'GST', SG: 'GST', JP: 'consumption tax' }

/** `minor` with the tax added; Stripe rounds half a cent up. */
export function withTax(minor, bps) {
  return minor + Math.round((minor * (bps || 0)) / 10_000)
}

/** "20% VAT", or '' where no rate is known. */
export function taxText(country, rates) {
  const bps = rates?.[country]
  return bps ? `${bps / 100}% ${NAMES[country] || 'VAT'}` : ''
}

/** The taxed countries as `[code, name]`, by name in the owner's language. */
export function taxedCountries(rates, locale) {
  const names = new Intl.DisplayNames(locale, { type: 'region' })
  return Object.keys(rates).map(code => [code, names.of(code)]).sort((a, b) => a[1].localeCompare(b[1], locale))
}

/**
 * The country this device's clock is set to, if it has a rate; '' otherwise.
 * The language only stands in where the browser can't list a country's time
 * zones: many people read English far from Britain.
 */
export function likelyCountry(rates, zone = Intl.DateTimeFormat().resolvedOptions().timeZone, language = globalThis.navigator?.language) {
  const zonesOf = code => {
    const locale = new Intl.Locale(`und-${code}`)
    return locale.getTimeZones?.() ?? locale.timeZones
  }
  const codes = Object.keys(rates)
  if (zonesOf('GB')) return codes.find(code => zonesOf(code)?.includes(zone)) || ''
  const region = language ? new Intl.Locale(language).region : ''
  return codes.includes(region) ? region : ''
}
