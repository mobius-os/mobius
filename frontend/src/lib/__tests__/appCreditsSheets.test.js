import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { answerRefusalSheet } from '../creditsPayment.js'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

// Render the credits payment sheet with real React.
const vite = await createSsrRenderServer()
const { AppCreditsPaymentDialog } =
  await vite.ssrLoadModule('/src/components/AppCanvas/AppCreditsDialogs.jsx')
const { CreditsLink } = await vite.ssrLoadModule('/src/components/SettingsView/MobiusAccountPage.jsx')
const { default: AppConsentPanel } =
  await vite.ssrLoadModule('/src/components/AppCanvas/AppConsentPanel.jsx')
after(() => vite.close())

const PAYMENT = {
  id: 'p1', app_name: 'Market', seller: 'ana', app: 'prompts', action: 'run',
  description: 'Run: Meeting notes',
  price_micro: 400_000, price: '0.40', max_price_micro: 500_000, max_price: '0.50', currency: 'gbp',
}

function render(element) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryOnMount: false } } })
  try {
    return renderToStaticMarkup(createElement(QueryClientProvider, { client }, element))
  } finally {
    client.clear()
  }
}

function button(html, label) {
  const match = new RegExp(`<button[^>]*>${label}</button>`).exec(html)
  assert.ok(match, `no ${label} button in ${html}`)
  return match[0]
}

const noop = () => {}

test('Pay is off when the payment sheet first appears', () => {
  const html = render(createElement(AppCreditsPaymentDialog, {
    appId: 1, appName: 'Market', payment: PAYMENT, busy: false, error: '',
    onCancel: noop, onPay: noop, onClose: noop,
  }))
  // Off without `disabled`, so presses on it still restart the arming wait.
  assert.match(button(html, 'Pay £0.40 in credits'), /aria-disabled="true"/)
  assert.doesNotMatch(button(html, 'Pay £0.40 in credits'), / disabled=""/)
  assert.doesNotMatch(button(html, 'Cancel'), /disabled/)
  assert.match(html, /By @ana · in Market/)
  assert.doesNotMatch(html, /£0\.50/)
  // The headline reads like the wallet: the figure, then "in credits".
  assert.match(html, /canvas-credits__figure">£0\.40<\/span><span class="canvas-credits__unit">in credits</)
  assert.doesNotMatch(html, />credits</)
})

test('a listing-bound payment names the credits wallet, not a creator handle', () => {
  const html = render(createElement(AppCreditsPaymentDialog, {
    appId: 1, appName: 'Market', payment: { ...PAYMENT, listing_id: 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee' },
    busy: false, error: '', onCancel: noop, onPay: noop, onClose: noop,
  }))
  assert.match(html, /Credits wallet @ana · in Market/)
  assert.doesNotMatch(html, /By @ana/)
})

const CONSENT = {
  app_id: 7, app_name: 'Market', app_description: '', digest: 'd', is_update: false,
  baseline: 'You can change this later.',
  rows: [{ id: 'spend_credits', title: 'Spend your credits on paid features',
    text: 'Its service can request Pay for: a creator not yet verified (prompts).' }],
}

test('a permission review whose creators cannot be checked shows why and cannot be allowed', () => {
  const html = render(createElement(AppConsentPanel, {
    appId: 7, appName: 'Market',
    request: { ...CONSENT, blocked: { code: 'not_paired',
      message: 'This Möbius is not connected to a credits service yet.' } },
  }))
  assert.match(html, /role="alert">This Möbius is not connected to a credits service yet\. Allow access is unavailable/)
  button(html, 'Try again')
  button(html, 'Not now')
  assert.doesNotMatch(html, /Allow access<\/button>/)
})

test('a permission review that can be checked offers Allow access', () => {
  const html = render(createElement(AppConsentPanel, { appId: 7, appName: 'Market', request: CONSENT }))
  button(html, 'Allow access')
  assert.doesNotMatch(html, /Try again|role="alert"/)
})

test('the account page Credits row reads its figure like the wallet', () => {
  const summary = balance => ({ mode: 'customer', service_host: 'www.mobius.you', balance })
  const row = balance => render(createElement(CreditsLink, { summary: summary(balance), onOpen: noop }))
  const held = row({ balance: '2.25', available: '2.25', currency: 'gbp' })
  assert.match(held, /aria-label="Credits wallet, £2\.25 in credits available"/)
  assert.match(held, /balance-figure">£2\.25<\/span><span class="mobius-account__balance-unit">in credits</)
  const owed = row({ balance: '-1.25', available: '0.00', currency: 'gbp' })
  assert.match(owed, /aria-label="Credits wallet, you owe £1\.25 in credits"/)
  assert.match(owed, /balance-figure">£1\.25<\/span><span class="mobius-account__balance-unit">owed in credits</)
  // Never a bare unit after a currency figure, as in "£2.25 credits".
  for (const html of [held, owed]) assert.doesNotMatch(html, /\d credits|>credits( owed)?</)
})

test('a superseded question says nothing about settlement, even with an older server', () => {
  const refusal = answerRefusalSheet({ detail: {
    code: 'payment_gone', message: 'That payment is no longer waiting. Try it again in the app.',
  } })
  const html = render(createElement(AppCreditsPaymentDialog, {
    appId: 1, appName: 'Market', payment: PAYMENT, busy: false, error: '', refusal,
    onCancel: noop, onPay: noop, onClose: noop,
  }))
  assert.match(html, /This request is no longer open/)
  assert.match(html, /role="alert">Check your wallet for the payment status\.</)
  assert.doesNotMatch(html, /didn’t go through|Try it again|failed|Taken from|>Pay |>Cancel</)
  button(html, 'Close')
  assert.match(html, /0\.40/)
})

test('a payment answered already says so, and never that it failed', () => {
  const html = render(createElement(AppCreditsPaymentDialog, {
    appId: 1, appName: 'Market', payment: PAYMENT, busy: false, error: '',
    refusal: { title: 'Already paid', message: 'You already paid for this.', failed: false },
    onCancel: noop, onPay: noop, onClose: noop,
  }))
  assert.match(html, />Already paid</)
  assert.match(html, /role="alert">You already paid for this.</)
  assert.doesNotMatch(html, /didn’t go through|Try it again/)
  button(html, 'Close')
  assert.doesNotMatch(html, />Pay /)
})

test('a retry never promises that an earlier payment failed or can be cancelled', () => {
  const props = {
    appId: 1, appName: 'Market', payment: { ...PAYMENT, retrying: true },
    busy: false, error: '', onCancel: noop, onPay: noop, onClose: noop,
  }
  const waiting = render(createElement(AppCreditsPaymentDialog, props))
  assert.match(waiting, /Cancel stops this retry, not the earlier payment/)
  assert.doesNotMatch(waiting, /Nothing is paid/)
  const ended = render(createElement(AppCreditsPaymentDialog, {
    ...props, refusal: { title: 'Payment failed', message: 'Try again', failed: true },
  }))
  assert.match(ended, /Check your wallet for the earlier payment/)
  assert.doesNotMatch(ended, /Payment failed|Try again|>Pay /)
})

const EARLIER = {
  ...PAYMENT, earlier_payment: { charge_id: '12345678-1234-4567-89ab-123456789abc', paid_at: '2026-12-01T10:00:00+00:00' },
}

test('an earlier payment asks whose it was, never to pay again', () => {
  const html = render(createElement(AppCreditsPaymentDialog, {
    appId: 1, appName: 'Market', payment: EARLIER, busy: false, error: '',
    onCancel: noop, onPay: noop, onClose: noop,
  }))
  assert.match(html, /Earlier payment found/)
  assert.match(html, /canvas-credits__figure">£0\.40<\/span><span class="canvas-credits__unit">already paid</)
  assert.match(html, /Credits wallet @ana · paid Dec 1, 2026/)
  assert.match(html, /12345678-1234-4567-89ab-123456789abc/)
  assert.match(html, /If it was for Market, use it and nothing more is charged\./)
  // Using it arms like Pay; disowning it is a plain, deliberate press.
  assert.match(button(html, 'Use this payment'), /aria-disabled="true"/)
  assert.doesNotMatch(button(html, 'Not this app&#x27;s'), /disabled/)
  assert.doesNotMatch(html, /Pay £0\.40 in credits|Confirm your purchase/)
})

test('a closed earlier-payment question shows the plain notice', () => {
  const html = render(createElement(AppCreditsPaymentDialog, {
    appId: 1, appName: 'Market', payment: EARLIER, busy: false, error: '',
    refusal: { title: 'This request is no longer open', message: 'Check your wallet for the payment status.' },
    onCancel: noop, onPay: noop, onClose: noop,
  }))
  assert.match(html, /This request is no longer open/)
  assert.doesNotMatch(html, /Use this payment|Not this app/)
  assert.match(button(html, 'Close'), /button/)
})
