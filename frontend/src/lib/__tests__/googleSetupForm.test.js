import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { GOOGLE_STATUS_KEY } from '../googleConnection.js'

const vite = await createSsrRenderServer()
const { default: GoogleConnection } = await vite.ssrLoadModule('/src/components/SettingsView/GoogleConnection.jsx')
after(() => vite.close())

const SETUP_URL = 'https://console.example.test/setup?clientType=web'
const REDIRECT_URI = 'https://mobius.example.test/api/connectors/oauth/callback'

test('the setup step offers the Google Cloud link to copy when tapping it opens nothing', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  try {
    client.setQueryData(GOOGLE_STATUS_KEY, {
      redirectUri: REDIRECT_URI, setupUrl: SETUP_URL, clientId: '', clientKey: '', vaultKey: 'Google',
      clientLocked: false, clientOpen: true, account: '', services: [],
    })
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(GoogleConnection, { expanded: true })))
    assert.match(html, /<a [^>]*href="https:\/\/console\.example\.test\/setup\?clientType=web"/)
    assert.match(html, /<summary>Link not opening\?<\/summary>/)
    const copyable = [...html.matchAll(/<code>([^<]*)<\/code>/g)].map(match => match[1])
    assert.deepEqual(copyable, [REDIRECT_URI, SETUP_URL])
  } finally {
    client.clear()
  }
})
