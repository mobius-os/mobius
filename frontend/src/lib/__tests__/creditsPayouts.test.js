// Settings payout outcomes across reconciliation, failed reads and re-pairing.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { InfiniteQueryObserver, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import AccountCredits from '../../components/SettingsView/AccountCredits.jsx'
import { useWallet } from '../../components/SettingsView/useWallet.js'
import { activityHistory } from '../creditsActivity.js'
import { flush } from './componentHooksHarness.mjs'
import { setShimQueryClient } from './react-query-shim.mjs'

const debit = { id: 'debit', at: '2026-11-01T10:00:00Z', amount: '-5.00', description: 'Withdrawal debit' }
const reversal = { ...debit, id: 'return', amount: '5.00', description: 'Returned to earnings' }
const receipt = /9\.80 BAM is on its way to your bank/
const refusal = /A refused the withdrawal/
const QUOTE = { payout_id: 'w-1', send_minor: 450, fee_minor: 50, quote_version: 1,
  receive: { amount_minor: 980, currency: 'bam' } }
const answer = (body, status = 200) => Response.json(body, { status })

// Drive the real wallet hook and subscribe to the same live history query as
// ActivityWindow. Render the whole Credits page from that cache, including on
// failures where neither the balance nor the earnings panel may be present.
async function openCredits(t, initial = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  setShimQueryClient(client)
  const server = { pairing: 'A', history: [], reads: [], methods: [], posts: 0, summaries: 0,
    quoted: true, version: 1, bodies: [], ...initial }
  let hook, close
  t.after(() => {
    close?.()
    hook?.unmount()
    client.clear()
  })
  for (const key of ['window', 'document', 'fetch']) {
    const saved = Object.getOwnPropertyDescriptor(globalThis, key)
    t.after(() => {
      if (saved) Object.defineProperty(globalThis, key, saved)
      else delete globalThis[key]
    })
  }
  globalThis.window = new EventTarget()
  globalThis.document = Object.assign(new EventTarget(), { visibilityState: 'visible' })
  globalThis.fetch = async (url, options) => {
    const { pathname, searchParams } = new URL(url, 'https://test.invalid')
    server.methods.push(options?.method || 'GET')
    if (options?.method === 'POST') server.posts += 1
    const { pairing } = server
    const currency = pairing === 'A' ? 'gbp' : 'usd'
    if (pathname === '/api/identity/credits') {
      server.summaries += 1
      if (server.holdRead) await server.holdRead
      if (server.failure === 'summary') return answer({}, 503)
      const outage = server.failure === 'outage'
      return answer({
        pairing, mode: 'customer',
        error: outage || server.failure === 'earnings' ? { code: '', message: 'Payouts timed out' } : null,
        balance: outage || server.failure === 'balance' ? null : { available: '2.00', balance_micro: 2_000_000, currency },
        earnings: outage || server.failure === 'earnings' ? null : {
          withdrawal_unresolved: server.unresolved,
          withdraw_available: !server.quoted && !server.unresolved, earned: '5.00',
          withdrawable: '5.00', withdrawable_micro: 5_000_000, destination_ref: `opaque-${pairing}`,
          recipient: { country: pairing === 'A' ? 'BA' : 'DE', currency: pairing === 'A' ? 'bam' : 'eur', ready: true },
          quote: server.quoted && !server.unresolved ? { ...QUOTE, quote_version: server.version } : null,
        },
      })
    }
    if (pathname.endsWith('/purchase-terms')) return answer({ pairing, currency })
    if (pathname.endsWith('/transactions')) {
      const shownUnder = searchParams.get('pairing')
      server.reads.push(shownUnder)
      if (shownUnder !== pairing) return answer({}, 409)
      const transactions = server.history
      if (server.holdHistory) await server.holdHistory
      return answer({ transactions })
    }
    if (pathname.endsWith('/payouts/w-1/confirm')) {
      server.bodies.push(JSON.parse(options.body))
      if (server.holdWrite) await server.holdWrite
      if (server.refuse) return answer({ detail: { message: 'A refused the withdrawal' } }, 409)
      if (server.lost === 'connection') throw new TypeError('Failed to fetch')
      if (server.lost) return answer({ detail: { message: 'Could not reach the service.' } }, server.lost)
      if (server.receipt) return answer(server.receipt)
      server.quoted = false
      return answer({ status: server.pending ? 'pending' : 'sent', receive_amount_minor: 980,
        receive_currency: 'bam', quote: null })
    }
    throw new Error(`Unexpected request: ${pathname}`)
  }
  hook = renderHook(useWallet, { queryClient: client, active: true })
  await flush()
  const { summary } = hook.result.current
  const terms = { pairing: summary.pairing, payout_id: 'w-1', quote_version: 1 }
  const observer = new InfiniteQueryObserver(client, activityHistory(summary.pairing))
  close = observer.subscribe(() => {})
  await flush()
  return {
    client, server, withdraw: () => hook.result.current.confirmWithdrawal(terms),
    check: () => hook.result.current.checkWithdrawal(),
    render: () => renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(AccountCredits, { wallet: hook.result.current }))),
  }
}

test('a second visit opens with the last wallet, marked as updating, with every money control off', async t => {
  let release
  const { client, server, render } = await openCredits(t, { quoted: false })
  assert.match(render(), /<button(?![^>]*disabled)[^>]*>Withdraw</)

  const visit = () => {
    const hook = renderHook(useWallet, { queryClient: client, active: true })
    t.after(() => hook.unmount())
    return () => renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(AccountCredits, { wallet: hook.result.current })))
  }
  server.holdRead = new Promise(resolve => { release = resolve })
  const opening = visit()
  await flush()
  const meanwhile = opening()
  assert.match(meanwhile, /£2\.00 in credits available/)
  assert.match(meanwhile, /Updating…/)
  assert.match(meanwhile, /<button[^>]*disabled[^>]*>Withdraw</)
  assert.match(meanwhile, /<button[^>]*disabled[^>]*>Keep as credits</)
  assert.doesNotMatch(meanwhile, /Add credits|Loading your credits/)
  release()
  await flush()
  assert.doesNotMatch(opening(), /Updating…/)
  assert.match(opening(), /<button(?![^>]*disabled)[^>]*>Withdraw</)

  // A read that fails ends with the reason, never with the old amounts, and
  // the next visit has none to show either.
  server.failure = 'summary'
  const failing = visit()
  await flush()
  assert.match(failing(), /Your credits could not be read/)
  assert.doesNotMatch(failing(), /£2\.00/)
  server.holdRead = new Promise(resolve => { release = resolve })
  const after = visit()
  assert.match(after(), /Loading your credits/)
  release()
  await flush()
})

for (const failure of ['earnings', 'outage', 'summary']) {
  test(`a failed withdrawal check keeps a read-only retry after ${failure} failure`, async t => {
    const { server, check, render } = await openCredits(t, { unresolved: true, quoted: false, history: [debit] })
    assert.match(render(), />Check withdrawal</)
    server.failure = failure
    await check()
    const failed = render()
    if (failure === 'earnings') assert.match(failed, /£2\.00 in credits available/)
    if (failure === 'outage') assert.match(failed, /Balance unavailable/)
    if (failure === 'summary') assert.match(failed, /Your credits could not be read/)
    assert.match(failed, /could not check your withdrawal status/)
    assert.match(failed, /<button(?![^>]*disabled)[^>]*>Check again</)
    assert.match(failed, /Withdrawal debit/)
    assert.doesNotMatch(failed, /Confirm withdrawal|>Withdraw<|Keep as credits|Bosnia/)

    const retry = check()
    assert.match(render(), /<button[^>]*disabled[^>]*>Checking…</)
    await retry
    assert.match(render(), />Check again</)
    server.failure = null
    server.unresolved = false
    await check()
    assert.match(render(), />Withdraw</)
    assert.doesNotMatch(render(), /Check again|could not check/)
    assert.deepEqual([...new Set(server.methods)], ['GET'])
  })
}

test('a withdrawal retry cannot carry over to another wallet or a later unrelated outage', async t => {
  const { server, check, render } = await openCredits(t, { unresolved: true })
  server.failure = 'summary'
  await check()
  assert.match(render(), />Check again</)
  server.pairing = 'B'
  server.failure = 'outage'
  await check()
  assert.doesNotMatch(render(), /Check again|Bosnia/)
  server.failure = null
  server.unresolved = false
  server.quoted = false // Nothing of B's is open.
  window.dispatchEvent(new Event('focus'))
  await flush()
  assert.match(render(), /Germany/)
  server.failure = 'summary'
  window.dispatchEvent(new Event('focus'))
  await flush()
  assert.doesNotMatch(render(), /Check again|Germany/)
  assert.equal(server.posts, 0)
})

test('retrying a failed earnings read does not discard a completed withdrawal receipt', async t => {
  const { server, check, withdraw, render } = await openCredits(t)
  server.failure = 'earnings'
  await withdraw()
  assert.match(render(), receipt)
  for (const failure of ['outage', 'summary', null]) {
    server.failure = failure
    await check()
    assert.match(render(), receipt)
    if (failure) assert.match(render(), />Check again</)
  }
  assert.equal(server.posts, 1)
})

test('history reflects the reversal made during the final wallet read at unchanged balance', async t => {
  const { server, withdraw, render } = await openCredits(t)
  server.pending = true
  server.history = [debit]
  let settle
  server.holdRead = new Promise(resolve => { settle = resolve })
  const payment = withdraw()
  await flush()
  assert.match(render(), /check again/)
  assert.deepEqual(server.reads, ['A'])
  server.history = [reversal, debit]
  settle()
  await payment
  await flush()
  assert.deepEqual(server.reads, ['A', 'A'])
  const html = render()
  assert.match(html, /Recent activity[^]*Returned to earnings[^]*Withdrawal debit/)
  assert.doesNotMatch(html, /check again|on its way/)
})

test('a first history page in flight cannot overwrite the post-reconciliation page', async t => {
  let release
  const holdHistory = new Promise(resolve => { release = resolve })
  const { server, withdraw, render } = await openCredits(t, { history: [debit], holdHistory })
  server.holdHistory = null
  server.history = [reversal, debit]
  server.pending = true
  await withdraw()
  await flush()
  assert.match(render(), /Returned to earnings/)
  release()
  await flush()
  assert.match(render(), /Returned to earnings/)
})

test('a later focus read also refreshes history after settling a payout', async t => {
  const { server, render } = await openCredits(t)
  server.history = [reversal, debit]
  window.dispatchEvent(new Event('focus'))
  await flush()
  assert.match(render(), /Returned to earnings/)
  assert.equal(server.posts, 0)
})

for (const failure of [null, 'summary', 'balance', 'earnings']) {
  const scenario = failure ? `a failed ${failure} read` : 'a read with unchanged balance'
  test(`a completed withdrawal remains visible with pinned history after ${scenario}`, async t => {
    const { server, withdraw, render } = await openCredits(t)
    server.history = [debit]
    server.failure = failure
    await withdraw()
    await flush()
    const html = render()
    assert.match(html, receipt)
    assert.doesNotMatch(html, /Working…/)
    assert.match(html, /Recent activity[^]*Withdrawal debit[^]*−£5.00/)
    assert.deepEqual(server.reads, ['A', 'A'])
    if (failure === 'balance') assert.match(html, /Balance unavailable/)
    if (failure === 'summary') {
      assert.match(html, /Your credits could not be read/)
      assert.doesNotMatch(html, /Confirm withdrawal|>Withdraw<|Keep as credits|Bosnia/)
    }
  })
}

for (const refuse of [false, true]) {
  for (const switchFirst of [false, true]) {
    test(`wallet B never shows A’s ${refuse ? 'refusal' : 'receipt'} arriving ${switchFirst ? 'after' : 'before'} re-pairing`, async t => {
      const { server, withdraw, render } = await openCredits(t)
      server.refuse = refuse
      let release
      server.holdWrite = new Promise(resolve => { release = resolve })
      const payment = withdraw()
      await flush()
      if (!switchFirst) {
        release()
        await payment
        assert.match(render(), refuse ? refusal : receipt)
      }
      server.pairing = 'B'
      window.dispatchEvent(new Event('focus'))
      await flush()
      assert.match(render(), /Germany/)
      assert.doesNotMatch(render(), /A refused|on its way|Working…/)
      release()
      await payment
      await flush()
      const html = render()
      assert.match(html, /Germany/)
      assert.doesNotMatch(html, /A refused|on its way|Bosnia|Withdrawal debit/)
      await withdraw() // A stale event carrying A's terms never starts another request.
      assert.equal(server.posts, 1)
    })
  }
}

// Unless the service confirms a reversal, a withdrawal it may have taken is
// never told as failed, and only a read checks it.
const uncertainWithdrawals = {
  'an empty receipt': { receipt: {} },
  'an unrecognised status': { receipt: { status: 'processing', amount: '5.00' } },
  'a lost connection': { lost: 'connection' },
  'a server failure': { lost: 503 },
}

for (const [scenario, outcome] of Object.entries(uncertainWithdrawals)) {
  test(`${scenario} with a pending debit is reconciled, not reported as unchanged`, async t => {
    const { server, withdraw, render } = await openCredits(t)
    Object.assign(server, outcome, { unresolved: true, history: [debit] })
    await withdraw()
    await flush()
    const html = render()
    assert.match(html, /Withdrawal debit/)
    assert.match(html, /<button(?![^>]*disabled)[^>]*>Check withdrawal</)
    assert.doesNotMatch(html, /unchanged|did not go through|Could not reach|Confirm withdrawal|>Withdraw</)
    assert.equal(server.posts, 1)
  })
}

test('a refused withdrawal is still a refusal, and offers no check', async t => {
  const { server, withdraw, render } = await openCredits(t)
  server.refuse = true
  await withdraw()
  const html = render()
  assert.match(html, refusal)
  assert.doesNotMatch(html, /could not confirm|Check again/)
})

const unconfirmed = { pending: { pending: true }, unknown: { receipt: {} }, 'lost connection': { lost: 'connection' } }
for (const [sent, outcome] of Object.entries(unconfirmed)) {
  for (const failure of ['summary', 'outage']) {
    test(`a ${sent} withdrawal keeps a read-only check when the first wallet read is a ${failure} failure`, async t => {
      const { server, withdraw, check, render } = await openCredits(t)
      Object.assign(server, outcome, { failure })
      await withdraw()
      await flush()
      const failed = render()
      assert.match(failed, /could not check your withdrawal status/)
      assert.match(failed, /<button(?![^>]*disabled)[^>]*>Check again</)
      assert.doesNotMatch(failed, /unchanged|did not go through|Confirm withdrawal|>Withdraw</)
      // Still failing: the check stays offered for this wallet.
      await check()
      assert.match(render(), /<button(?![^>]*disabled)[^>]*>Check again</)
      server.failure = null
      server.unresolved = true
      await check()
      await flush()
      const read = render()
      assert.match(read, /<button(?![^>]*disabled)[^>]*>Check withdrawal</)
      assert.doesNotMatch(read, /Check again/)
      assert.equal(server.posts, 1)
      assert.deepEqual(server.methods.slice(server.methods.indexOf('POST') + 1).filter(m => m !== 'GET'), [])
    })
  }
}

test('an unconfirmed withdrawal check is dropped once the wallet changes', async t => {
  const { server, withdraw, check, render } = await openCredits(t)
  Object.assign(server, { pending: true, failure: 'summary' })
  await withdraw()
  assert.match(render(), />Check again</)
  server.pairing = 'B'
  server.failure = 'outage'
  await check()
  assert.doesNotMatch(render(), /Check again|Bosnia/)
  // Wallet A again: what was known about its withdrawal went with the change.
  server.pairing = 'A'
  window.dispatchEvent(new Event('focus'))
  await flush()
  assert.doesNotMatch(render(), /Check again/)
  assert.equal(server.posts, 1)
})

test('an unconfirmed withdrawal check ends once its earnings are read', async t => {
  const { server, withdraw, check, render } = await openCredits(t)
  Object.assign(server, { pending: true, failure: 'summary' })
  await withdraw()
  server.failure = null
  await check()
  assert.doesNotMatch(render(), /Check again/)
  // A later, unrelated outage offers no check for a withdrawal already read.
  server.failure = 'outage'
  window.dispatchEvent(new Event('focus'))
  await flush()
  assert.doesNotMatch(render(), /Check again/)
  assert.equal(server.posts, 1)
})

test('coming back to the window reads the wallet and its history once', async t => {
  const { server } = await openCredits(t)
  server.summaries = 0
  server.reads = []
  window.dispatchEvent(new Event('focus'))
  document.dispatchEvent(new Event('visibilitychange'))
  await flush()
  await flush()
  assert.deepEqual([server.summaries, server.reads.length], [1, 1])
  window.dispatchEvent(new Event('focus'))
  await flush()
  assert.equal(server.summaries, 2)
})

test('a quote that changed since it was shown is refused, and the new one is shown to confirm', async t => {
  const { server, withdraw, render } = await openCredits(t)
  server.refuse = true
  server.version = 2
  await withdraw()
  assert.deepEqual(server.bodies, [{ pairing: 'A', quote_version: 1 }])
  assert.match(render(), refusal)
  assert.match(render(), /<button(?![^>]*disabled)[^>]*>Confirm withdrawal</)
  assert.equal(server.posts, 1)
})
