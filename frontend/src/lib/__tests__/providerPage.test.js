/* ProviderPage section ordering, unconfigured gating, and Gemini-only balance footer. */
import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ProviderPage } = await vite.ssrLoadModule('/src/components/SettingsView/ProviderPage.jsx')
const { AI_STUDIO } = await vite.ssrLoadModule('/src/components/ProviderAuth/GeminiConnection.jsx')
const { modelQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
after(() => vite.close())

function renderPage(props) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  try {
    client.setQueryData(modelQueries.registry.key, {
      claude: [{ id: 'claude-opus-5', label: 'Claude Opus 5' }],
      gemini: [{ id: 'gemini-4-neon', label: 'Gemini 4 Neon' }],
    })
    client.setQueryData(modelQueries.prefs.key, { hidden_ids: [] })
    return renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(ProviderPage, {
        provider: 'claude',
        info: { label: 'Claude', efforts: [] },
        models: [{ id: 'claude-opus-5', label: 'Claude Opus 5' }],
        configured: true,
        enabled: true,
        model: 'claude-opus-5',
        effort: '',
        onModelChange() {},
        onEffortChange() {},
        connection: createElement('div', null, 'Connection controls'),
        ...props,
      })))
  } finally {
    client.clear()
  }
}

test('unconfigured provider shows only Connection (no Background tasks or Chat models)', () => {
  const html = renderPage({ configured: false })
  assert.match(html, /Connection/)
  assert.doesNotMatch(html, /Background tasks|Chat models/)
})

test('connected provider puts Background tasks and Chat models before Connection by default', () => {
  const html = renderPage({ configured: true })
  const bg = html.indexOf('Background tasks')
  const chat = html.indexOf('Chat models')
  const conn = html.indexOf('Connection')
  assert.ok(bg > -1 && chat > bg && conn > chat, 'expected Background tasks -> Chat models -> Connection')
})

test('signInNotice lifts Connection above Background tasks and Chat models', () => {
  const html = renderPage({
    configured: true,
    signInNotice: { label: 'Reconnect soon', title: 'Expires tomorrow' },
  })
  const conn = html.indexOf('Connection')
  const bg = html.indexOf('Background tasks')
  const chat = html.indexOf('Chat models')
  assert.ok(conn > -1 && bg > conn && chat > bg, 'expected Connection -> Background tasks -> Chat models when signInNotice is present')
})

test('Gemini Chat models shows prepaid balance footer; other providers do not', () => {
  const geminiHtml = renderPage({
    provider: 'gemini',
    info: { label: 'Google Gemini', efforts: [] },
    models: [{ id: 'gemini-4-neon', label: 'Gemini 4 Neon' }],
    model: 'gemini-4-neon',
  })
  assert.match(geminiHtml, /Paid models need billing\. On Prepay, keep a positive balance\./)
  assert.ok(geminiHtml.includes(`href="${AI_STUDIO.billing}"`))

  const claudeHtml = renderPage({ provider: 'claude' })
  assert.doesNotMatch(claudeHtml, /Paid models need billing|Check balance/)
})
