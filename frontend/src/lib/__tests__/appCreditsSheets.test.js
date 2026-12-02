import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

// Render the credits payment sheet with real React.
const vite = await createSsrRenderServer()
const { AppCreditsPaymentDialog } =
  await vite.ssrLoadModule('/src/components/AppCanvas/AppCreditsDialogs.jsx')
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
  assert.match(html, /pays at most £0.50 in credits/)
})

test('a payment no longer waiting keeps its sheet with the reason and only a Close', () => {
  const html = render(createElement(AppCreditsPaymentDialog, {
    appId: 1, appName: 'Market', payment: PAYMENT,
    busy: false, error: '', refusal: {
      title: 'This payment didn’t go through', failed: true,
      message: 'That payment is no longer waiting. Try it again in the app.',
    },
    onCancel: noop, onPay: noop, onClose: noop,
  }))
  assert.match(html, /role="alert">That payment is no longer waiting. Try it again in the app.</)
  assert.match(html, /didn’t go through/)
  button(html, 'Close')
  assert.doesNotMatch(html, />Pay /)
  assert.match(html, /0.40/)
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
