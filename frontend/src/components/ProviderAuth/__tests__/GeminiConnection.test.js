/* Gemini's Connection box: Sign in with Google or a key, then Claude-style Reconnect and Disconnect…. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import GeminiConnection, { DisconnectConfirm, GEMINI_CONNECTIONS, connectWith, geminiKeyRecord } from '../GeminiConnection.jsx'

function render(props = {}) {
  const client = new QueryClient()
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(GeminiConnection, props),
  ))
  client.clear()
  return html
}

const text = html => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ')

test('not connected: Sign in with Google (Google Cloud) leads, keys fold under one row', () => {
  const html = text(render())
  assert.match(html, /Sign in with Google .*Google AI Pro and Ultra include monthly Cloud credits/)
  assert.match(html, /Connect with an API key instead AI Studio key or Agent Platform key/)
  assert.doesNotMatch(html, /Where should Gemini run|AI Studio API key|Save and connect/, 'no AI Studio sign-in; keys stay folded until opened')
  assert.doesNotMatch(html, /Connected|Disconnect|Reconnect/)
})

test('not connected: Cloud project setup is offered folded, between the sign-in and the keys', () => {
  const html = text(render())
  assert.match(html, /monthly Cloud credits.*New to Google Cloud\? Set up a project first, then sign in .*Connect with an API key instead/)
  assert.doesNotMatch(html, /Turn on the Agent Platform API/, 'the steps stay folded until opened')
})

test('Cloud setup: three steps in order, each linking to Google’s own page for it', async () => {
  const { CloudSetupSteps, CLOUD_SETUP_STEPS } = await import('../GoogleCloudSignIn.jsx')
  assert.deepEqual(CLOUD_SETUP_STEPS.map(step => step.title), ['Create a project', 'Turn on billing for it', 'Turn on the Agent Platform API'])
  const html = renderToStaticMarkup(createElement(CloudSetupSteps))
  for (const step of CLOUD_SETUP_STEPS) {
    assert.match(step.link, /^https:\/\/console\.cloud\.google\.com\//)
    assert.ok(html.includes(`href="${step.link.replaceAll('&', '&amp;')}" target="_blank" rel="noopener noreferrer"`))
  }
})

test('each key says what a first-time owner needs and links to that setup', () => {
  const [studio, platform] = GEMINI_CONNECTIONS
  assert.match(studio.help, /makes a project and a key for you.*needs billing/)
  assert.equal(studio.setup.label, 'Set up billing')
  assert.match(platform.help, /Express mode keys work without billing.*Agent Platform API turned on/)
  assert.match(platform.setup.link, /enableapi\?apiid=aiplatform\.googleapis\.com$/)
})

test('connected: Reconnect and Disconnect… sit together, other ways fold away', () => {
  const html = text(render({ active: 'agent_platform' }))
  assert.match(html, /Reconnect Disconnect… Other ways to connect/)
  assert.doesNotMatch(html, /Sign in with Google|API key/, 'the other ways stay folded until opened')
})

test('each key is kept from agents and allowed only on its own Gemini endpoints', () => {
  const [studio, platform] = GEMINI_CONNECTIONS
  assert.deepEqual(geminiKeyRecord(studio, 'k').grants, {
    agents: false,
    sites: [{ host: 'generativelanguage.googleapis.com', methods: ['GET', 'POST'], paths: ['/v1beta/models', '/v1beta/models/*'] }],
  })
  assert.deepEqual(geminiKeyRecord(platform, 'k').grants.sites, [{
    host: 'aiplatform.googleapis.com', methods: ['GET', 'POST'],
    paths: ['/v1/publishers/google/models', '/v1/publishers/google/models/*'],
  }])
  assert.deepEqual(geminiKeyRecord(platform, 'k').inject, { type: 'header', name: 'x-goog-api-key' })
  assert.deepEqual(GEMINI_CONNECTIONS.map(c => c.key), ['gemini', 'gemini-agent-platform'])
})

test('the Connection box names the way in use and, for a sign-in, its project', async () => {
  const { geminiConnectionDetails } = await import('../GeminiConnection.jsx')
  assert.deepEqual(geminiConnectionDetails({ authenticated: false, connection: 'ai_studio' }), [])
  assert.deepEqual(geminiConnectionDetails({ authenticated: true, connection: 'ai_studio' }), [
    { label: 'Connected with', value: 'AI Studio key' },
    { label: 'Key', value: 'Saved in Settings › Keys' },
  ])
  const rows = geminiConnectionDetails({
    authenticated: true, connection: 'google_cloud', project: { id: 'proj-123456', name: 'My First Project' },
  })
  assert.deepEqual(rows.map(row => row.label), ['Connected with', 'Project'])
  assert.equal(rows[0].value, 'Google Cloud sign-in')
  assert.match(text(renderToStaticMarkup(rows[1].value)), /My First Project proj-123456/)
})

test('Google Cloud sign-in: the button spins until Google’s link is ready, then opens it', async () => {
  const { default: GoogleCloudSignIn, SIGN_IN_BUTTON } = await import('../GoogleCloudSignIn.jsx')
  const client = new QueryClient()
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(GoogleCloudSignIn)))
  client.clear()
  assert.match(html, /<button[^>]*disabled=""[^>]*aria-busy="true"[^>]*><progress class="pa__spinner"[^>]*><\/progress>Sign in with Google<\/button>/)
  assert.deepEqual(SIGN_IN_BUTTON.ready, { label: 'Sign in with Google', busy: false })
  assert.deepEqual(SIGN_IN_BUTTON.failed, { label: 'Try again', busy: false })
})

test('Google Cloud sign-in: the sealed state rides back with the pasted code', async () => {
  const { signInState } = await import('../GoogleCloudSignIn.jsx')
  assert.equal(signInState('https://accounts.google.com/o/oauth2/auth?client_id=x&state=sealed-abc&scope=y'), 'sealed-abc')
  assert.equal(signInState('not a url'), '')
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
  const forgot = []
  return { keys, saved, calls, forgot, forgetCloud: () => { forgot.push(true) } }
}

const [studio, platform] = GEMINI_CONNECTIONS

test('reconnecting with a mistyped key leaves the working key in place', async () => {
  const vault = fakeVault(400, { gemini: 'good-key' })
  await assert.rejects(connectWith(studio, 'typo', vault), /Google did not accept this key/)
  assert.equal(vault.saved.gemini, 'good-key', 'the saved key is untouched')
  assert.deepEqual(vault.saved, { gemini: 'good-key' }, 'the staging copy is gone')
  assert.deepEqual(vault.calls.filter(([, name]) => name === 'gemini'), [], 'nothing touched the key in use')
  assert.equal(vault.forgot.length, 0)
})

test('a check Google cannot answer is "try again", never a refusal, and changes nothing', async () => {
  for (const status of [429, 500, 503, 'down']) {
    const vault = fakeVault(status, { gemini: 'good-key' })
    await assert.rejects(connectWith(studio, 'maybe-fine', vault), /Could not check the key with Google just now/)
    assert.deepEqual(vault.saved, { gemini: 'good-key' })
  }
})

test('only 400, 401 and 403 count as Google refusing the key', async () => {
  for (const status of [400, 401, 403]) {
    await assert.rejects(connectWith(platform, 'k', fakeVault(status)), /did not accept this key/)
  }
})

test('a key Google accepts replaces the saved one, then the other connections go', async () => {
  const vault = fakeVault(200, { gemini: 'old-key', 'gemini-agent-platform': 'other' })
  await connectWith(studio, 'new-key', vault)
  assert.deepEqual(vault.saved, { gemini: 'new-key' }, 'saved under its own name, the other key and the staging copy removed')
  assert.equal(vault.forgot.length, 1, 'a Google Cloud sign-in is signed out too')
  const order = vault.calls.map(([action, name]) => `${action}:${name}`)
  assert.ok(order.indexOf('use:gemini-checking') < order.indexOf('put:gemini'), 'checked before the saved key is overwritten')
  assert.ok(order.indexOf('put:gemini') < order.indexOf('revoke:gemini-agent-platform'), 'the other key goes only after the new one is saved')
})

test('disconnecting a Google Cloud sign-in says Möbius only forgets it and points to Google for the rest', () => {
  const client = new QueryClient()
  const html = text(renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(DisconnectConfirm, { active: 'google_cloud', onCancel() {}, onDisconnected() {} }),
  )))
  client.clear()
  assert.match(html, /Möbius forgets this sign-in/)
  assert.match(html, /stays until you remove it in Google’s account permissions/)
  assert.doesNotMatch(html, /also removed from your Google account/, 'Möbius no longer revokes at Google')
})
