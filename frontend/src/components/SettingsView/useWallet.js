/**
 * Wiring Settings → Credits to the credits wallet of a paired Möbius.
 *
 * The wallet lives on the credits service and changes without this screen:
 * every paid app run spends from it. So the figures are read again whenever
 * the owner comes back to the window, not only when Settings opens.
 *
 * The purchase terms (currency, amounts, waiver) belong to the service this
 * Möbius is paired with. Pairing again can point it at another service, so
 * terms carry the `pairing` they were read under and are only shown, and only
 * bought with, while that is still the current pairing.
 *
 * Earnings live there too: what other people's paid runs of this owner's apps
 * brought in, the Stripe account they are withdrawn to, and keeping them as
 * credits instead. The service is the authority on every amount; this screen
 * only asks and shows its answer.
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { apiFetch, jsonOrThrow } from '../../api/client.js'
import {
  checkoutPage, openStripeWindow, payoutOutcome, settleTopup, termsFor,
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

export function useWallet({ active }) {
  const [summary, setSummary] = useState(null)
  const [readTerms, setReadTerms] = useState(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState(null)
  const [refusal, setRefusal] = useState(null)
  const [earningsBusy, setEarningsBusy] = useState('')
  const [earningsNotice, setEarningsNotice] = useState(null)
  const [earningsRefusal, setEarningsRefusal] = useState(null)
  // Bumped whenever a payout may have written the ledger, so Recent activity
  // reads its history again even when the spendable balance did not move.
  const [activityRevision, setActivityRevision] = useState(0)
  const generation = useRef(0)
  const pairing = useRef(null)
  const mounted = useRef(false)
  const checkout = useRef(null)
  const returning = useRef(null)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      generation.current += 1
      checkout.current?.abort()
      if (returning.current) window.removeEventListener('focus', returning.current)
    }
  }, [])

  const load = useCallback(async () => {
    const mine = (generation.current += 1)
    let next
    try {
      next = await read('/identity/credits')
    } catch {
      // Unreadable: the Credits page says so (showsCreditsRow keeps its row).
      next = { mode: 'unknown' }
    }
    if (!mounted.current || mine !== generation.current) return
    const nextPairing = next?.mode === 'customer' ? next.pairing ?? null : null
    // History is keyed by pairing (ActivityWindow), so another service's never sits under this balance.
    pairing.current = nextPairing
    setSummary(next)
    // A fresh earnings read states where a withdrawal stands, so it replaces
    // anything said provisionally about one. Its absence there does not show
    // that the withdrawal went through, so nothing is said in its place.
    if (next?.earnings) setEarningsNotice(said => (said?.provisional ? null : said))
  }, [])

  useEffect(() => {
    if (!active) return undefined
    void load()
    const again = () => { if (document.visibilityState !== 'hidden') void load() }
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
    if (!active || !currentPairing || terms) return undefined
    let current = true
    read('/identity/credits/purchase-terms').then(body => {
      if (!current) return
      // Read under the pairing this screen shows: keep them. Under another
      // (paired again meanwhile): read the summary again rather than show them.
      if (body?.pairing === pairing.current) setReadTerms(body)
      else void load()
    }).catch(() => {
      // Without the service's amounts the buy control stays hidden rather
      // than offering amounts it may refuse, until the next refresh below.
    })
    return () => { current = false }
    // `summary`, not only `currentPairing`: each refresh (focus, return to the
    // window) brings a new summary, so terms that failed to load are read again.
  }, [active, summary, currentPairing, terms, load])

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

  const currency = summary?.balance?.currency || terms?.currency

  /**
   * Run one earnings action, then read the wallet and its history again
   * whatever happened: a refused or interrupted request may still have
   * moved money.
   */
  const earningsAction = useCallback(async (action, run) => {
    if (!mounted.current) return
    setEarningsBusy(action)
    setEarningsNotice(null)
    setEarningsRefusal(null)
    try {
      await run()
    } catch (error) {
      if (mounted.current) setEarningsRefusal(error?.message || 'That could not be done just now.')
    } finally {
      if (mounted.current) {
        setEarningsBusy('')
        setActivityRevision(revision => revision + 1)
        void load()
      }
    }
  }, [load])

  // The payout account is connected, changed or disconnected only on the
  // credits service's own signed-in page, which opens in a new tab: a key in
  // this Möbius can never send the owner's earnings elsewhere. The wallet is
  // read again when the owner comes back to this tab.
  const payoutsOpened = useCallback(() => {
    if (returning.current) return
    const back = () => {
      window.removeEventListener('focus', back)
      returning.current = null
      if (mounted.current) void load()
    }
    returning.current = back
    window.addEventListener('focus', back)
  }, [load])

  // `terms` are what the owner confirmed (EarningsPanel's confirmationTerms):
  // this Möbius refuses them under another pairing, and the service refuses
  // an amount or payout account that changed since, before moving money.
  const movePayout = useCallback((action, terms = {}) => earningsAction(action, async () => {
    const { pairing: shownUnder, amount_micro, destination } = terms
    const outcome = payoutOutcome(action, await post(`/identity/credits/${action}`,
      { pairing: shownUnder, amount_micro, destination }), currency)
    if (mounted.current) setEarningsNotice(outcome)
  }), [earningsAction, currency])

  // Checking a withdrawal still being confirmed only reads the wallet: the
  // service settles a pending withdrawal while reading, and never starts a
  // new one from a read, even when the old one settled meanwhile.
  const checkWithdrawal = useCallback(async () => {
    if (!mounted.current) return
    setEarningsBusy('check')
    setEarningsNotice(null)
    setEarningsRefusal(null)
    await load()
    if (mounted.current) {
      setEarningsBusy('')
      setActivityRevision(revision => revision + 1)
    }
  }, [load])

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
    summary, terms, busy, notice, refusal, buy, pairWithAccount,
    earningsBusy, earningsNotice: earningsNotice?.text ?? null, earningsRefusal, activityRevision,
    payoutsOpened, checkWithdrawal,
    withdraw: terms => movePayout('withdraw', terms),
    keepAsCredits: terms => movePayout('convert', terms),
  }
}
