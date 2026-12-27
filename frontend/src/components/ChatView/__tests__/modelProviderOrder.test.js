import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer({ configFile: false })
const {
  PROVIDER_INFO,
  PROVIDER_ORDER,
  providerInfoFor,
  providerOrderFor,
} = await vite.ssrLoadModule('/src/components/ChatView/providerRegistry.jsx')
const { default: ChatModelsList } = await vite.ssrLoadModule(
  '/src/components/SettingsView/ChatModelsList.jsx',
)
const { appQueries, modelQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')

after(() => vite.close())

function renderChatModels(provider) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  client.setQueryData(modelQueries.keys.registry, {
    codex: [{ id: 'gpt-5.6', label: 'GPT-5.6' }],
    claude: [{ id: 'claude-opus-4-7', label: 'Claude Opus 4.7' }],
    mobius: [{ id: 'mobius-max', label: 'Möbius Max' }],
  })
  client.setQueryData(modelQueries.keys.prefs, { hidden_ids: [] })

  return renderToStaticMarkup(
    React.createElement(
      QueryClientProvider,
      { client },
      React.createElement(ChatModelsList, { provider }),
    ),
  )
}

test('the provider order lists Codex, Claude and Gemini before Möbius', () => {
  assert.deepEqual(PROVIDER_ORDER, ['codex', 'claude', 'gemini', 'mobius'])
  assert.equal(PROVIDER_INFO.gemini.label, 'Google Gemini')
  assert.equal(PROVIDER_INFO.mobius.label, 'Möbius')
})

test('accepted app providers extend the same model order and metadata', () => {
  const order = providerOrderFor({codex: [], claude: [], gemini: [], mobius: [], 'app-12': []})
  assert.deepEqual(order, ['codex', 'claude', 'gemini', 'mobius', 'app-12'])
  assert.deepEqual(providerOrderFor({
    providers: { codex: [], claude: [], gemini: [], mobius: [], 'app-12': [] },
    defaults: { mobius: 'live' },
    replacements: { mobius: { retired: 'live' } },
  }), order)
  const info = providerInfoFor('app-12', {'app-12': {name: 'DeepSeek'}})
  assert.equal(info.label, 'DeepSeek')
  assert.deepEqual(info.efforts.map(item => item.value), ['low', 'medium', 'high'])
})

test("an app provider's mark is its app's icon, with initials until it loads", () => {
  const renderLogo = (apps) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, enabled: false } } })
    if (apps) client.setQueryData(appQueries.list.key, apps)
    const { Logo } = providerInfoFor('app-12', {'app-12': {name: 'OpenRouter'}})
    return renderToStaticMarkup(
      React.createElement(QueryClientProvider, { client }, React.createElement(Logo)),
    )
  }
  const withIcon = renderLogo([{ id: 12, name: 'OpenRouter', icon_url: '/api/apps/12/icon?v=3' }])
  assert.match(withIcon, /src="\/api\/apps\/12\/icon\?v=3&amp;size=64"/)
  assert.match(withIcon, />OP</)
  // Before the app list arrives the mark is still the app's initials.
  assert.match(renderLogo(null), />OP</)
  assert.doesNotMatch(renderLogo(null), /<img/)
})

test("an app provider's mark reads the shell's apps list without replacing its fetcher", () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  // The shell owns the list's fetcher, which reconciles confirmed deletions.
  const shellFetch = async () => []
  client.getQueryCache().build(client, { queryKey: appQueries.list.key, queryFn: shellFetch })
  client.setQueryData(appQueries.list.key, [{ id: 12, name: 'OpenRouter', icon_url: '/api/apps/12/icon' }])
  const { Logo } = providerInfoFor('app-12', {'app-12': {name: 'OpenRouter'}})
  const markup = renderToStaticMarkup(
    React.createElement(QueryClientProvider, { client }, React.createElement(Logo)),
  )
  assert.match(markup, /src="\/api\/apps\/12\/icon\?size=64"/)
  const query = client.getQueryCache().find({ queryKey: appQueries.list.key, exact: true })
  assert.equal(query.options.queryFn, shellFetch)
  assert.equal(query.getObserversCount(), 0)
})

test('Möbius exposes the provider mark through its rendered metadata', () => {
  const markup = renderToStaticMarkup(
    React.createElement(PROVIDER_INFO.mobius.Logo),
  )
  assert.equal(
    markup,
    '<span class="csp__mobius-logo" style="background-image:url(/moebius.png)" aria-hidden="true"></span>',
  )
})

test('shared provider metadata preserves each provider-specific effort sequence', () => {
  assert.deepEqual(Object.fromEntries(PROVIDER_ORDER.map(id => [
    id, PROVIDER_INFO[id].efforts.map(effort => effort.value),
  ])), {
    codex: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh'],
    claude: ['low', 'medium', 'high', 'xhigh', 'max', 'ultracode'],
    gemini: ['minimal', 'low', 'medium', 'high', 'xhigh'],
    mobius: ['minimal', 'low', 'medium', 'high', 'max'],
  })
})

test('public Möbius rows hide internal wire ids', () => {
  const mobius = renderChatModels('mobius')
  assert.match(mobius, />Möbius Max</)
  assert.doesNotMatch(mobius, />mobius-max</)
  assert.match(renderChatModels('codex'), />gpt-5\.6</)
  assert.match(renderChatModels('claude'), />claude-opus-4-7</)
})

for (const [name, query, path, body, expected] of [
  ['registry', modelQueries.registry, '/api/models',
    {
      providers: { codex: [{ id: 'test-model' }] },
      defaults: { mobius: 'live' },
      replacements: { mobius: { retired: 'live' } },
    }, {
      providers: { codex: [{ id: 'test-model' }] },
      defaults: { mobius: 'live' },
      replacements: { mobius: { retired: 'live' } },
    }],
  ['preferences', modelQueries.prefs, '/api/owner/model-prefs',
    { hidden_ids: ['test-model'] }, { hidden_ids: ['test-model'], recent_ids: [], selected_agent: null }],
]) {
  test(`real ${name} read recovers from transient failures`, async () => {
    const originalFetch = globalThis.fetch
    const client = new QueryClient()
    let attempts = 0
    globalThis.fetch = async url => {
      assert.equal(new URL(url, 'https://example.test').pathname, path)
      attempts += 1
      return Response.json(attempts < 4 ? { detail: 'unavailable' } : body,
        { status: attempts < 4 ? 503 : 200 })
    }
    try {
      assert.deepEqual(await client.fetchQuery({ ...query.options(), retryDelay: 0 }), expected)
      assert.equal(attempts, 4)
    } finally {
      client.clear()
      globalThis.fetch = originalFetch
    }
  })
}

function failingPrefsServer() {
  const server = { attempts: 0 }
  globalThis.fetch = async url => {
    assert.equal(new URL(url, 'https://example.test').pathname, '/api/owner/model-prefs')
    server.attempts += 1
    return Response.json({ detail: 'unavailable' }, { status: 503 })
  }
  return server
}

test('an unreachable server keeps the owner\'s last-known model choices instead of showing every model', async () => {
  const originalFetch = globalThis.fetch
  const client = new QueryClient()
  const known = { hidden_ids: ['hidden-model'], recent_ids: ['recent-model'],
    selected_agent: { provider: 'claude', model: 'recent-model', effort: 'high' } }
  client.setQueryData(modelQueries.prefs.key, known)
  const server = failingPrefsServer()
  try {
    await assert.rejects(client.fetchQuery(modelQueries.prefs.options()))
    assert.equal(server.attempts, 4, 'query retry must not multiply the read budget')
    const state = client.getQueryState(modelQueries.prefs.key)
    assert.deepEqual(state.data, known)
    assert.deepEqual(modelQueries.prefs.view({ data: state.data, isError: state.status === 'error' }),
      { prefs: known, unavailable: true })
  } finally {
    client.clear()
    globalThis.fetch = originalFetch
  }
})

test('a preference set never read degrades to show-all, marked unavailable, only after four failed reads', async () => {
  const originalFetch = globalThis.fetch
  const client = new QueryClient()
  const server = failingPrefsServer()
  try {
    await assert.rejects(client.fetchQuery(modelQueries.prefs.options()))
    assert.equal(server.attempts, 4, 'query retry must not multiply the read budget')
    const state = client.getQueryState(modelQueries.prefs.key)
    assert.deepEqual(modelQueries.prefs.view({ data: state.data, isError: state.status === 'error' }),
      { prefs: { hidden_ids: [], recent_ids: [] }, unavailable: true })
  } finally {
    client.clear()
    globalThis.fetch = originalFetch
  }
})

test('the Claude mark keeps its brand orange in both modes; OpenAI stays monochrome', async () => {
  const { readFileSync } = await import('node:fs')
  const src = readFileSync(new URL('../providerRegistry.jsx', import.meta.url), 'utf8')
  const claude = src.slice(src.indexOf('function ClaudeLogo'), src.indexOf('function OpenAILogo'))
  const openai = src.slice(src.indexOf('function OpenAILogo'), src.indexOf('function MobiusLogo'))
  assert.match(claude, /fill="#d97757"/)
  assert.match(openai, /fill="currentColor"/)
})

test('a near-limit usage bar is the same orange in dark and light', async () => {
  const { readFileSync } = await import('node:fs')
  const css = readFileSync(new URL('../../SettingsView/SettingsPage.css', import.meta.url), 'utf8')
  assert.match(css, /\.settings-meter--warning \.settings-meter__fill \{ background: var\(--warning-fill\); \}/)
})

test('the Möbius mark is its colour logo wherever provider marks appear', async () => {
  const { readFileSync } = await import('node:fs')
  const css = readFileSync(new URL('../providerRegistry.css', import.meta.url), 'utf8')
  const mark = css.match(/\n\.csp__mobius-logo \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(mark, /background: center \/ contain no-repeat/, 'paints the image the component names')
  assert.doesNotMatch(mark, /mask|currentColor/, 'not the one-colour silhouette')
  // The mark's stylesheet travels with the component that renders it, so a
  // surface that shows it (Settings) never waits for the deferred chat picker.
  const registry = readFileSync(new URL('../providerRegistry.jsx', import.meta.url), 'utf8')
  assert.match(registry, /import '\.\/providerRegistry\.css'/)
  for (const deferred of ['../ChatSettingsPanel.css', '../../ui/AgentModelList.css']) {
    assert.doesNotMatch(readFileSync(new URL(deferred, import.meta.url), 'utf8'), /\.csp__mobius-logo/, deferred)
  }
})
