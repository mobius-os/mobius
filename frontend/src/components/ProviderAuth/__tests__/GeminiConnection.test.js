/* Gemini's Connection box: get an AI Studio key, paste it, and turn on billing in AI Studio when wanted. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import GeminiConnection, {
  AI_STUDIO, BillingSteps, DisconnectConfirm, GEMINI_KEY, GEMINI_PAID_ONLY_MODELS,
  connectWith, geminiConnectionDetails, geminiKeyRecord,
} from '../GeminiConnection.jsx'

function render(element) {
  const client = new QueryClient()
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client }, element))
  client.clear()
  return html
}

const text = html => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ')

test('not connected: two numbered steps with upfront prepaid guidance before the key field and detailed billing folded', () => {
  const html = render(createElement(GeminiConnection))
  assert.match(text(html), /1 Create or copy an API key in Google AI Studio Some models are free to use\..* Open AI Studio/)
  assert.match(text(html), /Using a prepaid account\? Add at least \$5 in AI Studio to get started, and keep your balance above \$0 to use Gemini\. Add funds/)
  assert.match(text(html), /2 Paste it here AI Studio API key .*Save and connect/)
  assert.ok(html.includes(`href="${AI_STUDIO.keys}" target="_blank" rel="noopener noreferrer"`))
  assert.ok(html.includes(`href="${AI_STUDIO.billing}" target="_blank" rel="noopener noreferrer"`))
  assert.ok(html.indexOf('Using a prepaid account?') < html.indexOf('<input'), 'prepaid guidance precedes the key input')
  assert.doesNotMatch(html, /AIza/, 'placeholder is not format-specific')
  assert.match(text(html), /How to set up billing For Gemini 4 Neon and Carbon, and higher limits/)
  assert.doesNotMatch(text(html), /Set up billing/, 'the detailed billing steps stay folded until opened')
  assert.doesNotMatch(text(html), /Free, no card/, 'does not promise no card when prepaid accounts need funds')
  assert.doesNotMatch(text(html), /Sign in with Google|Agent Platform|Google Cloud/, 'an AI Studio key is the only way to connect')
})

test('the key field has a visible label tied to its input', () => {
  const html = render(createElement(GeminiConnection))
  const labelFor = html.match(/<label class="gemini-connection__field-label" for="([^"]+)">AI Studio API key<\/label>/)?.[1]
  assert.ok(labelFor, 'the key field has a visible label')
  assert.match(html, new RegExp(`<input[^>]*id="${labelFor.replace(/[^\w-]/g, '\\$&')}"[^>]*type="password"`))
})

test('connected: Replace key, Disconnect…, prepaid balance line, and folded billing steps', () => {
  const html = text(render(createElement(GeminiConnection, { connected: true })))
  assert.match(html, /Replace key Disconnect… On Prepay, Gemini stops working when your balance reaches \$0\. How to set up billing/)
  assert.doesNotMatch(html, /Paste it here|Set up billing/)
})

test('the billing steps lead to AI Studio’s projects page, where Google’s Set up billing button is', () => {
  const html = render(createElement(BillingSteps))
  assert.match(text(html), /1 Open your projects in AI Studio .*2 Press “Set up billing” next to your project .*3 Prepay at least \$5/)
  assert.ok(html.includes(`href="${AI_STUDIO.projects}"`))
  assert.match(text(html), /Google AI Pro or Ultra\? Claim your monthly credits/)
  // A zero Prepay balance stops every key on that billing account, free models included.
  assert.match(text(html), /On Prepay, every key on that billing account stops working when the balance reaches \$0\./)
  assert.doesNotMatch(text(html), /Paid models stop when/)
})

test('the connected rows name the key and link to AI Studio for billing and usage', () => {
  assert.deepEqual(geminiConnectionDetails({ authenticated: false }), [])
  const rows = geminiConnectionDetails({ authenticated: true })
  assert.deepEqual(rows.slice(0, 2), [
    { label: 'Connected with', value: 'AI Studio key' },
    { label: 'Key', value: 'Saved in Settings › Keys' },
  ])
  assert.equal(rows[2].label, 'Billing and usage')
  assert.ok(renderToStaticMarkup(rows[2].value).includes(`href="${AI_STUDIO.billing}"`))
})

test('the key is kept from agents and allowed only on Gemini’s model endpoints', () => {
  assert.equal(GEMINI_KEY.name, 'gemini')
  assert.deepEqual(geminiKeyRecord('k').grants, {
    agents: false,
    sites: [{ host: 'generativelanguage.googleapis.com', methods: ['GET', 'POST'], paths: ['/v1beta/models', '/v1beta/models/*'] }],
  })
  assert.deepEqual(geminiKeyRecord('k').inject, { type: 'header', name: 'x-goog-api-key' })
})

test('Neon and Carbon are marked as paid-only, the free-tier models are not', () => {
  assert.deepEqual([...GEMINI_PAID_ONLY_MODELS].sort(), ['gemini-4-carbon', 'gemini-4-neon'])
  assert.equal(GEMINI_PAID_ONLY_MODELS.has('gemini-3.8-flash'), false)
})

/** A vault that remembers what is saved, answers the key check with `status`, and logs its calls. */
function fakeVault(status, saved = {}) {
  const calls = []
  const keys = {
    put: async (name, record) => { calls.push(['put', name]); saved[name] = record.value; return { ok: true } },
    revoke: async (name) => { calls.push(['revoke', name]); delete saved[name]; return { ok: true } },
    use: async (name) => {
      calls.push(['use', name])
      if (status === 'down') throw new Error('network')
      return { ok: status >= 200 && status < 300, status, headers: new Headers() }
    },
  }
  return { keys, saved, calls }
}

test('replacing with a mistyped key leaves the working key in place', async () => {
  const vault = fakeVault(400, { gemini: 'good-key' })
  await assert.rejects(connectWith('typo', vault), /Google did not accept this key/)
  assert.deepEqual(vault.saved, { gemini: 'good-key' }, 'the saved key is untouched and the staging copy is gone')
  assert.deepEqual(vault.calls.filter(([, name]) => name === 'gemini'), [], 'nothing touched the key in use')
})

test('a check Google cannot answer is "try again", never a refusal, and changes nothing', async () => {
  for (const status of [429, 500, 503, 'down']) {
    const vault = fakeVault(status, { gemini: 'good-key' })
    await assert.rejects(connectWith('maybe-fine', vault), /Could not check the key with Google just now/)
    assert.deepEqual(vault.saved, { gemini: 'good-key' })
  }
})

test('only 400, 401 and 403 count as Google refusing the key', async () => {
  for (const status of [400, 401, 403]) {
    await assert.rejects(connectWith('k', fakeVault(status)), /did not accept this key/)
  }
})

test('a key Google accepts replaces the saved one only after the check', async () => {
  const vault = fakeVault(200, { gemini: 'old-key' })
  await connectWith('new-key', vault)
  assert.deepEqual(vault.saved, { gemini: 'new-key' }, 'saved under its own name, the staging copy removed')
  const order = vault.calls.map(([action, name]) => `${action}:${name}`)
  assert.ok(order.indexOf('use:gemini-checking') < order.indexOf('put:gemini'), 'checked before the saved key is overwritten')
})

test('disconnecting says the key leaves Möbius but keeps working in AI Studio', () => {
  const html = text(render(createElement(DisconnectConfirm, { onCancel() {}, onDisconnected() {} })))
  assert.match(html, /The saved key is deleted from this Möbius; it keeps working in AI Studio until you delete it there/)
})
