/* A provider page lists its chat models with picker switches that reflect the owner's saved visibility. */
import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ChatModelsList, foldedModelIds } = await vite.ssrLoadModule('/src/components/SettingsView/ChatModelsList.jsx')
const { modelQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
after(() => vite.close())

function render({ registry, hidden = [], prefs = { hidden_ids: hidden }, prefsReadFailed = false, provider = 'claude', backgroundModel }) {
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
      createElement(ChatModelsList, { provider, backgroundModel })))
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

// A provider's long list: its first five models, in its own order, stay shown,
// and so does any later model that is switched on or runs background work. The
// rest fold under one row that opens in place.
const catalogue = (count) => ({
  claude: Array.from({ length: count }, (_, index) => ({ id: `claude-m${index + 1}`, label: `Claude M${index + 1}` })),
})
const later = (count) => catalogue(count).claude.slice(5).map((model) => model.id)
const titles = (html) => [...html.matchAll(/<label class="settings-item__title"[^>]*>([^<]*)</g)].map((match) => match[1])

test('a provider with exactly five models lists all five and no fold row', () => {
  const html = render({ registry: catalogue(5) })
  assert.deepEqual(titles(html), ['Claude M1', 'Claude M2', 'Claude M3', 'Claude M4', 'Claude M5'])
  assert.doesNotMatch(html, /aria-expanded/)
})

test('a provider with fewer than five models lists them all and no fold row', () => {
  const html = render({ registry: catalogue(3), hidden: ['claude-m2'] })
  assert.deepEqual(titles(html), ['Claude M1', 'Claude M2', 'Claude M3'])
  assert.doesNotMatch(html, /aria-expanded/)
})

test('with six or more models, the later ones switched off fold under one closed row', () => {
  const html = render({ registry: catalogue(9), hidden: later(9) })
  assert.deepEqual(titles(html), ['Claude M1', 'Claude M2', 'Claude M3', 'Claude M4', 'Claude M5'])
  assert.match(html, /<button type="button" class="settings-item settings-item--fold" aria-expanded="false" aria-controls="chat-models-claude-older">/)
  assert.match(html, /<span class="settings-item__title">Show 4 older models<\/span>/)
  // A first-five model switched off still stays in its place.
  assert.deepEqual(titles(render({ registry: catalogue(9), hidden: ['claude-m2', ...later(9)] })).length, 5)
})

test('one or two later models switched off are listed rather than folded', () => {
  for (const count of [6, 7]) {
    const html = render({ registry: catalogue(count), hidden: later(count) })
    assert.equal(titles(html).length, count)
    assert.doesNotMatch(html, /aria-expanded/)
  }
})

test('a later model that is switched on or runs background work stays in its place, background tagged', () => {
  const hidden = later(10).filter((id) => id !== 'claude-m7')
  const html = render({ registry: catalogue(10), hidden, backgroundModel: 'claude-m9' })
  assert.deepEqual(titles(html), ['Claude M1', 'Claude M2', 'Claude M3', 'Claude M4', 'Claude M5', 'Claude M7', 'Claude M9'])
  assert.match(html, /Claude M7[\s\S]*role="switch"[^>]*aria-checked="true"/)
  assert.match(html, /id="chat-model-claude-claude-m9-background"[^>]*>Background</)
  assert.match(html, /id="chat-model-claude-claude-m9"[^>]*aria-describedby="chat-model-claude-claude-m9-background"/)
  assert.match(html, />Show 3 older models</)
  // A first-five background model needs no tag, and a list that does not fold tags nothing.
  assert.doesNotMatch(render({ registry: catalogue(10), hidden, backgroundModel: 'claude-m2' }), />Background</)
  assert.doesNotMatch(render({ registry: catalogue(7), hidden: later(7), backgroundModel: 'claude-m7' }), />Background</)
})

test('the fold is decided from the provider\'s order and saved visibility alone', () => {
  const { claude } = catalogue(9)
  assert.deepEqual([...foldedModelIds(claude, new Set(later(9)))], ['claude-m6', 'claude-m7', 'claude-m8', 'claude-m9'])
  assert.deepEqual([...foldedModelIds(claude, new Set(['claude-m1', 'claude-m6', 'claude-m7']))], [])
  assert.deepEqual([...foldedModelIds(claude, new Set())], [])
  // The background model stays shown, so it does not count toward the three worth folding.
  assert.deepEqual([...foldedModelIds(catalogue(8).claude, new Set(later(8)), 'claude-m8')], [])
  assert.deepEqual([...foldedModelIds(claude, new Set(later(9)), 'claude-m9')], ['claude-m6', 'claude-m7', 'claude-m8'])
})

test('an unreadable saved list folds nothing, so no model is hidden behind a wrong state', () => {
  const html = render({ registry: catalogue(9), prefs: null, prefsReadFailed: true })
  assert.equal(titles(html).length, 9)
  assert.doesNotMatch(html, /aria-expanded/)
})

test('until the saved list arrives only the first five models show, so the list never shrinks', () => {
  const html = render({ registry: catalogue(9), prefs: null })
  assert.deepEqual(titles(html), titles(render({ registry: catalogue(9), hidden: later(9) })))
  assert.doesNotMatch(html, /aria-expanded/)
})
