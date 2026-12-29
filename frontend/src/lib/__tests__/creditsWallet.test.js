/* The Credits page for a paired Möbius: the wallet apps spend from, and its history. */

import test from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { InfiniteQueryObserver, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import WalletSection, { ActivityRow, WalletBuyForm, WalletConnect } from '../../components/SettingsView/WalletSection.jsx'
import ModelCredit, { AddModelCredit } from '../../components/SettingsView/ModelCredit.jsx'
import ActivityWindow, { RecentActivity } from '../../components/SettingsView/ActivityWindow.jsx'
import { creditsMoney } from '../creditsMoney.js'
import { ACTIVITY_KEY, activityHistory, loadOlderActivity, restartHistory } from '../creditsActivity.js'
import {
  fundingChoices, fundingOutcome, modelRate,
  activityAmount, activityDays, activityLabel, activityTime, canReconnect, checkoutPage, creditsSection,
  earningsMoney, keepQuestion, openStripeWindow, payoutErrorUncertain, payoutOutcome, receivedMoney, sentence, settleTopup, showsActivity, showsCreditsRow, termsFor,
  walletGlance,
} from '../creditsWallet.js'

const SUMMARY = {
  mode: 'customer',
  service_host: 'www.mobius.you',
  balance: { balance: '2.25', available: '2.25', state: 'healthy', currency: 'gbp' },
}
const TERMS = { currency: 'usd', amounts_cents: [500, 1000], waiver_required: true, stripe_mode: 'test' }

const render = props => renderToStaticMarkup(createElement(WalletSection, {
  summary: SUMMARY, terms: TERMS, ...props,
}))

test('the wallet balance is the headline and names where it is kept', () => {
  const html = render({})
  assert.match(html, /£2\.25 in credits available/)
  assert.match(html, /Kept by www\.mobius\.you/)
  // Amounts open under the balance only once Add credits is pressed.
  assert.match(html, /<button[^>]*aria-expanded="false"[^>]*>Add credits/)
  assert.doesNotMatch(html, /\$5/)
})

test('the iPhone app shows the wallet without offering credits for sale', () => {
  const html = render({ forSale: false })
  assert.match(html, /£2\.25 in credits available/)
  assert.doesNotMatch(html, /Add credits/)
  const connect = forSale => renderToStaticMarkup(createElement(WalletConnect, { forSale }))
  assert.match(connect(true), /to buy and use them here/)
  assert.match(connect(false), />Connect credits</)
  assert.doesNotMatch(connect(false), /buy/i)
})

test('adding credits offers the service amounts, the test-mode note and the waiver', () => {
  const html = renderToStaticMarkup(createElement(WalletBuyForm, {
    terms: TERMS, busy: false, onBuy: () => {}, onCancel: () => {},
  }))
  assert.match(html, /\$5/)
  assert.match(html, /\$10/)
  assert.match(html, /test mode — no real money moves/)
  assert.match(html, /name="waiver"/)
  assert.match(html, /lose my right to cancel/)
  assert.match(html, />Buy \$5 of credits</)
  assert.match(html, />Cancel</)
})

test('a paid app run shows in recent activity with who was paid', () => {
  const html = renderToStaticMarkup(createElement(ActivityRow, { when: '15:25', entry: {
    id: 't1', at: '2026-11-03T15:25:58Z', kind: 'app_call', amount: '-0.50',
    description: 'Used ana/prompts/run-659eab7c',
  }, currency: 'gbp' }))
  assert.match(html, /Paid @ana in prompts/)
  assert.match(html, /−£0\.50/)
  assert.doesNotMatch(html, /wallet-activity__icon--in/)
})

test('recent activity is a scrolling window of the whole history, grouped by day, top-ups marked', () => {
  const client = new QueryClient()
  const at = d => new Date(2026, 10, d, 12).toISOString()
  client.setQueryData([ACTIVITY_KEY, 'p1'], {
    pageParams: [null],
    pages: [{ next_cursor: 'c', transactions: [
      { id: 'a', at: at(10), kind: 'topup', amount: '5.00', description: 'Bought credits' },
      { id: 'b', at: at(10), kind: 'app_call', amount: '-0.10', description: 'Used ana/prompts/run' },
      { id: 'c', at: at(9), kind: 'app_call', amount: '-5.00', description: 'Used ana/prompts/run' },
    ] }],
  })
  const window = renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(ActivityWindow, { pairing: 'p1', currency: 'gbp' })))
  assert.match(window, /class="settings-list wallet-window"/)
  assert.equal((window.match(/class="wallet-day__title"/g) || []).length, 2)
  assert.equal((window.match(/<li class="settings-item"/g) || []).length, 3)
  assert.match(window, /wallet-activity__icon--in/)
  assert.match(window, /\+£5\.00/)
  // More history exists, so the window watches for the end of its scroll.
  assert.match(window, /wallet-activity__sentinel/)

  assert.match(renderToStaticMarkup(createElement(RecentActivity, null, createElement('div', null, 'history'))),
    /Recent activity[^]*history/)
  assert.doesNotMatch(render(), /Recent activity/)
})

/**
 * A credits service holding `pages` pages of history, 50 lines each, that
 * pages with `next_cursor`. `reads` lists every history request; `failFrom`
 * makes reads of that page and later ones fail; `name` marks its lines.
 */
function stubHistory(t, { pages = 3, failFrom = Infinity } = {}) {
  const service = { reads: [], name: 'credits' }
  const realFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = realFetch })
  globalThis.fetch = async url => {
    const before = new URL(String(url), 'http://localhost').searchParams.get('before')
    const page = before ? Number(before.slice(1)) : 0
    service.reads.push(page)
    if (page >= failFrom) {
      return new Response(JSON.stringify({ detail: 'service unavailable' }), { status: 503 })
    }
    const transactions = [{
      id: `t${page}`, at: new Date(2026, 10, 10 - page, 12).toISOString(),
      kind: 'topup', amount: '5.00', description: `Bought ${service.name} ${page}`,
    }]
    return new Response(JSON.stringify({ transactions, next_cursor: page + 1 < pages ? `p${page + 1}` : null }), {
      headers: { 'Content-Type': 'application/json' },
    })
  }
  return service
}

async function openHistory(client, pairing = 'p1') {
  const observer = new InfiniteQueryObserver(client, activityHistory(pairing))
  const close = observer.subscribe(() => {})
  await client.getQueryCache().find({ queryKey: [ACTIVITY_KEY, pairing] }).promise
  return { observer, close }
}

const quietClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } })

test('a changed balance reads the history again from its newest page, however far it was scrolled', async t => {
  const service = stubHistory(t, { pages: 4 })
  const client = quietClient()
  const { observer, close } = await openHistory(client)
  await observer.fetchNextPage()
  await observer.fetchNextPage()
  assert.deepEqual(service.reads, [0, 1, 2])

  await restartHistory(client, 'p1')
  // One request, not one per page scrolled in; scrolling on resumes from there.
  assert.deepEqual(service.reads, [0, 1, 2, 0])
  assert.equal(observer.getCurrentResult().data.pages.length, 1)
  assert.equal(observer.getCurrentResult().hasNextPage, true)
  close()
})

test('scrolling to older activity cannot cancel the post-payout refresh', async t => {
  const service = stubHistory(t)
  const client = quietClient()
  const { observer, close } = await openHistory(client)
  t.after(close)
  const { fetchNextPage } = observer.getCurrentResult()
  const read = globalThis.fetch
  const started = Promise.withResolvers()
  const release = Promise.withResolvers()
  globalThis.fetch = async (...args) => {
    started.resolve()
    await release.promise
    return read(...args)
  }
  service.name = 'updated'
  const refresh = restartHistory(client, 'p1')
  await started.promise
  // An intersection callback queued before the refresh can arrive during it.
  const scroll = loadOlderActivity(fetchNextPage)
  release.resolve()
  await Promise.all([refresh, scroll])
  assert.equal(observer.getCurrentResult().data.pages[0].transactions[0].description, 'Bought updated 0')
  assert.deepEqual(service.reads, [0, 0])
  await loadOlderActivity(fetchNextPage)
  assert.deepEqual(service.reads, [0, 0, 1])
})

test('closing the Credits page drops the history, so reopening reads only the newest page', async t => {
  const service = stubHistory(t, { pages: 4 })
  const client = quietClient()
  const first = await openHistory(client)
  await first.observer.fetchNextPage()
  await first.observer.fetchNextPage()
  first.close()
  await new Promise(resolve => setTimeout(resolve, 5))
  assert.equal(client.getQueryData([ACTIVITY_KEY, 'p1']), undefined)

  service.reads.length = 0
  const again = await openHistory(client)
  assert.deepEqual(service.reads, [0])
  again.close()
})

test('another credits service shows its own history, and the last one\'s is dropped', async t => {
  const service = stubHistory(t, { pages: 2 })
  const client = quietClient()
  const { observer, close } = await openHistory(client, 'p-old')
  service.name = 'elsewhere'
  observer.setOptions(activityHistory('p-new'))
  await client.getQueryCache().find({ queryKey: [ACTIVITY_KEY, 'p-new'] }).promise
  await new Promise(resolve => setTimeout(resolve, 5))
  const lines = observer.getCurrentResult().data.pages.flatMap(page => page.transactions)
  assert.deepEqual(lines.map(line => line.description), ['Bought elsewhere 0'])
  assert.equal(client.getQueryData([ACTIVITY_KEY, 'p-old']), undefined)
  close()
})

test('a failed older page waits for Try again instead of retrying in a loop', async t => {
  stubHistory(t, { pages: 3, failFrom: 1 })
  const client = quietClient()
  const { observer, close } = await openHistory(client)
  await observer.fetchNextPage()
  assert.equal(observer.getCurrentResult().isFetchNextPageError, true)
  const window = renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(ActivityWindow, { pairing: 'p1' })))
  // The lines already read stay; the end of the window is no longer watched.
  assert.match(window, /Bought credits/)
  assert.match(window, /More activity could not be loaded/)
  assert.match(window, />Try again</)
  assert.doesNotMatch(window, /wallet-activity__sentinel/)
  close()
})

test('the full history groups under day headings, newest first, one group per day across pages', () => {
  const now = new Date(2026, 10, 12, 13, 0)
  const at = (d, h) => new Date(2026, 10, d, h).toISOString()
  const days = activityDays([
    { id: 'a', at: at(12, 9) }, { id: 'b', at: at(12, 8) },
    { id: 'c', at: at(11, 20) },
    { id: 'd', at: at(9, 15) }, { id: 'e', at: at(9, 14) },
    { id: 'f', at: new Date(2025, 11, 30, 8).toISOString() },
  ], now, 'en-GB')
  assert.deepEqual(days.map(day => day.label), ['Today', 'Yesterday', '9 November', '30 December 2025'])
  assert.deepEqual(days.map(day => day.entries.map(e => e.id).join('')), ['ab', 'c', 'de', 'f'])
  assert.match(activityTime(at(9, 15), 'en-GB'), /^15:00$/)
})

test('the account page row shows the spendable balance, a debt, or that credits are not connected', () => {
  assert.deepEqual(walletGlance(SUMMARY), { kind: 'balance', figure: '£2.25' })
  assert.deepEqual(walletGlance({
    ...SUMMARY, balance: { balance: '0.00', available: '0.00', owed_micro: 1_250_000, owed: '1.25', currency: 'gbp' },
  }), { kind: 'owed', figure: '£1.25' })
  assert.deepEqual(walletGlance({ mode: 'unpaired', can_pair_with_account: true }), { kind: 'unconnected' })
  // Nothing trustworthy to show: still loading, unreadable, or no credits here.
  assert.equal(walletGlance(undefined), null)
  assert.equal(walletGlance({ mode: 'customer', error: { message: 'Offline' } }), null)
  assert.equal(walletGlance({ mode: 'unknown' }), null)
})

test('the account page keeps its Credits row when the wallet could not be read, so the Credits page can say why', () => {
  assert.equal(showsCreditsRow(SUMMARY), true)
  assert.equal(showsCreditsRow({ mode: 'unpaired', can_pair_with_account: true }), true)
  assert.equal(showsCreditsRow({ mode: 'unknown' }), true)
  // A Möbius without credits shows none; nor does one still reading them.
  assert.equal(showsCreditsRow({ mode: 'unpaired', can_pair_with_account: false }), false)
  assert.equal(showsCreditsRow(null), false)
})

test('without the service terms no amounts are offered', () => {
  assert.doesNotMatch(render({ terms: null }), /Buy |Add credits/)
  assert.match(render({}), /Add credits/)
})

test('settings offers one-tap connect only to an unpaired Möbius launched from mobius.you', () => {
  assert.equal(creditsSection(SUMMARY), 'wallet')
  assert.equal(creditsSection({ ...SUMMARY, can_pair_with_account: true }), 'wallet')
  assert.equal(creditsSection({ mode: 'unpaired', can_pair_with_account: true }), 'connect')
  assert.equal(creditsSection({ mode: 'unpaired', can_pair_with_account: false }), null)
  // A server from before one-tap pairing does not say, so it is not offered.
  assert.equal(creditsSection({ mode: 'unpaired' }), null)
  assert.equal(creditsSection(null), null)
})

test('the connect card says why a connection was refused and holds while connecting', () => {
  const idle = renderToStaticMarkup(createElement(WalletConnect, {}))
  assert.match(idle, />Connect credits</)
  assert.doesNotMatch(idle, /role="alert"/)
  const busy = renderToStaticMarkup(createElement(WalletConnect, {
    busy: true, refusal: 'mobius.you could not connect your credits just now.',
  }))
  assert.match(busy, /Connecting…/)
  assert.match(busy, /disabled=""/)
  assert.match(busy, /role="alert">mobius\.you could not connect your credits just now\.</)
})

test('a wallet whose key the service refuses offers to reconnect through mobius.you', () => {
  const refused = {
    mode: 'customer', service_host: 'www.mobius.you', balance: null, can_pair_with_account: true,
    error: { code: 'key_refused', message: "The credits service refused this installation's key. It may have been revoked." },
  }
  assert.equal(canReconnect(refused), true)
  assert.equal(canReconnect({ ...refused, error: { code: 'invalid_api_key', message: 'no' } }), true)
  // A key that may still work is never replaced, and a self-hosted Möbius cannot ask.
  assert.equal(canReconnect({ ...refused, error: { code: '', message: 'Could not reach www.mobius.you.' } }), false)
  assert.equal(canReconnect({ ...refused, can_pair_with_account: false }), false)
  assert.equal(canReconnect({ ...refused, can_pair_with_account: undefined }), false)
  assert.equal(canReconnect(SUMMARY), false)

  const html = render({ summary: refused, terms: null })
  assert.match(html, /may have been revoked/)
  assert.match(html, />Reconnect credits</)
  assert.match(render({ summary: refused, terms: null, busy: true }), /disabled=""[^>]*>Connecting…</)
  assert.doesNotMatch(render({ summary: { ...refused, can_pair_with_account: false }, terms: null }), /Reconnect/)
  assert.doesNotMatch(render({}), /Reconnect/)
})

test('activity labels fall back to the service wording', () => {
  assert.equal(activityLabel({ kind: 'topup', description: 'Bought credits (test payment)' }), 'Bought credits')
  assert.equal(activityLabel({ kind: 'other', description: 'Moved' }), 'Moved')
})

test('one event is one line of activity, named by what it did to the owner', () => {
  const line = (bucket, kind, amount_micro, amount, description = '') => ({ bucket, kind, amount_micro, amount, description })
  const cases = [
    // Kept earnings, a held payment and a paid debt are each written twice.
    [line('balance', 'kept_as_credits', 8_000_000, '8.00'), 'Kept earnings as credits', '+£8.00', 'in'],
    [line('earnings', 'kept_as_credits', -8_000_000, '-8.00')],
    [line('balance', 'dispute_hold', -5_000_000, '-5.00', 'Payment disputed; credits held'), 'Payment disputed; credits held', '−£5.00', 'out'],
    [line('held', 'dispute_hold', 5_000_000, '5.00')],
    [line('balance', 'dispute_released', 5_000_000, '5.00'), 'Held credits returned', '+£5.00', 'in'],
    [line('held', 'dispute_released', -5_000_000, '-5.00')],
    [line('balance', 'debt_repaid', -1_250_000, '-1.25'), 'Paid toward what you owed', '−£1.25', 'out'],
    [line('debt', 'debt_repaid', -1_250_000, '-1.25')],
    // A debt is never money coming in, and held credits left when they were held.
    [line('debt', 'topup_refunded', 1_250_000, '1.25'), 'Owed after a refund or lost dispute', '£1.25', ''],
    [line('debt', 'refund_failed', -1_250_000, '-1.25'), 'Debt reduced', '£1.25', ''],
    [line('held', 'dispute_lost', -5_000_000, '-5.00'), 'Dispute lost, held credits taken', '£5.00', ''],
    [line('earnings', 'sale', 320_000, '0.32', 'Sold ana/prompts/run'), 'Sale in prompts', '+£0.32', 'in'],
    // Less than a cent is not nothing.
    [line('earnings', 'sale', 4_000, '0.00', 'Sold ana/prompts/run'), 'Sale in prompts', '+£0.004', 'in'],
  ]
  for (const [entry, label, text, way] of cases) {
    assert.equal(showsActivity(entry), label !== undefined, `${entry.bucket} ${entry.kind}`)
    if (!label) continue
    assert.equal(activityLabel(entry), label)
    assert.deepEqual(activityAmount(entry, 'gbp'), { text, way }, label)
  }
})

test('the wallet says what is owed or on hold, why, and what it stops', () => {
  const wallet = balance => render({ summary: { ...SUMMARY, balance: { balance: '0.00', available: '0.00', currency: 'gbp', ...balance } } })
  const owed = wallet({ owed_micro: 1_380_000, owed: '1.38', restriction: 'credits are owed' })
  assert.match(owed, /You owe £1\.38/)
  assert.match(owed, /refunded or disputed after its credits were used/)
  assert.doesNotMatch(owed, /on hold/)

  const held = wallet({ held_micro: 20_000_000, held: '20.00', owed_micro: 0, owed: '0.00', restriction: 'disputed' })
  assert.match(held, /£20\.00 on hold/)
  assert.match(held, /you can’t use credits or withdraw/)
  assert.match(held, /£0\.00 in credits available/)
  // Disputed, but its credits were spent already: nothing is held.
  assert.match(wallet({ held_micro: 0, held: '0.00', restriction: 'disputed' }), /A card payment is disputed/)

  // Clear, or an older service that says none of this.
  for (const clear of [{ held_micro: 0, owed_micro: 0, restriction: null }, {}]) {
    assert.doesNotMatch(wallet(clear), /owe|on hold|disputed/)
  }
})

test('keeping earnings never promises that all of it can be spent', () => {
  // A refund after the wallet was read may leave a debt the question can't show.
  assert.match(keepQuestion('£8.00', ''), /^Turn £8\.00 of earnings into credits\? Anything you owe is paid first, and only what is left /)
  assert.match(keepQuestion('£8.00', '£1.38'), /Anything you owe \(£1\.38 now\) is paid first/)
})

test('buying while owing says the debt comes out first', () => {
  const form = owed => renderToStaticMarkup(createElement(WalletBuyForm, {
    terms: { currency: 'gbp', amounts_cents: [500] }, owed, busy: false, onBuy: () => {}, onCancel: () => {},
  }))
  assert.match(form('£1.38'), /The £1\.38 you owe comes out of it first\./)
  assert.doesNotMatch(form(''), /owe/)
})

test('settling stops at the first settled status and survives a failed read', async () => {
  const answers = [new Error('busy'), { status: 'pending' }, { status: 'paid' }, { status: 'never read' }]
  let reads = 0
  const status = await settleTopup('t', async () => {
    const answer = answers[reads++]
    if (answer instanceof Error) throw answer
    return answer
  }, { sleep: async () => {} })
  assert.equal(status, 'paid')
  assert.equal(reads, 3)
})

test('an unsettled purchase reports pending rather than failure', async () => {
  const status = await settleTopup('t', async () => ({ status: 'pending' }), { attempts: 2, sleep: async () => {} })
  assert.equal(status, 'pending')
})

/** A browser whose window.open returns `popup`, for one test. */
function withWindowOpen(t, popup) {
  const before = Object.getOwnPropertyDescriptor(globalThis, 'window')
  globalThis.window = { open: () => popup }
  t.after(() => {
    if (before) Object.defineProperty(globalThis, 'window', before)
    else delete globalThis.window
  })
}

test('the Stripe window cannot reach back into Möbius', t => {
  const popup = { opener: {}, document: { title: '', body: {} } }
  withWindowOpen(t, popup)
  assert.equal(openStripeWindow(), popup)
  assert.equal(popup.opener, null)
})

test('a blocked Stripe window is reported, not written into', t => {
  withWindowOpen(t, null)
  assert.equal(openStripeWindow(), null)
})

test('only an https Stripe Checkout address is ever opened', () => {
  const stripe = 'https://checkout.stripe.com/c/pay/cs_test_a1#fid=x'
  assert.equal(checkoutPage(stripe), stripe)
  for (const address of [
    'javascript:alert(1)', 'data:text/html,x', 'http://checkout.stripe.com/c', '', null, undefined,
    'https://checkout.stripe.com.evil.test/c', 'https://evil.test/checkout.stripe.com',
    'https://connect.stripe.com/c', 'https://user@checkout.stripe.com/c',
    'https://checkout.stripe.com:8443/c',
  ]) {
    assert.equal(checkoutPage(address), null, String(address))
  }
})

test('purchase terms show only under the pairing they were read with', () => {
  const terms = { ...TERMS, pairing: 'p-old' }
  assert.equal(termsFor(terms, { mode: 'customer', pairing: 'p-old' }), terms)
  // Paired again: the old service's currency, amounts and waiver are gone.
  assert.equal(termsFor(terms, { mode: 'customer', pairing: 'p-new' }), null)
  assert.equal(termsFor(terms, { mode: 'unpaired', pairing: null }), null)
  assert.equal(termsFor({ ...TERMS }, { mode: 'customer', pairing: undefined }), null)
  assert.equal(termsFor(null, { mode: 'customer', pairing: 'p-old' }), null)
})

test('the wallet uses shared Settings groups, rows, badges and buttons', () => {
  const html = render({ summary: { ...SUMMARY, balance: { balance: '0.00', available: '0.00', owed_micro: 1_250_000, owed: '1.25', currency: 'gbp' } } })
  for (const className of ['settings-group', 'settings-group__title', 'settings-list',
    'settings-item', 'settings-item__trail', 'settings-badge--warning', 'settings__btn']) {
    assert.ok(html.includes(className), className)
  }
  assert.doesNotMatch(html, /settings__section/)
  assert.match(html, /Credits wallet/)
  assert.match(html, /Pays for apps that charge per use/)
  assert.match(html, /You owe £1\.25</)
  assert.match(html, /Add credits/)
})

test('wallet notices, refusals and unavailable balances remain readable', () => {
  assert.match(render({ summary: { error: { message: 'Offline' } } }), /Offline/)
  for (const notice of ['checking', 'paid', 'late', 'paused']) {
    assert.match(render({ notice }), /role="status"/)
  }
  const refused = render({ refusal: 'Please accept the cancellation terms first.' })
  assert.match(refused, /role="alert"/)
  assert.match(refused, /Please accept/)
})

test('a browser refusing opener access cannot throw or leave an unsafe window', t => {
  let closed = false
  const popup = { set opener(_value) { throw new Error('denied') }, close() { closed = true } }
  withWindowOpen(t, popup)
  assert.equal(openStripeWindow(), null)
  assert.equal(closed, true)
})

test('settlement cancellation stops before the next read', async () => {
  const controller = new AbortController()
  let reads = 0
  const status = await settleTopup('t', async () => {
    reads += 1
    return { status: 'pending' }
  }, { signal: controller.signal, sleep: async () => { controller.abort() } })
  assert.equal(status, 'pending')
  assert.equal(reads, 1)
})

const EARNINGS = {
  recipient: null, stripe_unavailable: false, destination: null,
  earned: '12.50', withdrawable: '8.00', keepable_micro: 8_004_000, hold_days: 120,
  withdraw_available: false, withdraw_unavailable_reason: 'set up your payout details first',
  withdrawal_unresolved: false, convert_available: true,
}
const BANK = { country: 'DE', currency: 'eur', ready: true }
const withEarnings = (earnings, props) => render({
  summary: { ...SUMMARY, balance: { ...SUMMARY.balance, currency: 'usd' }, earnings }, ...props,
})

const PAYOUTS = 'https://www.mobius.you/account/payouts'

test('earnings show what was earned and how to start withdrawing', () => {
  const html = withEarnings(EARNINGS, { earnings: { payoutsUrl: PAYOUTS } })
  assert.match(html, /Earnings/)
  assert.match(html, /\$12\.50/)
  assert.match(html, /\$8\.00</)
  assert.match(html, /held for 120 days/)
  // Payout details are set up on mobius.you, signed in, never from here.
  assert.match(html,
    /<a class="settings__btn settings__btn--sm" href="https:\/\/www\.mobius\.you\/account\/payouts" target="_blank" rel="noopener noreferrer">Set up payouts<\/a>/)
  assert.match(html, /Withdrawing: Set up your payout details first\./)
})

test('a paired service that is not mobius.you is named by its host, with no sign-in link', () => {
  // Only the earnings panel: the wallet above names its own host.
  const panel = markup => markup.slice(markup.indexOf('credits-earnings-title'))
  const html = panel(withEarnings(EARNINGS, { earnings: { serviceHost: 'credits.example.net' } }))
  assert.match(html, /Set up your payout details with the credits service at credits\.example\.net\./)
  assert.doesNotMatch(html, /mobius\.you|signed in|<a /)
  assert.doesNotMatch(html, /Set up payouts/)

  const linked = panel(withEarnings({ ...EARNINGS, recipient: BANK },
    { earnings: { serviceHost: 'credits.example.net' } }))
  assert.doesNotMatch(linked, /mobius\.you|<a /)
})

test('payout details that are ready take a withdrawal and are managed on mobius.you', () => {
  const html = withEarnings({
    ...EARNINGS, recipient: BANK, withdraw_available: true, withdrawable_micro: 8_000_000,
    withdraw_unavailable_reason: null, destination_ref: 'account-a',
  }, { earnings: { pairing: 'p-old' } })
  assert.match(html, /Withdrawals go to your bank account in Germany \(EUR\)\./)
  // Managing them sits under the Payouts row, opened like Railway's.
  assert.match(html, /<button[^>]*aria-expanded="false"[^>]*aria-controls="credits-earnings-payouts"/)
  assert.match(html, /settings-badge--success[^>]*>Ready/)
  assert.match(html, /<button(?![^>]*disabled)[^>]*class="settings__btn settings__btn--sm"[^>]*>Withdraw</)
})

for (const [status, reason] of [
  ['pending', 'a withdrawal is still being sent'],
  ['pending', 'credits are owing; the debt must be paid before this withdrawal can be sent'],
  ['needs_review', 'a withdrawal is held for a person at Möbius to check with Stripe; it is usually settled within two working days'],
]) {
  test(`an open withdrawal says where it stands and offers only a check (${reason})`, () => {
    const html = withEarnings({
      ...EARNINGS, recipient: BANK, withdrawal_status: status, withdrawable_micro: 8_000_000,
      withdraw_available: false, withdrawal_unresolved: true, withdraw_unavailable_reason: reason,
    })
    assert.ok(html.includes(`Withdrawing: ${reason[0].toUpperCase()}${reason.slice(1)}.`))
    assert.match(html, /<button(?![^>]*disabled)[^>]*>Check withdrawal/)
    assert.doesNotMatch(html, />Withdraw</)
  })
}

test('with nothing cleared there is nothing to withdraw or keep', () => {
  const html = withEarnings({ ...EARNINGS, withdrawable: '0.00', convert_available: false })
  assert.match(html, /Nothing has cleared the hold yet/)
  assert.match(html, /<button[^>]*disabled=""[^>]*>Keep as credits/)
})

test('a wallet without earnings or payout access shows neither an earnings panel nor a retry', () => {
  assert.doesNotMatch(render(), /Earnings|Check again/)
  const chargeOnly = render({ summary: { ...SUMMARY, earnings: null, error: null } })
  assert.doesNotMatch(chargeOnly, /Earnings|Check again/)
})

test('payout outcomes say where the money went or that it is safe', () => {
  const answer = { receive_amount_minor: 34_123, receive_currency: 'bam', quote: null }
  assert.deepEqual(payoutOutcome('confirm', { ...answer, status: 'sent' }, 'gbp'),
    { provisional: false, text: '341.23 BAM is on its way to your bank.' })
  const pending = payoutOutcome('confirm', { ...answer, status: 'pending' }, 'gbp')
  assert.equal(pending.provisional, true)
  assert.match(pending.text, /money is safe/)
  const review = payoutOutcome('confirm', { ...answer, status: 'needs_review' }, 'gbp')
  assert.equal(review.provisional, true)
  assert.match(review.text, /person at Möbius/)
  assert.deepEqual(payoutOutcome('cancel', { ...answer, status: 'canceled' }, 'gbp'),
    { provisional: false, text: 'Withdrawal cancelled. The money is back in your earnings.' })
  assert.match(payoutOutcome('confirm', { ...answer, status: 'canceled' }, 'gbp').text, /was not sent/)
  assert.match(payoutOutcome('confirm', { ...answer, status: 'returned' }, 'gbp').text, /bank returned.*less Stripe’s fee/)
})

test('a quote sends nothing: a first one shows itself, and a replacement asks again', () => {
  assert.deepEqual(payoutOutcome('quote', { payout_id: 'w-1' }, 'gbp'), { provisional: true, text: null })
  const replaced = payoutOutcome('confirm', { status: 'quoted', quote: { payout_id: 'w-1', quote_version: 2 } }, 'gbp')
  assert.equal(replaced.provisional, false)
  assert.match(replaced.text, /nothing was sent.*confirm again/)
})

test('a receipt without a readable amount never states one', () => {
  for (const amount of [undefined, null, '', 'NaN', 'abc', '-8.00', '8.00.1', {}, '1e3']) {
    const sent = payoutOutcome('confirm', { status: 'sent', receive_amount_minor: amount, receive_currency: 'bam' }, 'usd').text
    assert.equal(sent, 'Your withdrawal is on its way to your bank.', String(amount))
    const kept = payoutOutcome('convert', { status: 'done', amount }, 'usd').text
    assert.equal(kept, 'Your earnings became credits, after paying off any credits you owed.')
  }
})

test('any answer that does not say what happened is unknown, not a failure', () => {
  for (const result of [{}, null, undefined, { status: '' }, { status: 'processing', amount: '8.00' }]) {
    for (const action of ['confirm', 'cancel', 'convert']) {
      const outcome = payoutOutcome(action, result, 'gbp')
      assert.equal(outcome.provisional, true)
      assert.doesNotMatch(outcome.text, /unchanged|did not go through|on its way|of earnings became credits/)
      assert.match(outcome.text, /could not confirm/)
    }
  }
  assert.match(payoutOutcome('confirm', {}, 'gbp').text, /checking never starts another/)
})

test('received amounts use the bank currency’s own minor unit', () => {
  for (const [amount, currency, text] of [
    [34_123, 'bam', '341.23 BAM'], [12_000, 'gbp', '£120.00'], [12_345, 'jpy', '12345 JPY'],
    [500, 'mga', '500 MGA'], [12_345, 'kwd', '12.345 KWD'], [null, 'bam', ''], [1.5, 'bam', ''], [100, null, ''],
  ]) assert.equal(receivedMoney(amount, currency), text)
})

test('a payout request lost on the way is uncertain; a refusal is definite', () => {
  const error = (status, code) => Object.assign(new Error('x'), { status, code })
  for (const lost of [new TypeError('Failed to fetch'), Object.assign(new Error('t'), { name: 'TimeoutError' }),
    error(502), error(503), error(504), error(500, 'internal')]) {
    assert.equal(payoutErrorUncertain(lost), true, String(lost?.status))
  }
  for (const refused of [error(409, 'pairing_changed'), error(409), error(422), error(400), error(403),
    error(502, 'payouts_unsupported'), error(503, 'withdrawal_refused')]) {
    assert.equal(payoutErrorUncertain(refused), false, `${refused.status} ${refused.code}`)
  }
})

test('a conversion never promises its whole amount as spendable while credits may be owed', () => {
  // The service pays debt out of a conversion first; its receipt names the gross amount.
  const { text } = payoutOutcome('convert', { status: 'done', amount: '8.004' }, 'usd')
  assert.equal(text, '$8.00 of earnings became credits, after paying off any credits you owed.')
  assert.doesNotMatch(text, /you can spend/)
})

test('credit amounts read in the service currency and reasons read as sentences', () => {
  assert.equal(earningsMoney('12.50', 'usd'), '$12.50')
  assert.equal(earningsMoney('3', 'gbp'), '£3.00')
  assert.equal(earningsMoney('8.004', 'usd'), '$8.00')
  // Half cents round up from the digits as written, never through a float.
  assert.equal(earningsMoney('1.005', 'usd'), '$1.01')
  assert.equal(earningsMoney('1.015', 'usd'), '$1.02')
  assert.equal(earningsMoney('1.0049', 'usd'), '$1.00')
  assert.equal(earningsMoney(1_005_000 / 1_000_000, 'usd'), '$1.01')
  assert.equal(sentence('stripe is still checking your account'), 'Stripe is still checking your account.')
  assert.equal(sentence('the smallest withdrawal is $1.00'), 'The smallest withdrawal is $1.00.')
  assert.equal(sentence(''), '')
})

test('a credits figure carries the ledger currency, and no figure shows nothing', () => {
  assert.equal(creditsMoney('12.50', 'gbp'), '£12.50')
  assert.equal(creditsMoney('-3.20', 'usd'), '-$3.20')
  assert.equal(creditsMoney('4', 'chf'), '4 chf')
  assert.equal(creditsMoney('7.10', null), '7.10')
  assert.equal(creditsMoney(undefined, 'gbp'), '')
  assert.equal(creditsMoney('', 'gbp'), '')
})

// ── Using credits for Möbius models ────────────────────────────────────────

const FUNDS_MODELS = { ...TERMS, currency: 'gbp', creator_market_enabled: false,
  model_funding: { available: true, usd_per_credit: '1.25' } }
const RICH = { ...SUMMARY, balance: { ...SUMMARY.balance, available: '7.25', available_micro: 7_250_000 } }

const model = (credits, units = 1_500_000, funding = null) => renderToStaticMarkup(createElement(ModelCredit, {
  units, funding, credits: credits && { balance: RICH.balance, terms: FUNDS_MODELS, onOpen: () => {}, ...credits },
}))
const adding = (balance, props) => renderToStaticMarkup(createElement(AddModelCredit, {
  ...props,
  credits: { balance: balance && { ...RICH.balance, ...balance }, terms: FUNDS_MODELS },
}))

test('model credit is added to from credits, beside what is left of it', () => {
  const html = model({})
  assert.match(html, /\$1\.50 available/)
  assert.match(html, /<button[^>]*aria-label="Add model credit"[^>]*aria-expanded="false"[^>]*>Add</)
  assert.match(model({}, 0), /\$0\.00 available/)
  // The Credits page keeps to credits: nothing is moved from there.
  assert.doesNotMatch(render({ summary: RICH, terms: FUNDS_MODELS }), /model credit|Use credits/i)
  assert.match(render({ summary: RICH, terms: FUNDS_MODELS }), /Pays for Möbius models\./)
  assert.doesNotMatch(render({ summary: RICH, terms: { ...FUNDS_MODELS, model_funding: undefined } }), /Möbius models|apps that charge/)
})

test('a service that cannot fund models, or does not say, offers nothing', () => {
  for (const model_funding of [undefined, null, { available: false, usd_per_credit: '1.25' }, { available: true, usd_per_credit: 'x' }]) {
    assert.equal(modelRate({ ...FUNDS_MODELS, model_funding }), 0)
  }
  assert.doesNotMatch(model(null), /<button/)
  assert.match(model(null, 0), /Ask your Möbius provider to add more[\s\S]*No credit/)
})

test('with nothing to use, adding says why and leads to the Credits page', () => {
  assert.match(adding({ available_micro: 0, available: '0.00' }), /no credits to use[\s\S]*>Buy credits</)
  assert.doesNotMatch(adding({ available_micro: 0 }, { forSale: false }), /buy/i)
  assert.match(adding({ owed_micro: 1, owed: '0.01' }), /You owe credits[\s\S]*>See your credits</)
  assert.match(adding({ restriction: 'disputed' }), /being disputed/)
  assert.match(adding(null), /could not be read/)
  for (const html of [adding({ available_micro: 0 }), adding({ restriction: 'disputed' }), adding(null)]) {
    assert.doesNotMatch(html, /radio|of credits</)
  }
})

test('the amounts are round ones the balance covers, then all of it', () => {
  const labels = micro => fundingChoices({ available_micro: micro, currency: 'gbp' }).map(choice => choice.label)
  assert.deepEqual(labels(7_250_000), ['£1', '£5', 'All £7.25'])
  assert.deepEqual(labels(5_000_000), ['£1', 'All £5'])
  assert.deepEqual(labels(420_000), ['£0.42'])
  assert.deepEqual(labels(1_004_000), ['£1', 'All £1.004'])
  assert.deepEqual(labels(0), [])
  assert.deepEqual(labels(undefined), [])
})

test('the form says what is given, and that it stays there', () => {
  const html = adding({ available_micro: 4_000_000, available: '4.00' })
  assert.match(html, /You have £4\.00 in credits/)
  assert.match(html, /This adds \$1\.25 of model credit\. It can’t be turned back into credits\./)
  assert.match(html, />Use £1 of credits</)
})

test('only an answer that says so means credits moved', () => {
  // The dollars are the ones the service gave, whatever was shown before.
  assert.match(fundingOutcome({ status: 'funded', amount_micro: 5_000_000, granted_usd_micro: 5_500_000 }, 'gbp').text, /£5 of credits became \$5\.50 of model credit/)
  assert.match(fundingOutcome({ status: 'funded', amount_micro: 5_000_000 }, 'gbp').text, /£5 of credits became model credit/)
  assert.match(fundingOutcome({ status: 'pending', amount_micro: 5_000_000 }, 'gbp').text, /on its way/)
  assert.match(fundingOutcome({ status: 'reversed', amount_micro: 5_000_000 }, 'gbp').refusal, /back in your wallet/)
  for (const strange of [null, {}, { status: 'funded' }, { status: 'new', amount_micro: 1 }]) {
    assert.equal(fundingOutcome(strange, 'gbp').unsure, true)
  }
  const html = model({}, 1_500_000, { ...fundingOutcome(null), busy: false })
  assert.match(html, />Check again</)
  assert.match(html, /never taken twice/)
  assert.doesNotMatch(html, />Add</)
})

test('what came of a move stays while the wallet or the account cannot be read', () => {
  const unsure = { ...fundingOutcome(null), busy: false }
  for (const units of [0, null]) {
    const html = model(null, units, unsure)
    assert.match(html, />Check again</)
    assert.match(html, /could not confirm/)
    assert.doesNotMatch(html, /Ask your Möbius provider|No credit/)
  }
  assert.match(model(null, 0, { busy: true }), /disabled=""[^>]*>Adding…</)
  assert.match(model(null, 1_500_000, { refusal: 'Paired again.' }), /role="alert">Paired again\./)
})

test('with the creator market off, only someone with earnings still sees them', () => {
  const none = { ...EARNINGS, earned: '0.00', withdrawals: [] }
  assert.doesNotMatch(render({ terms: FUNDS_MODELS, summary: { ...RICH, earnings: none } }), /Earnings|payout/i)
  const some = render({ terms: FUNDS_MODELS, summary: { ...RICH, earnings: EARNINGS }, earnings: { payoutsUrl: PAYOUTS } })
  assert.match(some, /Earned/)
  assert.doesNotMatch(some, /Set up payouts</)
  // Still read by an older service, which has no such switch.
  assert.match(render({ summary: { ...RICH, earnings: none }, earnings: { payoutsUrl: PAYOUTS } }), /Set up payouts</)
})
