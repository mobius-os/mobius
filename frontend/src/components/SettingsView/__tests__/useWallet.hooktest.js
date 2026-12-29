// Settings → Credits across a re-pairing: purchase terms belong to one service.
import { afterEach, beforeEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient } from '@tanstack/query-core'
import { __setRerender, renderHook as renderTestHook } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'
import { useWallet } from '../useWallet.js'

const GBP = { currency: 'gbp', amounts_cents: [500], waiver_required: true }
const USD = { currency: 'usd', amounts_cents: [1000, 2500], waiver_required: false }

const mountedHooks = []
function renderHook(hookFn, initial) {
  const queryClient = new QueryClient()
  const hook = renderTestHook(options => hookFn({ queryClient, ...options }), initial)
  mountedHooks.push(hook)
  return hook
}

const saved = {}
beforeEach(() => {
  for (const key of ['window', 'document', 'fetch']) {
    saved[key] = Object.getOwnPropertyDescriptor(globalThis, key)
  }
  globalThis.window = new EventTarget()
  globalThis.document = Object.assign(new EventTarget(), { visibilityState: 'visible' })
})
afterEach(() => {
  for (const hook of mountedHooks.splice(0)) hook.unmount()
  for (const [key, descriptor] of Object.entries(saved)) {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor)
    else delete globalThis[key]
  }
})

const tick = async () => { for (let i = 0; i < 5; i += 1) await new Promise(r => setTimeout(r, 0)) }
const json = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
})

/** A credits service this Möbius is paired with; `pairWith` re-pairs it. */
function stubServer() {
  // `holdTerms` delays a terms answer: one the service already wrote (a slow
  // network), or with `readAfterHold`, one the service writes only then.
  const server = { pairing: 'p-old', terms: GBP, holdTerms: null, readAfterHold: false, termsDown: false, calls: [] }
  server.pairWith = (pairing, terms) => { server.pairing = pairing; server.terms = terms }
  globalThis.fetch = async (url, init = {}) => {
    const path = String(url).replace(/^.*\/api/, '')
    const body = init.body ? JSON.parse(init.body) : null
    server.calls.push({ path, body, signal: init.signal })
    if (path === '/identity/credits') {
      if (server.holdSummary) await server.holdSummary
      if (server.summaryDown) return json({ detail: 'unavailable' }, 503)
      return json({ mode: 'customer', pairing: server.pairing, balance: { available: '1.00' },
        ...(server.earnings ? { earnings: server.earnings } : {}) })
    }
    if (/^\/identity\/credits\/(v2\/payouts\/convert|payouts\/quote|payouts\/w-1\/(quote|confirm|cancel))$/.test(path)) {
      return json(server.payout || { status: 'done', amount: '8.00' }, server.payoutStatus || 200)
    }
    if (path.startsWith('/identity/credits/transactions')) return json({ transactions: [] })
    if (path === '/identity/credits/purchase-terms') {
      if (server.termsDown) return json({ detail: 'unavailable' }, 503)
      const answer = () => ({ ...server.terms, pairing: server.pairing })
      const early = answer()
      if (server.holdTerms) await server.holdTerms
      return json(server.readAfterHold ? answer() : early)
    }
    if (path.startsWith('/identity/credits/topups/')) {
      if (server.holdStatus) await server.holdStatus
      return json({ status: server.topupStatus || 'pending' })
    }
    if (path === '/identity/credits/model-funding') return server.fund(body)
    if (path === '/identity/credits/topup') {
      if (body.pairing !== server.pairing) {
        return json({ detail: { code: 'pairing_changed', message: 'Paired again.' } }, 409)
      }
      return json({ checkout_url: 'https://checkout.stripe.com/c/pay/cs_1', topup_id: 't1' })
    }
    throw new Error(`unexpected ${path}`)
  }
  return server
}

test('pairing_again_drops_the_old_services_terms_before_showing_the_new_ones', async () => {
  const server = stubServer()
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  assert.equal(result.current.terms.currency, 'gbp')

  server.pairWith('p-new', USD)
  window.dispatchEvent(new Event('focus'))
  await tick()
  assert.equal(result.current.summary.pairing, 'p-new')
  assert.equal(result.current.terms.currency, 'usd')
  assert.equal(result.current.terms.pairing, 'p-new')
  assert.deepEqual(result.current.terms.amounts_cents, [1000, 2500])
})

test('a_terms_read_that_lands_after_pairing_again_is_never_shown', async () => {
  const server = stubServer()
  let release
  server.holdTerms = new Promise(resolve => { release = resolve })
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  assert.equal(result.current.terms, null) // The old service's terms are still in flight.

  // The owner pairs again elsewhere; the old read answers only afterwards.
  server.pairWith('p-new', USD)
  window.dispatchEvent(new Event('focus'))
  await tick()
  assert.equal(result.current.summary.pairing, 'p-new')
  release()
  server.holdTerms = null
  await tick()
  assert.equal(result.current.terms?.currency, 'usd')
  assert.notEqual(result.current.terms?.currency, 'gbp')
})

test('terms_read_under_a_newer_pairing_than_the_summary_wait_for_the_summary', async () => {
  const server = stubServer()
  let release
  server.holdTerms = new Promise(resolve => { release = resolve })
  server.readAfterHold = true
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  // Paired again between the summary read and the terms read.
  server.pairWith('p-new', USD)
  release()
  server.holdTerms = null
  await tick()
  // Never USD terms under the old summary; the summary is read again instead.
  assert.equal(result.current.summary.pairing, 'p-new')
  assert.equal(result.current.terms.currency, 'usd')
  assert.equal(server.calls.filter(c => c.path === '/identity/credits').length, 2)
})

test('a_purchase_names_its_pairing_and_a_refusal_after_pairing_again_reloads', async () => {
  const server = stubServer()
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  const popup = { opener: {}, closed: false, document: { body: {} }, close() { this.closed = true } }
  window.open = () => popup
  server.pairWith('p-new', USD) // Not seen by this screen yet.

  await result.current.buy({ amountCents: 500, waiverAccepted: true })
  const topup = server.calls.find(c => c.path === '/identity/credits/topup')
  assert.equal(topup.body.pairing, 'p-old')
  assert.equal(popup.closed, true)
  assert.match(result.current.refusal, /Paired again/)
  await tick()
  assert.equal(result.current.summary.pairing, 'p-new')
  assert.equal(result.current.terms.currency, 'usd')
})

test('terms_that_failed_to_load_are_read_again_when_the_wallet_refreshes', async () => {
  const server = stubServer()
  server.termsDown = true
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  assert.equal(result.current.summary.pairing, 'p-old')
  assert.equal(result.current.terms, null) // No amounts: the buy control stays hidden.

  // Connectivity returns; the owner comes back to the window, same pairing.
  server.termsDown = false
  window.dispatchEvent(new Event('focus'))
  await tick()
  assert.equal(result.current.terms?.currency, 'gbp')
  assert.equal(result.current.terms?.pairing, 'p-old')
})

const flush = async () => { for (let i = 0; i < 60; i += 1) await Promise.resolve() }
const CHECKOUT_LIMIT = 30 * 60 * 1_000

async function checkoutHook(t) {
  const server = stubServer()
  const hook = renderHook(useWallet, { active: true })
  await tick()
  const popup = { opener: {}, closed: false, location: {}, document: { body: {} },
    close() { this.closed = true } }
  window.open = () => popup
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] })
  const purchase = hook.result.current.buy({ amountCents: 500, waiverAccepted: true })
  await flush()
  assert.equal(hook.result.current.busy, true)
  assert.match(popup.location.href, /^https:\/\/checkout\.stripe\.com\//)
  return { server, hook, popup, purchase }
}

test('unmount removes the popup watcher and never writes state afterwards', async t => {
  const { server, hook, popup, purchase } = await checkoutHook(t)
  let watched = 0
  Object.defineProperty(popup, 'closed', { get: () => { watched += 1; return false } })
  t.mock.timers.tick(800)
  assert.equal(watched, 1)
  hook.unmount()
  let updates = 0
  __setRerender(() => { updates += 1 })
  t.mock.timers.tick(CHECKOUT_LIMIT)
  await purchase
  assert.equal(watched, 1)
  assert.equal(updates, 0)
  assert.equal(server.calls.filter(c => c.path.includes('/topups/')).length, 0)
  assert.equal(server.calls.find(c => c.path.endsWith('/topup')).signal.aborted, true)
})

test('unmount cancels settlement sleeps and stops all later polling', async t => {
  const { server, hook, popup, purchase } = await checkoutHook(t)
  popup.closed = true
  t.mock.timers.tick(800)
  await flush()
  assert.equal(hook.result.current.notice, 'checking')
  const reads = () => server.calls.filter(c => c.path.includes('/topups/'))
  assert.equal(reads().length, 1)
  hook.unmount()
  let updates = 0
  __setRerender(() => { updates += 1 })
  await purchase
  t.mock.timers.tick(CHECKOUT_LIMIT)
  await flush()
  assert.equal(reads().length, 1)
  assert.equal(reads()[0].signal.aborted, true)
  assert.equal(updates, 0)
})

test('checkout watching has a deadline and leaves a calm notice', async t => {
  const { server, hook, purchase } = await checkoutHook(t)
  t.mock.timers.tick(CHECKOUT_LIMIT)
  await purchase
  assert.equal(hook.result.current.busy, false)
  assert.equal(hook.result.current.notice, 'paused')
  assert.equal(hook.result.current.refusal, null)
  assert.equal(server.calls.filter(c => c.path.includes('/topups/')).length, 0)
})

test('the same deadline covers an in-flight settlement read', async t => {
  const { server, hook, popup, purchase } = await checkoutHook(t)
  let release
  server.holdStatus = new Promise(resolve => { release = resolve })
  popup.closed = true
  t.mock.timers.tick(800)
  await flush()
  const poll = server.calls.find(c => c.path.includes('/topups/'))
  assert.ok(poll)
  t.mock.timers.tick(CHECKOUT_LIMIT - 800)
  assert.equal(poll.signal.aborted, true)
  assert.equal(hook.result.current.notice, 'paused')
  assert.equal(hook.result.current.busy, false)
  server.topupStatus = 'paid'
  release() // Even a transport that delivers after cancellation cannot write state.
  await purchase
  assert.equal(hook.result.current.notice, 'paused')
  assert.equal(server.calls.filter(c => c.path.includes('/topups/')).length, 1)
})

test('a summary arriving after unmount cannot update state or start more reads', async () => {
  let release
  const held = new Promise(resolve => { release = resolve })
  let calls = 0
  globalThis.fetch = async () => {
    calls += 1
    await held
    return json({ mode: 'customer', pairing: 'p-old' })
  }
  const hook = renderHook(useWallet, { active: true })
  hook.unmount()
  let updates = 0
  __setRerender(() => { updates += 1 })
  release()
  await tick()
  assert.equal(updates, 0)
  assert.equal(calls, 1)
})

test('a paid checkout refreshes the balance and releases its lifecycle', async t => {
  const { server, hook, popup, purchase } = await checkoutHook(t)
  server.topupStatus = 'paid'
  popup.closed = true
  t.mock.timers.tick(800)
  await purchase
  await flush()
  assert.equal(hook.result.current.notice, 'paid')
  assert.equal(hook.result.current.busy, false)
  assert.equal(server.calls.filter(c => c.path === '/identity/credits').length, 2)
  t.mock.timers.tick(CHECKOUT_LIMIT)
  assert.equal(hook.result.current.notice, 'paid')
})

test('stepping away from the Credits page mid-checkout still confirms the payment', async t => {
  // Settings owns the wallet and only deactivates it when the owner leaves
  // the Credits and account pages; the open checkout must not be abandoned.
  const { server, hook, popup, purchase } = await checkoutHook(t)
  hook.rerender({ active: false })
  assert.equal(hook.result.current.busy, true)
  server.topupStatus = 'paid'
  popup.closed = true
  t.mock.timers.tick(800)
  await purchase
  await flush()
  assert.equal(hook.result.current.notice, 'paid')
  assert.equal(hook.result.current.busy, false)
  assert.equal(server.calls.find(c => c.path.endsWith('/topup')).signal.aborted, false)
})

/**
 * A Möbius launched from mobius.you that the launcher can pair: unpaired, or
 * with `revoked`, paired with a key the service now refuses.
 */
function stubUnpaired({ refuse = false, revoked = false } = {}) {
  const server = { paired: false, calls: [] }
  globalThis.fetch = async (url, init = {}) => {
    const path = String(url).replace(/^.*\/api/, '')
    server.calls.push({ path, method: init.method || 'GET' })
    if (path === '/identity/credits') {
      if (server.paired) {
        return json({ mode: 'customer', pairing: 'p-account', balance: { available: '0.00' }, can_pair_with_account: true })
      }
      return json(revoked
        ? { mode: 'customer', pairing: 'p-revoked', balance: null, can_pair_with_account: true,
            error: { code: 'key_refused', message: 'The credits service refused this installation\'s key.' } }
        : { mode: 'unpaired', pairing: null, can_pair_with_account: true })
    }
    if (path === '/identity/credits/pair/account') {
      if (refuse) {
        return json({ detail: { code: 'credits_unavailable', message: 'mobius.you could not connect your credits just now.' } }, 503)
      }
      server.paired = true
      return json({ paired: true })
    }
    if (path.startsWith('/identity/credits/transactions')) return json({ transactions: [] })
    if (path === '/identity/credits/purchase-terms') {
      // A refused key cannot read the service's terms either.
      if (!server.paired) return json({ detail: { code: 'key_refused', message: 'refused' } }, 409)
      return json({ ...USD, pairing: 'p-account' })
    }
    throw new Error(`unexpected ${path}`)
  }
  return server
}

test('connecting_with_the_account_pairs_and_shows_the_wallet', async () => {
  const server = stubUnpaired()
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  assert.equal(result.current.summary.mode, 'unpaired')
  assert.equal(result.current.summary.can_pair_with_account, true)

  await result.current.pairWithAccount()
  await tick()

  assert.ok(server.calls.some(c => c.path === '/identity/credits/pair/account' && c.method === 'POST'))
  assert.equal(result.current.summary.mode, 'customer')
  assert.equal(result.current.refusal, null)
  assert.equal(result.current.busy, false)
})

test('a_refused_connection_says_why_and_stays_unpaired', async () => {
  stubUnpaired({ refuse: true })
  const { result } = renderHook(useWallet, { active: true })
  await tick()

  await result.current.pairWithAccount()
  await tick()

  assert.equal(result.current.summary.mode, 'unpaired')
  assert.equal(result.current.refusal, 'mobius.you could not connect your credits just now.')
  assert.equal(result.current.busy, false)
})

test('reconnecting_a_refused_key_shows_the_wallet_again', async () => {
  const server = stubUnpaired({ revoked: true })
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  assert.equal(result.current.summary.error.code, 'key_refused')

  await result.current.pairWithAccount()
  await tick()

  assert.ok(server.calls.some(c => c.path === '/identity/credits/pair/account' && c.method === 'POST'))
  assert.equal(result.current.summary.pairing, 'p-account')
  assert.deepEqual(result.current.summary.balance, { available: '0.00' })
  assert.equal(result.current.refusal, null)
})


// Earnings: withdrawing, checking a withdrawal, and the history around them.
const PENDING = {
  withdrawable_micro: 0, destination: '…ab12', withdraw_available: false,
  withdrawal_unresolved: true, withdrawal_status: 'pending',
}
const READY = {
  withdrawable_micro: 5_000_000, destination: '…ab12', destination_ref: 'account-a', withdraw_available: true,
  withdrawal_unresolved: false, withdrawal_status: null,
}
const payoutCalls = server => server.calls.filter(c => /\/(quote|confirm|cancel|convert)$/.test(c.path))

test('checking_a_withdrawal_that_settled_meanwhile_only_reads_and_never_withdraws_again', async () => {
  const server = stubServer()
  server.earnings = PENDING
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  assert.equal(result.current.summary.earnings.withdrawal_unresolved, true)

  // It settled after the screen was read, and newer earnings could now be withdrawn.
  server.earnings = READY
  await result.current.checkWithdrawal()
  await tick()
  assert.deepEqual(payoutCalls(server), [])
  assert.equal(result.current.summary.earnings.withdrawal_unresolved, false)
  assert.equal(result.current.earningsBusy, '')
})

test('each_step_sends_only_the_terms_the_owner_was_shown', async () => {
  const server = stubServer()
  server.earnings = READY
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  const shown = { action: 'withdraw', pairing: 'p-old', extra: true }
  await result.current.quoteWithdrawal({ ...shown, amount_minor: 500, destination_ref: 'account-a' })
  await result.current.confirmWithdrawal({ ...shown, payout_id: 'w-1', quote_version: 3 })
  await result.current.cancelWithdrawal({ ...shown, payout_id: 'w-1' })
  await result.current.keepAsCredits({ action: 'convert', pairing: 'p-old', amount_micro: 5_004_000 })
  assert.deepEqual(payoutCalls(server).map(({ path, body }) => [path, body]), [
    ['/identity/credits/payouts/quote', { pairing: 'p-old', amount_minor: 500, destination_ref: 'account-a' }],
    ['/identity/credits/payouts/w-1/confirm', { pairing: 'p-old', quote_version: 3 }],
    ['/identity/credits/payouts/w-1/cancel', { pairing: 'p-old' }],
    ['/identity/credits/v2/payouts/convert', { pairing: 'p-old', amount_micro: 5_004_000 }],
  ])
})

test('a_fresh_wallet_read_replaces_what_was_said_about_a_pending_withdrawal', async () => {
  const server = stubServer()
  server.earnings = READY
  server.payout = { status: 'pending', quote: null }
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  // The read right after the withdrawal finds it already settled.
  let release
  server.holdSummary = new Promise(resolve => { release = resolve })
  const terms = { pairing: 'p-old', payout_id: 'w-1', quote_version: 1 }
  const withdrawal = result.current.confirmWithdrawal(terms)
  await tick()
  assert.match(result.current.earningsNotice, /check again/)
  release()
  await withdrawal
  assert.equal(result.current.earningsNotice, null)

  // A settled outcome is not provisional and stays.
  server.payout = { status: 'sent', receive_amount_minor: 34_123, receive_currency: 'bam', quote: null }
  await result.current.confirmWithdrawal(terms)
  await tick()
  assert.equal(result.current.earningsNotice, '341.23 BAM is on its way to your bank.')
})

const withdrawable = { withdrawable_micro: 200_000_000, destination_ref: 'account-a', withdrawal_unresolved: false }
const quoted = { ...withdrawable, quote: { payout_id: 'w-1', quote_version: 1 } }
const askQuote = wallet => wallet.quoteWithdrawal({ pairing: 'p-old', amount_minor: 17_000, destination_ref: 'account-a' })

test('a_quote_stays_reachable_when_the_wallet_cannot_be_read_after_it', async () => {
  for (const answer of [{ payout_id: 'w-1', quote_version: 1 }, null]) {
    const server = stubServer()
    server.earnings = withdrawable
    server.payout = answer || { detail: 'gateway' }
    server.payoutStatus = answer ? 200 : 502 // Unanswered: it may have been made.
    const { result } = renderHook(useWallet, { active: true })
    await tick()

    server.summaryDown = true
    await askQuote(result.current)
    await tick()
    assert.equal(result.current.summary.earnings, undefined)
    assert.equal(result.current.summary.retryWithdrawal, true)

    // Checking only reads, and finds the quote again.
    server.summaryDown = false
    server.earnings = quoted
    const posts = server.calls.filter(c => c.body).length
    await result.current.checkWithdrawal()
    await tick()
    assert.equal(result.current.summary.earnings.quote.payout_id, 'w-1')
    assert.equal(result.current.summary.retryWithdrawal, false)
    assert.equal(server.calls.filter(c => c.body).length, posts)
  }
})

test('a_shown_quote_stays_reachable_when_a_later_read_fails_but_not_for_another_wallet', async () => {
  const server = stubServer()
  server.earnings = quoted
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  server.summaryDown = true
  window.dispatchEvent(new Event('focus'))
  await tick()
  assert.equal(result.current.summary.retryWithdrawal, true)

  server.summaryDown = false
  server.earnings = null
  server.pairWith('p-new', USD)
  window.dispatchEvent(new Event('focus'))
  await tick()
  assert.equal(result.current.summary.retryWithdrawal, false)
  server.summaryDown = true
  window.dispatchEvent(new Event('focus'))
  await tick()
  assert.equal(result.current.summary.retryWithdrawal, false)
})

test('a_reservation_whose_fee_never_loaded_stays_reachable_when_a_later_read_fails', async () => {
  const server = stubServer()
  server.earnings = { ...withdrawable, quote: null, withdrawal_status: 'quoted' }
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  server.summaryDown = true
  window.dispatchEvent(new Event('focus'))
  await tick()
  assert.equal(result.current.summary.earnings, undefined)
  assert.equal(result.current.summary.retryWithdrawal, true)
})

test('loading_a_fee_again_names_its_withdrawal_and_says_when_it_ended_elsewhere', async () => {
  const server = stubServer()
  server.earnings = { ...withdrawable, quote: null, withdrawal_status: 'quoted' }
  server.payout = { id: 'w-1', status: 'quoted', quote: { payout_id: 'w-1', quote_version: 1 } }
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  await result.current.retryQuote({ pairing: 'p-old', payout_id: 'w-1' })
  await tick()
  assert.deepEqual(payoutCalls(server).map(({ path, body }) => [path, body]), [
    ['/identity/credits/payouts/w-1/quote', { pairing: 'p-old' }]])
  assert.equal(result.current.earningsNotice, null)

  server.payout = { id: 'w-1', status: 'canceled', quote: null }
  await result.current.retryQuote({ pairing: 'p-old', payout_id: 'w-1' })
  await tick()
  assert.equal(result.current.earningsNotice, 'This withdrawal was not sent. The money is back in your earnings.')
})

test('a_refused_quote_keeps_the_services_reason_after_the_wallet_is_read_again', async () => {
  const server = stubServer()
  server.earnings = withdrawable
  server.payoutStatus = 503
  server.payout = { detail: { code: 'withdrawal_refused',
    message: 'Withdrawals are unavailable right now; your earnings were returned.' } }
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  await askQuote(result.current)
  await tick()
  assert.match(result.current.earningsRefusal, /your earnings were returned/)
  assert.equal(result.current.earningsNotice, null)

  // A failure that names nothing stays unknown, and the read replaces it.
  server.payout = { detail: 'Service unavailable' }
  await askQuote(result.current)
  await tick()
  assert.equal(result.current.earningsRefusal, null)
})

test('credits moved to models use one key per move, and a lost answer is checked, never repeated', async () => {
  const server = stubServer()
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  const sent = () => server.calls.filter(call => call.path === '/identity/credits/model-funding').map(call => call.body)

  server.fund = () => json({ detail: 'unavailable' }, 503)
  await result.current.fundModels({ amountMicro: 5_000_000, rate: '1.25' })
  assert.equal(result.current.funding.unsure, true)
  assert.deepEqual([sent()[0].amount_micro, sent()[0].pairing, sent()[0].usd_per_credit], [5_000_000, 'p-old', '1.25'])

  // Being turned away says nothing about the move, so it is still that one.
  server.fund = () => json({ detail: 'slow down' }, 429)
  await result.current.fundModels()
  assert.equal(result.current.funding.unsure, true)

  // Checking asks about that same move, whatever amount is chosen meanwhile.
  server.fund = body => json({ status: 'funded', amount_micro: body.amount_micro })
  await result.current.fundModels({ amountMicro: 1_000_000 })
  assert.deepEqual([sent()[1], sent()[2]], [sent()[0], sent()[0]])
  assert.equal(result.current.funding.unsure, false)
  assert.match(result.current.funding.text, /£5 of credits/)

  // The next one is a move of its own.
  await result.current.fundModels({ amountMicro: 1_000_000 })
  assert.equal(sent()[3].amount_micro, 1_000_000)
  assert.notEqual(sent()[3].idempotency_key, sent()[0].idempotency_key)
})

test('a second press while credits move sends nothing, and a refusal says why', async () => {
  const server = stubServer()
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  server.fund = () => json({ detail: { code: 'insufficient_credits', message: 'not enough credits' } }, 402)
  await Promise.all([result.current.fundModels({ amountMicro: 9_000_000 }), result.current.fundModels({ amountMicro: 9_000_000 })])
  assert.equal(server.calls.filter(call => call.path === '/identity/credits/model-funding').length, 1)
  assert.match(result.current.funding.refusal, /Not enough credits\./)
  assert.ok(!result.current.funding.unsure)
})

test('an unsure move belongs to its own wallet, not to the one paired next', async () => {
  const server = stubServer()
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  server.fund = () => json({ detail: 'unavailable' }, 503)
  await result.current.fundModels({ amountMicro: 5_000_000 })
  server.pairWith('p-new', USD)
  window.dispatchEvent(new Event('focus'))
  await tick()
  assert.equal(result.current.funding, null)
})

test('a move whose connection is still down can be checked once it is back', async () => {
  const server = stubServer()
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  const sent = () => server.calls.filter(call => call.path === '/identity/credits/model-funding').map(call => call.body)
  server.fund = () => json({ detail: 'unavailable' }, 503)
  server.summaryDown = true
  await result.current.fundModels({ amountMicro: 5_000_000, rate: '1.25' })
  assert.equal(result.current.summary.mode, 'unknown')
  assert.equal(result.current.funding.unsure, true)

  await result.current.fundModels() // Still down.
  assert.equal(result.current.funding.unsure, true)
  server.summaryDown = false
  server.fund = body => json({ status: 'funded', amount_micro: body.amount_micro, granted_usd_micro: 6_250_000 })
  await result.current.fundModels()
  assert.deepEqual([sent()[1], sent()[2]], [sent()[0], sent()[0]])
  assert.match(result.current.funding.text, /£5 of credits became \$6\.25/)
})

test('a move refused because this Möbius was paired again says so beside the new wallet', async () => {
  const server = stubServer()
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  server.fund = () => {
    server.pairWith('p-new', USD)
    return json({ detail: { code: 'pairing_changed', message: 'Paired again.' } }, 409)
  }
  await result.current.fundModels({ amountMicro: 5_000_000 })
  await tick()
  assert.equal(result.current.summary.pairing, 'p-new')
  assert.equal(result.current.funding.refusal, 'Paired again.')
  assert.ok(!result.current.funding.unsure)

  // The next move is the new wallet's own.
  server.fund = body => json({ status: 'funded', amount_micro: body.amount_micro })
  await result.current.fundModels({ amountMicro: 1_000_000 })
  assert.equal(server.calls.filter(call => call.path === '/identity/credits/model-funding').at(-1).body.pairing, 'p-new')
  assert.ok(!result.current.funding.refusal)
})

test('a check refused by another wallet leaves the move to be checked under its own', async () => {
  const server = stubServer()
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  server.fund = () => json({ detail: 'unavailable' }, 503)
  await result.current.fundModels({ amountMicro: 5_000_000 })
  server.fund = () => {
    server.pairWith('p-new', USD)
    return json({ detail: { code: 'pairing_changed', message: 'Paired again.' } }, 409)
  }
  await result.current.fundModels()
  assert.deepEqual(result.current.funding, { refusal: 'Paired again.' })
  server.pairWith('p-old', GBP)
  window.dispatchEvent(new Event('focus'))
  await tick()
  assert.equal(result.current.funding.unsure, true)
})

test('each refresh reads what a credit buys again, and keeps the last answer if it cannot', async () => {
  const server = stubServer()
  const rate = value => ({ ...GBP, model_funding: { available: true, usd_per_credit: value } })
  server.terms = rate('1.25')
  const { result } = renderHook(useWallet, { active: true })
  await tick()
  const refresh = async () => { window.dispatchEvent(new Event('focus')); await tick() }
  server.terms = rate('1.10')
  await refresh()
  assert.equal(result.current.terms.model_funding.usd_per_credit, '1.10')
  server.termsDown = true
  await refresh()
  assert.equal(result.current.terms.model_funding.usd_per_credit, '1.10')
})
