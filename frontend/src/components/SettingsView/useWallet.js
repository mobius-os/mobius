/**
 * Wiring Settings → Credits to the credits wallet of a paired Möbius.
 *
 * The wallet lives on the credits service and changes without this screen:
 * every paid app run spends from it. So the figures are read again whenever
 * the owner comes back to the window, not only when Settings opens.
 *
 * That read takes most of a second, so the last wallet read on this page load
 * is `previous` until it lands: figures to look at, never to act on.
 *
 * The purchase terms (currency, amounts, waiver) belong to the service this
 * Möbius is paired with. Pairing again can point it at another service, so
 * terms carry the `pairing` they were read under and are only shown, and only
 * bought with, while that is still the current pairing. They are read again
 * with each summary, since the service can change what a credit buys.
 *
 * Earnings live there too: what other people's paid runs of this owner's apps
 * brought in, the bank account they are withdrawn to, and keeping them as
 * credits instead. The service is the authority on every amount; this screen
 * only asks and shows its answer.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { apiFetch, jsonOrThrow } from '../../api/client.js'
import { authQueries } from '../../hooks/queries.js'
import { mobiusAccountQueries } from '../../hooks/mobiusAccountQueries.js'
import { restartHistory } from '../../lib/creditsActivity.js'
import {
  checkoutPage, fundingOutcome, fundingUnsure, openStripeWindow, payoutErrorUncertain, payoutOutcome, payoutUncertain,
  sentence, settleTopup, termsFor,
} from '../../lib/creditsWallet.js'

const read = async (path, signal) => jsonOrThrow(await apiFetch(path, { signal }))
const post = async (path, body, signal) => jsonOrThrow(await apiFetch(path, {
  method: 'POST',
  signal,
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body || {}),
}))
const CHECKOUT_LIMIT_MS = 30 * 60 * 1_000

function watchPopup(popup, signal) {
  return new Promise(resolve => {
    const done = () => {
      clearInterval(watch)
      signal.removeEventListener('abort', done)
      resolve()
    }
    const watch = setInterval(() => { if (popup.closed) done() }, 800)
    signal.addEventListener('abort', done, { once: true })
    if (signal.aborted) done()
  })
}

export function useWallet({ queryClient, active }) {
  const [summary, setSummary] = useState(null)
  const [readTerms, setReadTerms] = useState(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState(null)
  const [refusal, setRefusal] = useState(null)
  const [earningsResult, setEarningsResult] = useState(null)
  // The last move of credits to Möbius models: { pairing, currency, amountMicro,
  // rate, key, busy, unsure, text, refusal, elsewhere }. Its key outlives an unsure
  // answer, so checking again asks about that same move.
  const [funding, setFunding] = useState(null)
  const fundingBusy = useRef(false)
  const generation = useRef(0)
  const pairing = useRef(null)
  const mounted = useRef(false)
  const checkout = useRef(null)
  // The pairing of a withdrawal step taken here that may have left one open
  // (quoted, pending, held, or unknown), until an earnings read states it.
  const unsettled = useRef(null)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      generation.current += 1
      checkout.current?.abort()
    }
  }, [])

  const load = useCallback(async () => {
    const mine = (generation.current += 1)
    const previous = pairing.current
    let next
    try {
      next = await read('/identity/credits')
    } catch {
      next = null
    }
    if (!next?.mode || next.mode === 'unknown') {
      // Keep only the identity for the last receipt and pinned history,
      // never stale amounts, controls or a payout destination.
      next = { mode: 'unknown', pairing: previous }
    }
    if (!mounted.current) return
    const nextPairing = next?.pairing ?? null
    // Any summary read, even a superseded one, can settle or reverse a
    // payment without moving the spendable balance. Read history AFTER it.
    if (nextPairing) void restartHistory(queryClient, nextPairing)
    if (mine !== generation.current) return
    pairing.current = nextPairing
    mobiusAccountQueries.wallet.remember(queryClient, next)
    // Another wallet, or this one's earnings read again, settles what this
    // screen knew about an unconfirmed withdrawal.
    const openedHere = Boolean(nextPairing) && unsettled.current === nextPairing
    if (!openedHere || next.earnings) unsettled.current = null
    setSummary(last => {
      const prior = nextPairing && last?.pairing === nextPairing ? last : null
      // With a balance, an error and no earnings means the payout read failed.
      // During a full outage keep only a check for this same wallet: one it
      // already offered, or for a withdrawal that is or may still be open.
      const hadCheck = openedHere || prior?.retryWithdrawal
        || prior?.earnings?.withdrawal_unresolved || prior?.earnings?.quote
        // Reserved, though its fee could not be loaded.
        || prior?.earnings?.withdrawal_status === 'quoted'
      const failed = !next.earnings && (next.error || next.mode === 'unknown')
      return {
        ...next,
        activityCurrency: next.balance?.currency || prior?.activityCurrency || null,
        retryWithdrawal: Boolean(nextPairing && failed && (next.balance || hadCheck)),
      }
    })
    // A fresh earnings read supersedes a provisional outcome, not a receipt.
    setEarningsResult(result => {
      if (!result || result.pairing !== nextPairing || (next.earnings && result.provisional)) return null
      return result
    })
  }, [queryClient])

  useEffect(() => {
    if (!active) return undefined
    void load()
    // Coming back to the window, from the payouts page on mobius.you too,
    // fires both focus and visibilitychange: one read answers both.
    let reading = null
    const again = () => {
      if (document.visibilityState === 'hidden' || reading) return
      reading = load().finally(() => { reading = null })
    }
    window.addEventListener('focus', again)
    document.addEventListener('visibilitychange', again)
    return () => {
      window.removeEventListener('focus', again)
      document.removeEventListener('visibilitychange', again)
      generation.current += 1
    }
  }, [active, load])

  const terms = termsFor(readTerms, summary)
  const currentPairing = summary?.mode === 'customer' ? summary.pairing ?? null : null
  useEffect(() => {
    if (!active || !currentPairing) return undefined
    let current = true
    read('/identity/credits/purchase-terms').then(body => {
      if (!current) return
      // Read under the pairing this screen shows: keep them. Under another
      // (paired again meanwhile): read the summary again rather than show them.
      if (body?.pairing === pairing.current) setReadTerms(body)
      else void load()
    }).catch(() => {
      // Terms already shown stay. Without any, the buy control stays hidden
      // rather than offering amounts the service may refuse.
    })
    return () => { current = false }
    // `summary`, not only `currentPairing`: each refresh (focus, return to the
    // window) brings a new summary, and the terms are read again with it.
  }, [active, summary, currentPairing, load])

  const buy = useCallback(async ({ amountCents, waiverAccepted }) => {
    if (!mounted.current || checkout.current) return
    setRefusal(null)
    setNotice(null)
    if (terms?.waiver_required && !waiverAccepted) {
      setRefusal('Please accept the cancellation terms first.')
      return
    }
    const popup = openStripeWindow()
    if (!popup) {
      setRefusal('Your browser blocked the Stripe window. Allow popups for this Möbius, then try again.')
      return
    }
    const controller = new AbortController()
    checkout.current = controller
    const current = () => mounted.current && !controller.signal.aborted
    const deadline = setTimeout(() => {
      controller.abort()
      if (mounted.current) {
        setNotice('paused')
        setBusy(false)
      }
    }, CHECKOUT_LIMIT_MS)
    controller.signal.addEventListener('abort', () => {
      clearTimeout(deadline)
      if (checkout.current === controller) checkout.current = null
    }, { once: true })
    setBusy(true)
    try {
      const started = await jsonOrThrow(await apiFetch('/identity/credits/topup', {
        method: 'POST',
        signal: controller.signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          amount_cents: amountCents,
          waiver_accepted: Boolean(waiverAccepted),
          // The server refuses if this Möbius was paired again since.
          pairing: terms?.pairing,
        }),
      }))
      if (!current()) return
      const page = checkoutPage(started?.checkout_url)
      if (!page) throw new Error('Stripe did not return a page to open.')
      popup.location.href = page
      await watchPopup(popup, controller.signal)
      if (!current()) return
      setNotice('checking')
      const status = await settleTopup(
        started.topup_id,
        id => read(`/identity/credits/topups/${encodeURIComponent(id)}`, controller.signal),
        { signal: controller.signal },
      )
      if (!current()) return
      // A purchase held for review was paid but not yet credited: same advice
      // as a slow one. A cancelled checkout charged nothing, so say nothing.
      setNotice(status === 'paid' ? 'paid'
        : status === 'pending' || status === 'needs_review' ? 'late' : null)
      void load()
    } catch (error) {
      if (!current()) return
      popup.close()
      setRefusal(error?.message || 'That purchase could not be started.')
      if (error?.detail?.code === 'pairing_changed') void load()
    } finally {
      clearTimeout(deadline)
      if (checkout.current === controller) {
        checkout.current = null
        if (mounted.current) setBusy(false)
      }
    }
  }, [terms, load])

  const currency = summary?.activityCurrency || terms?.currency

  // Matched to the wallet last read, which an outage keeps, so an unsure move
  // can still be checked. `elsewhere`: refused because that wallet was replaced
  // meanwhile, which is said beside the new one.
  const moved = useMemo(() => (!funding || funding.pairing === summary?.pairing ? funding
    : funding.elsewhere ? { refusal: funding.refusal } : null), [funding, summary?.pairing])
  const fundModels = useCallback(async ({ amountMicro, rate } = {}) => {
    const checking = Boolean(moved?.unsure)
    if (!mounted.current || !(checking || currentPairing) || fundingBusy.current) return
    fundingBusy.current = true
    const request = checking
      ? { ...moved, text: null, refusal: null, busy: true }
      : { pairing: currentPairing, currency, amountMicro, rate, key: crypto.randomUUID(), busy: true }
    setFunding(request)
    let outcome
    try {
      outcome = fundingOutcome(await post('/identity/credits/model-funding', {
        amount_micro: request.amountMicro, idempotency_key: request.key, pairing: request.pairing,
        // The rate shown: the service refuses a new move at any other.
        usd_per_credit: request.rate,
      }), request.currency)
    } catch (error) {
      // Only an answer about the move says nothing moved: not a lost one, a
      // sign-in that ended or a server that was too busy to look.
      outcome = !error?.status || error.status >= 500 || [401, 408, 429].includes(error.status)
        ? fundingUnsure()
        : { refusal: sentence(error.message) || 'That could not be done just now.' }
    }
    // Both balances first, so the outcome never sits beside the old figures.
    await Promise.all([
      load(),
      queryClient.invalidateQueries({ queryKey: mobiusAccountQueries.agent.key }),
      authQueries.provider.statuses.invalidate(queryClient),
    ])
    fundingBusy.current = false
    if (!mounted.current) return
    const elsewhere = Boolean(outcome.refusal) && pairing.current !== request.pairing
    // A check refused by another wallet says nothing about the move itself.
    const unsure = Boolean(outcome.unsure || (elsewhere && checking))
    setFunding({ ...request, ...outcome, elsewhere, unsure, busy: false })
  }, [currentPairing, moved, currency, load, queryClient])

  // Don't unlock another wallet's action if its request started meanwhile.
  const refreshAfterAction = useCallback(async request => {
    await load()
    if (mounted.current) {
      setEarningsResult(current => current === request ? { ...current, busy: '' } : current)
    }
  }, [load])

  // `terms` are what the owner was shown (EarningsPanel): this Möbius refuses
  // them under another pairing, and the service refuses an amount, bank
  // account or quote that changed since, before moving money.
  const movePayout = useCallback(async (action, path, terms) => {
    const shownUnder = terms.pairing
    if (!mounted.current || !shownUnder || pairing.current !== shownUnder) return
    const request = { pairing: shownUnder, busy: action }
    setEarningsResult(request)
    let outcome
    try {
      const result = await post(`/identity/credits/${path}`, terms)
      outcome = payoutOutcome(action, result, currency)
    } catch (error) {
      // A request lost on the way may still have moved money: say so, never
      // that it failed, and let the owner check rather than send it again.
      // The read below shows a quote that replaced the one refused.
      outcome = payoutErrorUncertain(error)
        ? payoutUncertain(action)
        : { refusal: error?.message || 'That could not be done just now.' }
    }
    if (!mounted.current || pairing.current !== shownUnder) return
    if (action !== 'convert' && outcome.provisional) unsettled.current = shownUnder
    const receipt = { ...request, ...outcome }
    setEarningsResult(current => current === request ? receipt : current)
    // Even an interrupted request may have moved money.
    await refreshAfterAction(receipt)
  }, [refreshAfterAction, currency])

  const result = earningsResult?.pairing === summary?.pairing ? earningsResult : null

  // Checking a withdrawal still being confirmed only reads the wallet: the
  // service settles a pending withdrawal while reading, and never starts a
  // new one from a read, even when the old one settled meanwhile.
  const checkPairing = summary?.retryWithdrawal ? summary.pairing : currentPairing
  const checkWithdrawal = useCallback(async () => {
    if (!mounted.current || !checkPairing || pairing.current !== checkPairing) return
    const request = { ...result, pairing: checkPairing, busy: 'check' }
    setEarningsResult(request)
    await refreshAfterAction(request)
  }, [checkPairing, refreshAfterAction, result])

  // A Möbius launched from mobius.you connects to its owner's own wallet: the
  // server asks the launcher for this installation's key, so nobody copies one.
  const pairWithAccount = useCallback(async () => {
    if (!mounted.current) return
    setRefusal(null)
    setNotice(null)
    setBusy(true)
    try {
      await jsonOrThrow(await apiFetch('/identity/credits/pair/account', { method: 'POST' }))
      await load()
    } catch (error) {
      if (mounted.current) {
        setRefusal(error?.message || 'Your credits could not be connected. Try again in a moment.')
      }
    } finally {
      if (mounted.current) setBusy(false)
    }
  }, [load])

  return {
    summary, previous: summary ? null : mobiusAccountQueries.wallet.last(queryClient), terms, busy, notice, refusal, buy, pairWithAccount,
    funding: moved, fundModels,
    earningsBusy: result?.busy ?? '', earningsNotice: result?.text ?? null, earningsRefusal: result?.refusal ?? null,
    checkWithdrawal,
    quoteWithdrawal: ({ pairing: shown, amount_minor, destination_ref }) => (
      movePayout('quote', 'payouts/quote', { pairing: shown, amount_minor, destination_ref })),
    // Names the withdrawal it asks about, so it can never reserve another.
    retryQuote: ({ pairing: shown, payout_id }) => (
      movePayout('requote', `payouts/${payout_id}/quote`, { pairing: shown })),
    confirmWithdrawal: ({ pairing: shown, payout_id, quote_version }) => (
      movePayout('confirm', `payouts/${payout_id}/confirm`, { pairing: shown, quote_version })),
    cancelWithdrawal: ({ pairing: shown, payout_id }) => (
      movePayout('cancel', `payouts/${payout_id}/cancel`, { pairing: shown })),
    keepAsCredits: ({ pairing: shown, amount_micro }) => (
      movePayout('convert', 'v2/payouts/convert', { pairing: shown, amount_micro })),
  }
}
