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
  price_micro: 400_000, price: '0.40', max_price_micro: 500_000, max_price: '0.50', currency: 'usd',
}

function render(element, balance) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryOnMount: false } } })
  if (balance) client.setQueryData(['credits-balance'], balance)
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
  assert.match(button(html, 'Pay 400 credits'), /aria-disabled="true"/)
  assert.doesNotMatch(button(html, 'Pay 400 credits'), / disabled=""/)
  assert.doesNotMatch(button(html, 'Cancel'), /disabled/)
  assert.match(html, /By @ana · in Market/)
  assert.doesNotMatch(html, />500|\$0\.50/)
  // The price in credits, named by the question, with its money under it.
  assert.match(html, /<h2[^>]*><span class="canvas-credits__sr">Confirm your purchase: <\/span>400 credits<\/h2><span class="canvas-credits__unit">\$0\.40</)
})

test('a payment the balance cannot cover offers credits instead of Pay', () => {
  const sheet = (balance, props) => render(createElement(AppCreditsPaymentDialog, {
    appId: 1, appName: 'Market', payment: PAYMENT, busy: false, error: '',
    onCancel: noop, onPay: noop, onClose: noop, onAddCredits: noop, ...props,
  }), { currency: 'gbp', available_micro: 100_000, available: '0.10', ...balance })
  const short = sheet({})
  assert.match(short, /You have 100 credits to spend in apps\. You need 300 more\./)
  assert.match(short, /You can’t pay for this yet/)
  button(short, 'Add credits')
  assert.doesNotMatch(short, />Pay 400/)

  // Where Settings can't be opened it says where to go, and Pay stays off.
  const elsewhere = sheet({}, { onAddCredits: undefined })
  assert.match(elsewhere, /in Settings under Möbius, then come back/)
  assert.match(button(elsewhere, 'Pay 400 credits'), / disabled=""/)

  const disputed = sheet({ available_micro: 9_000_000, available: '9.00', restriction: 'disputed' })
  assert.match(disputed, /being disputed/)
  assert.match(button(disputed, 'Pay 400 credits'), / disabled=""/)
  assert.doesNotMatch(disputed, />Add credits</)

  const enough = sheet({ available_micro: 9_000_000, available: '9.00' })
  assert.match(enough, /You have 9,000 credits to spend in apps\./)
  assert.doesNotMatch(button(enough, 'Pay 400 credits'), / disabled=""/)
})

test('in the iPhone app a payment the balance cannot cover never points to buying credits', () => {
  for (const onAddCredits of [noop, undefined]) {
    const html = render(createElement(AppCreditsPaymentDialog, {
      appId: 1, appName: 'Market', payment: PAYMENT, busy: false, error: '',
      onCancel: noop, onPay: noop, onClose: noop, onAddCredits, forSale: false,
    }), { currency: 'gbp', available_micro: 100_000, available: '0.10' })
    assert.match(html, /You have 100 credits to spend in apps\. You need 300 more\./)
    assert.match(html, />Nothing has been paid\.</)
    assert.match(button(html, 'Pay 400 credits'), / disabled=""/)
    assert.doesNotMatch(html, /Add credits/)
  }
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
  const held = row({ available_micro: 2_250_000, currency: 'gbp' })
  assert.match(held, /aria-label="Credits, 2,250 credits available"/)
  assert.match(held, /balance-figure">2,250<\/span><span class="mobius-account__balance-unit">credits</)
  const owed = row({ available_micro: 0, owed_micro: 1_250_000, currency: 'gbp' })
  assert.match(owed, /aria-label="Credits, you owe 1,250 credits"/)
  assert.match(owed, /balance-figure">1,250<\/span><span class="mobius-account__balance-unit">credits owed</)
  for (const html of [held, owed]) assert.doesNotMatch(html, /£/)
})

test('the account page Credits row names only what the Credits page offers', () => {
  const summary = { mode: 'customer', balance: { available_micro: 2_250_000, currency: 'usd' }, earnings: { earned: '0.00' } }
  const row = (forSale, terms = { creator_market_enabled: true }) =>
    render(createElement(CreditsLink, { summary, terms, onOpen: noop, forSale }))
  assert.match(row(true), />Buy credits, see activity and withdraw earnings</)
  assert.match(row(false), />See activity and withdraw earnings</)
  // Credits that only pay for Möbius models: nobody earns any.
  assert.match(row(true, { creator_market_enabled: false }), />Buy credits and see activity</)
  assert.match(row(false, { creator_market_enabled: false }), />See activity</)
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
  assert.match(html, /400 credits/)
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
