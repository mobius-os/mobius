import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import EarningsPanel, {
  CONFIRM, allowedActions, confirmationHolds, confirmationTerms, confirmedMoney,
} from '../../components/SettingsView/EarningsPanel.jsx'

const earnings = {
  earned: '12.00', withdrawable: '10.00', keepable_micro: 10_000_000,
  withdrawable_micro: 10_000_000, connected: false, withdraw_available: false, convert_available: true,
}
const render = fields => renderToStaticMarkup(createElement(EarningsPanel, {
  earnings: { ...earnings, ...fields }, currency: 'usd', pairing: 'p-1',
  payoutsUrl: 'https://www.mobius.you/account/payouts',
}))

for (const connected of [false, true]) {
  test(`BA shows payouts unavailable instead of Connect or Withdraw (connected: ${connected})`, () => {
    const html = render({ country: 'BA', payouts_available: false, connected })
    assert.match(html, /Payouts to Bosnia (?:&amp;|and) Herzegovina are unavailable\. You can keep cleared earnings as credits now\./)
    assert.match(html, />Change country</)
    assert.doesNotMatch(html, /Connect with Stripe|Withdraw to Stripe|Manage on mobius.you/)
    assert.match(html, /<button(?![^>]*disabled)[^>]*>Keep as credits<\/button>/)
  })
}

test('country code is the fallback when display names are unavailable', () => {
  const original = Intl.DisplayNames
  try {
    Intl.DisplayNames = undefined
    assert.match(render({ country: 'BA', payouts_available: false }), /Payouts to BA are unavailable/)
  } finally {
    Intl.DisplayNames = original
  }
})

for (const connected of [false, true]) {
  test(`missing country fields do not change earnings actions (connected: ${connected})`, () => {
    const html = render({ connected, transfers_active: connected, withdraw_available: connected })
    assert.equal(html, render({ connected, transfers_active: connected, withdraw_available: connected,
      country: 'US', payouts_available: true }))
    assert.doesNotMatch(html, /Payouts to .* are unavailable/)
    assert.match(html, connected ? /Linked to your Stripe account/ : /Connect with Stripe/)
    assert.match(html, /Withdraw to Stripe/)
    assert.match(html, /Keep as credits/)
  })
}

test('an open confirmation is allowed only while the refreshed wallet still allows its move', () => {
  const ready = { ...earnings, connected: true, destination_ref: 'account-a', withdraw_available: true, payouts_available: true }
  assert.deepEqual(allowedActions(ready), { withdraw: true, convert: true })
  // The owner changed country on mobius.you while "Send to Stripe" was open.
  assert.deepEqual(allowedActions({ ...ready, country: 'BA', payouts_available: false }),
    { withdraw: false, convert: true })
  assert.equal(allowedActions({ ...ready, withdraw_available: false }).withdraw, false)
  assert.equal(allowedActions({ ...ready, convert_available: false }).convert, false)
  assert.deepEqual(allowedActions(ready, 'convert'), { withdraw: false, convert: false })
})

test('a withdrawal still being confirmed allows only checking it, never a new one', () => {
  const ready = { ...earnings, connected: true, destination_ref: 'account-a', withdraw_available: true, payouts_available: true }
  assert.equal(allowedActions({ ...ready, withdrawal_unresolved: true }).withdraw, false)
})

test('an open confirmation holds only for the amount, account and pairing it showed', () => {
  const shown = { ...earnings, connected: true, withdraw_available: true, payouts_available: true,
    withdrawable_micro: 10_000_000, destination: '…ab12', destination_ref: 'account-a' }
  const withdraw = confirmationTerms('withdraw', shown, 'p-1')
  const keep = confirmationTerms('convert', shown, 'p-1')
  assert.deepEqual(withdraw, { action: 'withdraw', pairing: 'p-1', amount_micro: 10_000_000, destination: '…ab12', destination_ref: 'account-a' })
  assert.deepEqual(keep, { action: 'convert', pairing: 'p-1', amount_micro: 10_000_000 })
  assert.equal(confirmationHolds(withdraw, shown, 'p-1'), true)
  assert.equal(confirmationHolds(keep, shown, 'p-1'), true)
  // A refresh while it is open: another amount, another account, or a re-pairing.
  assert.equal(confirmationHolds(withdraw, { ...shown, withdrawable_micro: 12_000_000 }, 'p-1'), false)
  assert.equal(confirmationHolds(withdraw, { ...shown, destination: '…cd34' }, 'p-1'), false)
  // Two different Stripe accounts can share the same masked suffix.
  assert.equal(confirmationHolds(withdraw, { ...shown, destination_ref: 'account-b' }, 'p-1'), false)
  assert.equal(confirmationHolds(withdraw, shown, 'p-2'), false)
  assert.equal(confirmationHolds(keep, { ...shown, keepable_micro: 10_500_000 }, 'p-1'), false)
  assert.equal(confirmationHolds(keep, shown, 'p-2'), false)
  // An unrelated field changing leaves it open.
  assert.equal(confirmationHolds(withdraw, { ...shown, earned: '13.00' }, 'p-1'), true)
  assert.equal(confirmationHolds(null, shown, 'p-1'), false)
})

test('withdrawals require an opaque reference, never just a matching display suffix', () => {
  const ready = { connected: true, destination: '…ab12', withdraw_available: true }
  for (const destination_ref of [undefined, null, '', ' ']) {
    const html = render({ ...ready, destination_ref })
    assert.match(html, /<button[^>]*disabled=""[^>]*>Withdraw to Stripe/)
    assert.match(html, /could not provide the details needed/)
  }
  const html = render({ ...ready, destination_ref: 'account-a' })
  assert.match(html, /…ab12/)
  assert.doesNotMatch(html, /account-a/)
})

test('incomplete or imprecise amounts cannot be confirmed', () => {
  for (const amount of [undefined, null, 0, -1, 1.5, '100', 2 ** 53]) {
    const ready = { ...earnings, withdraw_available: true, destination_ref: 'account-a',
      keepable_micro: amount, withdrawable_micro: amount }
    assert.deepEqual(allowedActions(ready), { withdraw: false, convert: false })
  }
  assert.equal(confirmedMoney(8_004_000, 'usd'), '$8.004')
  assert.equal(confirmedMoney(1, 'usd'), '$0.000001')
  assert.equal(confirmedMoney(8_100_000, 'usd'), '$8.10')
})

test('an unsupported country shows cleared earnings, not a promise of an available payout', () => {
  const html = render({ country: 'BA', payouts_available: false, convert_available: false, keepable_micro: 0 })
  assert.match(html, /Cleared earnings/)
  assert.doesNotMatch(html, /Ready to withdraw|keep them as credits now/)
})

test('confirming a withdrawal says the shown amount is already net of debt and is sent whole', () => {
  // The service repays debt from cleared earnings, then sends exactly withdrawable_micro.
  const text = CONFIRM.withdraw('$10', '…ab12')
  assert.equal(text, 'Send $10 to your Stripe account (…ab12)? Any credits you owe are repaid from your cleared '
    + 'earnings first; this is what is left, and Stripe receives all of it. Stripe then pays it out to your bank on your schedule.')
  assert.doesNotMatch(text, /the rest|paid from it/)
  assert.doesNotMatch(CONFIRM.withdraw('$10', null), /\(/)
  // A conversion's amount is gross: the debt still comes out of it.
  assert.match(CONFIRM.convert('$10'), /Any credits you owe are paid from it first, and the rest is added/)
})
