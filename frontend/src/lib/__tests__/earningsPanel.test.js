import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import EarningsPanel, {
  allowedActions, confirmationHolds, confirmationTerms,
} from '../../components/SettingsView/EarningsPanel.jsx'

const earnings = {
  earned: '12.00', withdrawable: '10.00', keepable_micro: 10_000_000,
  connected: false, withdraw_available: false, convert_available: true,
}
const render = fields => renderToStaticMarkup(createElement(EarningsPanel, {
  earnings: { ...earnings, ...fields }, currency: 'usd',
  payoutsUrl: 'https://www.mobius.you/account/payouts',
}))

for (const connected of [false, true]) {
  test(`BA shows payouts coming instead of Connect or Withdraw (connected: ${connected})`, () => {
    const html = render({ country: 'BA', payouts_available: false, connected })
    assert.match(html, /Payouts to Bosnia (?:&amp;|and) Herzegovina are coming — your earnings are safe; you can keep them as credits now\./)
    assert.match(html, />Change country</)
    assert.doesNotMatch(html, /Connect with Stripe|Withdraw to Stripe|Manage on mobius.you/)
    assert.match(html, /<button(?![^>]*disabled)[^>]*>Keep as credits<\/button>/)
  })
}

test('country code is the fallback when display names are unavailable', () => {
  const original = Intl.DisplayNames
  try {
    Intl.DisplayNames = undefined
    assert.match(render({ country: 'BA', payouts_available: false }), /Payouts to BA are coming/)
  } finally {
    Intl.DisplayNames = original
  }
})

for (const connected of [false, true]) {
  test(`older service keeps existing earnings actions (connected: ${connected})`, () => {
    const html = render({ connected, transfers_active: connected, withdraw_available: connected })
    assert.equal(html, render({ connected, transfers_active: connected, withdraw_available: connected,
      country: 'US', payouts_available: true }))
    assert.doesNotMatch(html, /Payouts to .* are coming/)
    assert.match(html, connected ? /Linked to your Stripe account/ : /Connect with Stripe/)
    assert.match(html, /Withdraw to Stripe/)
    assert.match(html, /Keep as credits/)
  })
}

test('an open confirmation is allowed only while the refreshed wallet still allows its move', () => {
  const ready = { ...earnings, connected: true, withdraw_available: true, payouts_available: true }
  assert.deepEqual(allowedActions(ready), { withdraw: true, convert: true })
  // The owner changed country on mobius.you while "Send to Stripe" was open.
  assert.deepEqual(allowedActions({ ...ready, country: 'BA', payouts_available: false }),
    { withdraw: false, convert: true })
  assert.equal(allowedActions({ ...ready, withdraw_available: false }).withdraw, false)
  assert.equal(allowedActions({ ...ready, convert_available: false }).convert, false)
  assert.deepEqual(allowedActions(ready, 'convert'), { withdraw: false, convert: false })
})

test('a withdrawal still being confirmed allows only checking it, never a new one', () => {
  const ready = { ...earnings, connected: true, withdraw_available: true, payouts_available: true }
  assert.equal(allowedActions({ ...ready, withdrawal_unresolved: true }).withdraw, false)
})

test('an open confirmation holds only for the amount, account and pairing it showed', () => {
  const shown = { ...earnings, connected: true, withdraw_available: true, payouts_available: true,
    withdrawable_micro: 10_000_000, destination: '…ab12' }
  const withdraw = confirmationTerms('withdraw', shown, 'p-1')
  const keep = confirmationTerms('convert', shown, 'p-1')
  assert.deepEqual(withdraw, { action: 'withdraw', pairing: 'p-1', amount_micro: 10_000_000, destination: '…ab12' })
  assert.deepEqual(keep, { action: 'convert', pairing: 'p-1', amount_micro: 10_000_000 })
  assert.equal(confirmationHolds(withdraw, shown, 'p-1'), true)
  assert.equal(confirmationHolds(keep, shown, 'p-1'), true)
  // A refresh while it is open: another amount, another account, or a re-pairing.
  assert.equal(confirmationHolds(withdraw, { ...shown, withdrawable_micro: 12_000_000 }, 'p-1'), false)
  assert.equal(confirmationHolds(withdraw, { ...shown, destination: '…cd34' }, 'p-1'), false)
  assert.equal(confirmationHolds(withdraw, shown, 'p-2'), false)
  assert.equal(confirmationHolds(keep, { ...shown, keepable_micro: 10_500_000 }, 'p-1'), false)
  assert.equal(confirmationHolds(keep, shown, 'p-2'), false)
  // An unrelated field changing leaves it open.
  assert.equal(confirmationHolds(withdraw, { ...shown, earned: '13.00' }, 'p-1'), true)
  assert.equal(confirmationHolds(null, shown, 'p-1'), false)
})
