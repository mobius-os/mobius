import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { GOOGLE_EMAIL_STYLE_KEY, GOOGLE_STATUS_KEY } from '../googleConnection.js'

const vite = await createSsrRenderServer()
const { default: GoogleConnection } = await vite.ssrLoadModule('/src/components/SettingsView/GoogleConnection.jsx')
after(() => vite.close())

const service = (key, connected) => ({ key, name: key, connected, notGranted: [], detail: connected ? '' : 'Not granted on the sign-in screen.', signedInAt: null })
const status = services => ({
  redirectUri: '', setupUrl: '', clientId: 'sample-client', clientKey: 'Google', vaultKey: 'Google',
  clientLocked: false, clientOpen: true, account: 'person@example.com', services,
})

function render(services, style) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  try {
    client.setQueryData(GOOGLE_STATUS_KEY, status(services))
    if (style) client.setQueryData(GOOGLE_EMAIL_STYLE_KEY, style)
    return renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(GoogleConnection, { expanded: true, active: false })))
  } finally {
    client.clear()
  }
}

test('the writing style is offered only while Gmail is connected', () => {
  assert.doesNotMatch(render([service('gmail', false), service('drive', true)]), /Email writing style/)
  assert.match(render([service('gmail', true)]), /Email writing style/)
})

test('before learning, the owner picks how many sent emails to read and sees what stays private', () => {
  const html = render([service('gmail', true)], { status: 'none', sample: { default: 100, min: 4, max: 200 } })
  const input = html.match(/<input[^>]*name="sample_size"[^>]*>/)?.[0] || ''
  for (const attribute of ['type="number"', 'min="4"', 'max="200"', 'value="100"']) assert.ok(input.includes(attribute), attribute)
  assert.match(html, /No AI model sees your mail, and no text from it is kept/)
  assert.match(html, />Learn my writing style</)
})

test('a saved style is shown for review, and a skill Möbius did not write is left alone', () => {
  const ready = render([service('gmail', true)], { status: 'ready', content: '# Email writing style\nKeep emails concise.' })
  assert.match(ready, /<pre class="settings-google__style"># Email writing style\nKeep emails concise.<\/pre>/)
  assert.doesNotMatch(ready, /Learn my writing style/)
  const blocked = render([service('gmail', true)], { status: 'blocked', message: 'Another skill already uses the name.' })
  assert.match(blocked, /Another skill already uses the name/)
  assert.doesNotMatch(blocked, /<input/)
})
