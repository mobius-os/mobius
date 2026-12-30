import test from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { CreditPacks } from '../../components/SettingsView/AddCredits.jsx'
import { likelyCountry, taxedCountries, taxText, withTax } from '../salesTax.js'

const RATES = { GB: 2000, DE: 1900, CH: 810, FI: 2550, AU: 1000 }

test('the whole price is what Stripe charged in its test checkout', () => {
  assert.equal(withTax(1000, 2000), 1200) // United Kingdom
  assert.equal(withTax(500, 1900), 595) // Germany
  assert.equal(withTax(500, 810), 541) // Switzerland: 40.5 cents of tax
  assert.equal(withTax(500, undefined), 500)
})

test('each country reads its own tax', () => {
  assert.equal(taxText('FI', RATES), '25.5% VAT')
  assert.equal(taxText('AU', RATES), '10% GST')
  assert.equal(taxText('', RATES), '')
  assert.deepEqual(taxedCountries(RATES, 'en').map(([, name]) => name),
    ['Australia', 'Finland', 'Germany', 'Switzerland', 'United Kingdom'])
})

test('the country comes from the clock, never from reading English', () => {
  assert.equal(likelyCountry(RATES, 'Europe/London', 'en-US'), 'GB')
  assert.equal(likelyCountry(RATES, 'Australia/Sydney', 'en-GB'), 'AU')
  assert.equal(likelyCountry(RATES, 'Europe/Sarajevo', 'en-GB'), '')
})

const packs = terms => renderToStaticMarkup(createElement(CreditPacks, {
  terms: { currency: 'usd', amounts_cents: [1000], waiver_required: true, ...terms }, use: '', busy: false, onBuy: () => {}, onCancel: () => {},
}))

test('a country with a known rate sees prices with its tax', t => {
  const { timeZone } = Intl.DateTimeFormat().resolvedOptions()
  const html = packs({ tax_rates_bps: { ...RATES }, terms_url: 'https://www.mobius.test/terms' })
  assert.match(html, /Prices for/)
  assert.match(html, /before tax\. Sold through Stripe/)
  assert.match(html, /<a href="https:\/\/www\.mobius\.test\/terms"[^>]*>Terms of Service<\/a>/)
  if (timeZone === 'UTC') assert.match(html, /Stripe adds any tax your country charges before you pay/)

  const zone = Intl.DateTimeFormat.prototype.resolvedOptions
  Intl.DateTimeFormat.prototype.resolvedOptions = function () { return { ...zone.call(this), timeZone: 'Europe/London' } }
  t.after(() => { Intl.DateTimeFormat.prototype.resolvedOptions = zone })
  const british = packs({ tax_rates_bps: { ...RATES } })
  assert.match(british, /10,000 credits for \$12</)
  assert.match(british, /20% VAT included/)
  assert.doesNotMatch(british, /for \$10/)
})

test('a service that sells the credits itself shows its prices as they are', () => {
  const html = packs({})
  assert.match(html, /10,000 credits for \$10</)
  assert.doesNotMatch(html, /Prices for|VAT|before tax|Terms of Service/)
})
