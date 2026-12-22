/* A provider page lists its chat models with picker switches that reflect the owner's saved visibility. */
import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ChatModelsList } = await vite.ssrLoadModule('/src/components/SettingsView/ChatModelsList.jsx')
const { modelQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
after(() => vite.close())

function render({ registry, hidden = [], prefs = { hidden_ids: hidden }, prefsReadFailed = false, provider = 'claude' }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  try {
    client.setQueryData(modelQueries.registry.key, registry)
    client.setQueryData(modelQueries.prefs.key, prefs)
    if (prefsReadFailed) {
      // The latest read failed: React Query keeps the last-known list beside the error.
      client.getQueryCache().find({ queryKey: modelQueries.prefs.key })
        .setState({ status: 'error', error: new Error('model prefs fetch failed: 503') })
    }
    return renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(ChatModelsList, { provider })))
  } finally {
    client.clear()
  }
}

const registry = {
  claude: [{ id: 'claude-opus-x', label: 'Claude Opus X' }, { id: 'claude-haiku-x', label: 'Claude Haiku X' }],
  codex: [{ id: 'gpt-x', label: 'GPT-X' }],
}

test('each of this provider\'s models is listed with its picker switch state', () => {
  const html = render({ registry, hidden: ['claude-haiku-x'] })
  assert.match(html, /Claude Opus X[\s\S]*role="switch"[^>]*aria-checked="true"/)
  assert.match(html, /Claude Haiku X[\s\S]*role="switch"[^>]*aria-checked="false"/)
  assert.doesNotMatch(html, /GPT-X/)
})

test('an unreadable saved list locks the switches and says so instead of showing a wrong state', () => {
  const html = render({ registry, hidden: ['claude-haiku-x'], prefsReadFailed: true })
  const switches = html.match(/<button[^>]*role="switch"[^>]*>/g) || []
  assert.equal(switches.length, 2)
  for (const tag of switches) assert.match(tag, /disabled=""/)
  assert.match(html, /Claude Haiku X[\s\S]*role="switch"[^>]*aria-checked="false"/, 'last-known state stays shown')
  assert.match(html, /role="alert"[^>]*>Could not load which models are shown\./)
})

test('a readable saved list leaves the switches usable', () => {
  const html = render({ registry })
  assert.doesNotMatch(html, /disabled=""/)
  assert.doesNotMatch(html, /role="alert"/)
})

test('a provider with no models says so instead of rendering an empty card', () => {
  const html = render({ registry: { claude: [] } })
  assert.match(html, /No chat models are available right now\./)
})

test('Gemini paid-only models carry a neutral Paid badge associated with their switch', () => {
  const geminiRegistry = {
    gemini: [
      { id: 'gemini-4-neon', label: 'Gemini 4 Neon' },
      { id: 'gemini-3.8-flash', label: 'Gemini 3.8 Flash' },
    ],
  }
  const html = render({ registry: geminiRegistry, provider: 'gemini' })
  assert.match(html, /id="chat-model-gemini-gemini-4-neon-paid"[^>]*>Paid</)
  assert.match(html, /id="chat-model-gemini-gemini-4-neon"[^>]*aria-describedby="chat-model-gemini-gemini-4-neon-paid"/)
  assert.doesNotMatch(html, /chat-model-gemini-gemini-3-8-flash-paid|Needs billing/)
  // The model id stays readable on touch and to screen readers: quiet text, not a hover title.
  assert.match(html, /<span class="settings-item__sub">gemini-4-neon<\/span>/)
  assert.doesNotMatch(html, /title="gemini-4-neon"/)
  const claudeHtml = render({ registry, provider: 'claude' })
  assert.doesNotMatch(claudeHtml, />Paid</)
})
