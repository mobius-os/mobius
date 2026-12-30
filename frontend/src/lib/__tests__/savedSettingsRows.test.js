/* The Google and Keys rows in Settings open with what they last said while they are read again. */
import './ssrRenderServer.mjs' // the real React
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import GoogleConnection from '../../components/SettingsView/GoogleConnection.jsx'
import KeysSummary from '../../components/SettingsView/KeysSection.jsx'
import { KEYS_QUERY } from '../../components/SettingsView/keysQueries.js'
import { GOOGLE_STATUS_KEY } from '../googleConnection.js'

function render(client, node) {
  return renderToStaticMarkup(createElement(QueryClientProvider, { client }, node))
}
const google = createElement(GoogleConnection, { active: false, expanded: false, onToggle: () => {} })
const keys = createElement(KeysSummary, { onOpen: () => {} })

test('Google opens with its last state, and adds the address only once it is read', () => {
  const client = new QueryClient()
  assert.match(render(client, google), /Checking…/)
  client.setQueryData(['settings', 'row', 'google'], { state: 'connected' })
  assert.match(render(client, google), />Connected</)
  client.setQueryData(GOOGLE_STATUS_KEY, { account: 'ada@example.test', services: [{ key: 'gmail', name: 'Gmail', connected: true, notGranted: [] }] })
  assert.match(render(client, google), />ada@example\.test</)
})

test('Keys opens with its last count, and a vault that is down says so instead', () => {
  const client = new QueryClient()
  assert.match(render(client, keys), /Checking…/)
  client.setQueryData(['settings', 'row', 'keys'], { count: 4, lastUsed: null, waiting: 1 })
  assert.match(render(client, keys), /4 keys[\s\S]*Not used yet[\s\S]*1 needs you/)
  client.setQueryData(KEYS_QUERY, { available: false, keys: [], requests: [] })
  const down = render(client, keys)
  assert.match(down, /The key vault isn’t running/)
  assert.doesNotMatch(down, /4 keys/)
})
