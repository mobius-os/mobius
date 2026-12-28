import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import EarningsPanel, {
  allowedActions, checkAmount, confirmationHolds, confirmationTerms, confirmedMoney,
} from '../../components/SettingsView/EarningsPanel.jsx'

const earnings = {
  earned: '12.00', withdrawable: '10.00', keepable_micro: 10_000_000,
  withdrawable_micro: 10_000_000, recipient: null, withdraw_available: false, convert_available: true,
}
const BANK = { country: 'BA', currency: 'bam', ready: true }
const READY = { ...earnings, recipient: BANK, destination_ref: 'account-a', withdraw_available: true, payouts_available: true }
const render = fields => renderToStaticMarkup(createElement(EarningsPanel, {
  earnings: { ...earnings, ...fields }, currency: 'usd', pairing: 'p-1',
  payoutsUrl: 'https://www.mobius.you/account/payouts',
}))

for (const recipient of [null, BANK]) {
  test(`a country payouts do not reach offers no withdrawal (details: ${Boolean(recipient)})`, () => {
    const html = render({ country: 'BR', payouts_available: false, recipient })
    assert.match(html, /Payouts to Brazil are unavailable\. You can keep cleared earnings as credits now\./)
    assert.match(html, />Change country</)
    assert.doesNotMatch(html, /Set up payouts|>Withdraw<|Manage on mobius.you/)
    assert.match(html, /<button(?![^>]*disabled)[^>]*>Keep as credits<\/button>/)
  })
}

test('country code is the fallback when display names are unavailable', () => {
  const original = Intl.DisplayNames
  try {
    Intl.DisplayNames = undefined
    assert.match(render({ country: 'BR', payouts_available: false }), /Payouts to BR are unavailable/)
  } finally {
    Intl.DisplayNames = original
  }
})

test('payouts are set up on mobius.you, and say which bank they reach once they are', () => {
  const none = render()
  assert.match(none, /You don’t need a Stripe account/)
  assert.match(none, />Set up payouts</)
  assert.match(none, /<button[^>]*disabled=""[^>]*>Withdraw</)

  const ready = render(READY)
  assert.match(ready, /Withdrawals go to your bank account in Bosnia (?:&amp;|and) Herzegovina \(BAM\)\./)
  assert.match(ready, /<button(?![^>]*disabled)[^>]*>Withdraw</)
  assert.doesNotMatch(ready, /account-a|Set up payouts/)

  const unfinished = render({ ...READY, recipient: { ...BANK, ready: false } })
  assert.match(unfinished, /Not ready yet/)
  assert.match(unfinished, /<button[^>]*disabled=""[^>]*>Withdraw</)

  const unread = render({ ...READY, recipient: { ...BANK, ready: false }, stripe_unavailable: true })
  assert.match(unread, /could not be checked with Stripe just now/)
  assert.doesNotMatch(unread, /Not ready yet/)
})

test('a question left open is allowed only while the refreshed wallet still allows its move', () => {
  assert.deepEqual(allowedActions(READY), { withdraw: true, convert: true })
  // The owner changed country on mobius.you while the amount was being typed.
  assert.deepEqual(allowedActions({ ...READY, country: 'BR', payouts_available: false }),
    { withdraw: false, convert: true })
  assert.equal(allowedActions({ ...READY, recipient: null }).withdraw, false)
  assert.equal(allowedActions({ ...READY, withdraw_available: false }).withdraw, false)
  assert.equal(allowedActions({ ...READY, withdrawal_unresolved: true }).withdraw, false)
  assert.equal(allowedActions({ ...READY, quote: { payout_id: 'w' } }).withdraw, false)
  assert.equal(allowedActions({ ...READY, convert_available: false }).convert, false)
  assert.deepEqual(allowedActions(READY, 'convert'), { withdraw: false, convert: false })
  for (const destination_ref of [undefined, null, '', ' ']) {
    assert.equal(allowedActions({ ...READY, destination_ref }).withdraw, false)
  }
})

test('an open question holds only for the bank details, amount and pairing it showed', () => {
  const withdraw = confirmationTerms('withdraw', READY, 'p-1')
  const keep = confirmationTerms('convert', READY, 'p-1')
  assert.deepEqual(withdraw, { action: 'withdraw', pairing: 'p-1', destination_ref: 'account-a' })
  assert.deepEqual(keep, { action: 'convert', pairing: 'p-1', amount_micro: 10_000_000 })
  assert.equal(confirmationHolds(withdraw, READY, 'p-1'), true)
  assert.equal(confirmationHolds(keep, READY, 'p-1'), true)
  assert.equal(confirmationHolds(withdraw, { ...READY, destination_ref: 'account-b' }, 'p-1'), false)
  assert.equal(confirmationHolds(withdraw, READY, 'p-2'), false)
  assert.equal(confirmationHolds(keep, { ...READY, keepable_micro: 10_500_000 }, 'p-1'), false)
  assert.equal(confirmationHolds(keep, READY, 'p-2'), false)
  // An unrelated field changing, or more clearing meanwhile, leaves the amount being typed.
  assert.equal(confirmationHolds(withdraw, { ...READY, earned: '13.00', withdrawable_micro: 12_000_000 }, 'p-1'), true)
  assert.equal(confirmationHolds(null, READY, 'p-1'), false)
})

test('the typed amount is checked against the minimum and what is ready', () => {
  const wallet = { withdrawable_micro: 180_000_000, minimum_withdrawal_minor: 15_000 }
  for (const [text, minor] of [['150', 15_000], ['150.5', 15_050], ['150,50', 15_050], [' 180.00 ', 18_000]]) {
    assert.deepEqual(checkAmount(text, wallet, 'gbp'), { minor }, text)
  }
  for (const text of ['', 'abc', '-150', '1e3', '150.555', '1,500', '1.500,00', 'NaN']) {
    assert.match(checkAmount(text, wallet, 'gbp').problem, /Enter an amount/, text)
  }
  assert.equal(checkAmount('149.99', wallet, 'gbp').problem, 'The smallest withdrawal is £150.')
  assert.equal(checkAmount('180.01', wallet, 'gbp').problem, 'You have £180 ready to withdraw.')
  assert.match(checkAmount('0', { withdrawable_micro: 1_000_000 }, 'gbp').problem, /smallest/)
})

const QUOTE = { payout_id: 'w-1', send_minor: 15_000, fee_minor: 2_000, quote_version: 1,
  receive: { amount_minor: 34_123, currency: 'bam' } }

test('a quote shows the fee and what arrives, with only confirm and cancel', () => {
  const html = render({ ...READY, withdraw_available: false, quote: QUOTE,
    withdraw_unavailable_reason: 'confirm or cancel the withdrawal you were quoted first' })
  for (const words of ['\\$170\\.00<', '−\\$20\\.00<', '341\\.23 BAM', 'Nothing is sent until you confirm',
    'If your bank sends the money back later, Stripe keeps its \\$20\\.00 fee']) {
    assert.match(html, new RegExp(words))
  }
  assert.match(html, /<button(?![^>]*disabled)[^>]*>Confirm withdrawal</)
  assert.match(html, />Cancel</)
  assert.doesNotMatch(html, />Withdraw<|Keep as credits|quoted first/)
})

test('a quote without what the bank receives can only be cancelled', () => {
  for (const receive of [{ amount_minor: null, currency: null }, { amount_minor: 34_123, currency: null }, null, undefined]) {
    const html = render({ ...READY, withdraw_available: false, quote: { ...QUOTE, receive } })
    assert.match(html, /Your bank receives<.*?>Unknown</)
    assert.match(html, /it can’t be confirmed\. Nothing was sent/)
    assert.match(html, /<button(?![^>]*disabled)[^>]*>Cancel</)
    // What Stripe sends in the source currency is not what the bank receives.
    assert.doesNotMatch(html, /\$150|Confirm withdrawal<|Try again/)
  }
})

test('a quote whose fee could not be loaded can be tried again or cancelled, never confirmed', () => {
  const html = render({ ...READY, withdraw_available: false, quote: null,
    withdrawals: [{ id: 'w-1', status: 'quoted', amount_minor: 17_000, created_at: '2026-12-20T10:00:00Z' }] })
  assert.match(html, /fee could not be loaded\. Nothing was sent/)
  assert.match(html, />Try again</)
  assert.match(html, />Cancel</)
  assert.doesNotMatch(html, /Confirm withdrawal<|>Withdraw</)
})

test('recent withdrawals say where each one stands', () => {
  const row = (status, i) => ({ id: `w-${i}`, status, amount_minor: 17_000, fee_minor: 2_000, created_at: '2026-12-20T10:00:00Z',
    receive_amount_minor: 34_123, receive_currency: 'bam' })
  const html = render({ ...READY, withdrawals: ['quoted', 'returned', 'needs_review', 'canceled', 'sent'].map(row) })
  assert.match(html, /Withdrawal · Returned by your bank/)
  // Only a returned one names what came back, without the fee Stripe kept.
  assert.equal(html.split('$150.00 back in your earnings').length, 2)
  assert.match(html, /Withdrawal · Being checked by Möbius/)
  // The open quote is asked about above, and only the newest three are listed.
  assert.doesNotMatch(html, /Waiting for you|Withdrawal · Sent/)
  // What the bank receives is said only of money that went or is going there.
  assert.doesNotMatch(html, /341/)
  assert.match(render({ ...READY, withdrawals: [row('sent', 0)] }), /341\.23 BAM/)
})

test('a withdrawal the bank refused says why, and the newest asks for new details', () => {
  const row = (id, fields) => ({ id, status: 'returned', amount_minor: 17_000, fee_minor: 0, created_at: '2026-12-20T10:00:00Z', ...fields })
  const wrong = { bank_details_reason: 'The account number is wrong.' }
  const html = render({ ...READY, withdrawals: [row('b', wrong), row('a', { ...wrong, status: 'canceled' })] })
  assert.equal(html.split('The account number is wrong.').length, 3)
  assert.equal(html.split('Change your bank details before you withdraw again.').length, 2)
  // Returned without a fee, all of it is back.
  assert.match(html, /\$170\.00 back in your earnings/)
  assert.doesNotMatch(render({ ...READY, withdrawals: [row('b', { bank_details_reason: null })] }), /Change your bank details/)
})

test('earnings say what is owed and that it comes out first', () => {
  const owing = { owed_micro: 1_380_000, owed: '1.38' }
  const html = render({ ...READY, ...owing })
  assert.match(html, /You owe<[\s\S]*never out of your bank[\s\S]*−\$1\.38</)
  assert.match(render({ ...owing, convert_available: false }), /When it does, the \$1\.38 you owe comes out first/)
  assert.doesNotMatch(render({ ...READY, owed_micro: 0, owed: '0.00' }), /owe/)
  assert.doesNotMatch(render(READY), /You owe/)
})

test('incomplete or imprecise amounts cannot be confirmed', () => {
  for (const amount of [undefined, null, 0, -1, 1.5, '100', 2 ** 53]) {
    const ready = { ...READY,
      keepable_micro: amount, withdrawable_micro: amount }
    assert.deepEqual(allowedActions(ready), { withdraw: false, convert: false })
  }
  assert.equal(confirmedMoney(8_004_000, 'usd'), '$8.004')
  assert.equal(confirmedMoney(1, 'usd'), '$0.000001')
  assert.equal(confirmedMoney(8_100_000, 'usd'), '$8.10')
})

test('an unsupported country shows cleared earnings, not a promise of an available payout', () => {
  const html = render({ country: 'BR', payouts_available: false, convert_available: false, keepable_micro: 0 })
  assert.match(html, /Cleared earnings/)
  assert.doesNotMatch(html, /Ready to withdraw|keep them as credits now/)
})
