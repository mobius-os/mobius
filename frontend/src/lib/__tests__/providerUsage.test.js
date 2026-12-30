/* Usage snapshots stay bounded and format reset times without JSX mounting. */

import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider, QueryObserver } from '@tanstack/react-query'
import { modelQueries, settingsQueries, usageRecoveryInterval, USAGE_RECOVERY_INTERVAL_MS } from '../../hooks/queries.js'
import BrainUsageButton from '../../components/ChatView/BrainUsageButton.jsx'
import ProviderUsage from '../../components/SettingsView/ProviderUsage.jsx'
import {
  clampUsagePercent,
  formatCreditBalance,
  formatPlanName,
  formatUsagePercent,
  formatTrialTimeLeft,
  formatUsageReset,
  formatUsageObservedAt,
  rowUsage,
  visibleUsageWindows,
} from '../../components/SettingsView/providerUsage.js'

const usageView = readFileSync(
  new URL('../../components/SettingsView/ProviderUsage.jsx', import.meta.url),
  'utf8',
)
const settingsView = readFileSync(
  new URL('../../components/SettingsView/SettingsView.jsx', import.meta.url),
  'utf8',
)
const pageCss = readFileSync(
  new URL('../../components/SettingsView/SettingsPage.css', import.meta.url),
  'utf8',
)
const shellSource = readFileSync(
  new URL('../../components/Shell/Shell.jsx', import.meta.url),
  'utf8',
)
const paneChatSource = readFileSync(
  new URL('../../components/Shell/PaneChatView.jsx', import.meta.url),
  'utf8',
)
const embeddedChatSource = readFileSync(
  new URL('../../components/ChatEmbed/ChatEmbed.jsx', import.meta.url),
  'utf8',
)

test('account change clears only that provider reading before refetch', async () => {
  const client = new QueryClient()
  client.setQueryData(settingsQueries.providerUsage.keyFor('codex'), {
    state: 'ready', windows: [{ used_percent: 100 }],
  })
  client.setQueryData(settingsQueries.providerUsage.keyFor('claude'), {
    state: 'ready', windows: [{ used_percent: 80 }],
  })
  await modelQueries.providersChanged(client, 'codex')
  assert.equal(client.getQueryData(settingsQueries.providerUsage.keyFor('codex')), undefined)
  assert.equal(
    client.getQueryData(settingsQueries.providerUsage.keyFor('claude')).windows[0].used_percent,
    80,
  )
  assert.equal(client.getQueryState(settingsQueries.providerUsage.keyFor('claude')).isInvalidated, false)
  assert.match(shellSource, /model_providers_changed[\s\S]*modelQueries\.providersChanged\(queryClient, ev\.provider\)/)
})

test('a changed model list refreshes a warm picker and Settings but keeps every allowance', async t => {
  let picked = 'removed'
  t.mock.method(globalThis, 'fetch', async url => {
    assert.match(String(url), /\/api\/models$/)
    return Response.json({ providers: { 'app-1': [{ id: picked }] }, defaults: { 'app-1': picked } })
  })
  const client = new QueryClient()
  t.after(() => client.clear())
  // The picker was read once, so opening it again fetches nothing by itself.
  const picker = new QueryObserver(client, modelQueries.registry.options())
  t.after(picker.subscribe(() => {}))
  await client.fetchQuery(modelQueries.registry.options())
  client.setQueryData(settingsQueries.owner.key, { background_agents: {} })
  const usageKeys = ['codex', 'claude'].map(settingsQueries.providerUsage.keyFor)
  for (const key of usageKeys) client.setQueryData(key, { state: 'ready', windows: [{ used_percent: 80 }] })

  picked = 'picked'
  // The shell's call for an event that names no provider.
  await modelQueries.providersChanged(client, undefined)
  assert.equal(picker.getCurrentResult().data.defaults['app-1'], 'picked')
  assert.deepEqual(picker.getCurrentResult().data.providers['app-1'], [{ id: 'picked' }])
  assert.equal(client.getQueryState(settingsQueries.owner.key).isInvalidated, true)
  for (const key of usageKeys) {
    assert.equal(client.getQueryData(key).windows[0].used_percent, 80)
    assert.equal(client.getQueryState(key).isInvalidated, false)
  }
})

test('a connection turned back on reloads the settings its background rows come from', async () => {
  // Settings lists background rows only for selectable providers. A draft
  // built while a connection was off holds a placeholder for it; saving that
  // after the connection is back on would replace the owner's saved row.
  const client = new QueryClient()
  const hiddenWhileOff = { background_agents: { providers: [{ provider: 'claude', enabled: true }] } }
  client.setQueryData(settingsQueries.owner.key, hiddenWhileOff)
  await modelQueries.providersChanged(client, 'mobius')
  assert.equal(client.getQueryState(settingsQueries.owner.key).isInvalidated, true)
})

test('Brain usage refetches when a chat mounts and on window focus', () => {
  assert.match(paneChatSource, /<ChatView\s+key=\{chatId\}/)
  assert.match(embeddedChatSource, /<ChatView\s+key=\{chatId\}/)
  const querySource = readFileSync(new URL('../../hooks/queries.js', import.meta.url), 'utf8')
  assert.match(querySource, /function useProviderUsageQuery[\s\S]*staleTime: 0,[\s\S]*refetchOnWindowFocus: true/)
})

for (const provider of ['codex', 'claude']) {
  const otherProvider = provider === 'codex' ? 'claude' : 'codex'
  test(`${provider} allowance event clears only that provider and refetches open Brain observers`, async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const key = settingsQueries.providerUsage.keyFor(provider)
    const reading = percent => ({ state: 'ready', windows: [{ used_percent: percent }] })
    client.setQueryData(key, reading(100))
    client.setQueryData(settingsQueries.providerUsage.keyFor(otherProvider), reading(80))
    let finishOld
    const oldReading = new Promise(resolve => { finishOld = resolve })
    let probes = 0
    const observer = new QueryObserver(client, {
      queryKey: key,
      queryFn: () => ++probes === 1 ? oldReading : Promise.resolve(reading(7)),
      staleTime: 0,
    })
    const unsubscribe = observer.subscribe(() => {})
    try {
      assert.equal(probes, 1)
      await settingsQueries.providerUsage.reset(client, provider)
      finishOld(reading(100))
      await oldReading
      assert.equal(probes, 2)
      assert.equal(observer.getCurrentResult().data.windows[0].used_percent, 7)
      assert.equal(client.getQueryData(settingsQueries.providerUsage.keyFor(otherProvider)).windows[0].used_percent, 80)
      assert.ok(
        /ev\.type === 'provider_usage_changed'[\s\S]*?providerUsage\.reset\(queryClient, ev\.provider\)/.test(shellSource),
        'Shell must clear the affected provider on the usage-change event',
      )
    } finally {
      unsubscribe()
      client.clear()
    }
  })
}

test('a provider page names its plan once, and an unknown plan says nothing', () => {
  assert.equal(formatPlanName('Max plan'), 'Max plan')
  assert.equal(formatPlanName('Pro'), 'Pro plan')
  assert.equal(formatPlanName(''), '')
  assert.equal(formatPlanName('Self Serve Business Prolite plan'), 'Business plan')
})

test('usage freshness renders a verified reading time, stale state, and refresh action', () => {
  assert.equal(formatUsageObservedAt('bad date'), '')
  const snapshot = {
    state: 'ready',
    windows: [{ id: 'weekly', label: 'Weekly', used_percent: 27 }],
    observed_at: '2026-10-06T09:07:01Z',
    stale: true,
  }
  const html = renderToStaticMarkup(createElement(ProviderUsage, {
    id: 'provider-usage-codex', snapshot, onRefresh: () => {},
  }))
  assert.match(html, /Last available reading · Checked/)
  assert.match(html, />Refresh<\/button>/)
  const refreshing = renderToStaticMarkup(createElement(ProviderUsage, {
    id: 'provider-usage-codex', snapshot, refreshing: true, onRefresh: () => {},
  }))
  assert.match(refreshing, /disabled=""[^>]*>Refreshing…<\/button>/)
  const unavailable = renderToStaticMarkup(createElement(ProviderUsage, {
    id: 'provider-usage-claude', failed: true, onRefresh: () => {},
  }))
  assert.match(unavailable, /Could not refresh/)
  assert.doesNotMatch(unavailable, /Time unavailable/)
  assert.match(settingsView, /onRefresh=\{\(\) => settingsQueries\.providerUsage\.refresh\(queryClient, selectedProvider\)\}/)
  assert.match(settingsView, /const usageQueries = \{ claude: claudeUsageQuery, codex: codexUsageQuery, mobius: mobiusUsageQuery \}/)
})

test('usage percentages are bounded and retain useful precision', () => {
  assert.equal(clampUsagePercent(-2), 0)
  assert.equal(clampUsagePercent(140), 100)
  assert.equal(formatUsagePercent(34.2), '34.2')
  assert.equal(formatUsagePercent(54), '54')
})

test('trial time remaining stays compact and is derived from the exact expiry', () => {
  assert.equal(
    formatTrialTimeLeft(
      '2026-09-07T20:00:00Z',
      new Date('2026-08-25T20:00:01Z'),
    ),
    '13d left',
  )
  assert.equal(formatTrialTimeLeft(
    '2026-08-25T19:59:59Z',
    new Date('2026-08-25T20:00:00Z'),
  ), 'Ended')
  assert.equal(formatTrialTimeLeft('not-a-date'), '')
})

test('reset formatting distinguishes today from another day', () => {
  const today = formatUsageReset(new Date(2026, 6, 30, 17, 5))
  const later = formatUsageReset(new Date(2026, 7, 3, 7, 0))

  assert.equal(today, 'Resets 30th Jul 2026, 17:05')
  assert.equal(later, 'Resets 3rd Aug 2026, 07:00')
})

test('only four valid allowance windows are rendered', () => {
  const windows = visibleUsageWindows({
    windows: [
      { id: 'a', label: 'A' },
      null,
      { id: 'b', label: 'B' },
      { id: 'c', label: 'C' },
      { id: 'd', label: 'D' },
      { id: 'e', label: 'E' },
    ],
  })

  assert.deepEqual(windows.map(window => window.id), ['a', 'b', 'c', 'd'])
})

test('a provider page shows its own usage section', () => {
  assert.match(settingsView, /const usageQuery = usageQueries\[selectedProvider\]/)
  assert.match(settingsView, /snapshot=\{usageQuery\.data\}/)
  assert.match(settingsView, /id=\{`provider-usage-\$\{selectedProvider\}`\}/)
})

test('usage windows are labelled progress bars on the shared Settings meter', () => {
  assert.match(usageView, /className="settings-meter__track"\s*role="progressbar"/)
  assert.match(usageView, /className="settings-meter__fill"/)
  assert.match(pageCss, /\.provider-usage__window \.settings-meter__track\s*\{\s*height:\s*6px;/)
  // The figure shares the Background line, right-aligned to the bar's end; the bar sits under the text.
  assert.match(pageCss, /\.settings-meter--compact\s*\{\s*display:\s*contents;/)
  assert.match(pageCss, /\.settings-meter--compact \.settings-meter__label\s*\{[^}]*grid-column:\s*3;[^}]*grid-row:\s*2;[^}]*justify-self:\s*end;/)
  assert.match(pageCss, /\.settings-meter--compact \.settings-meter__track\s*\{[^}]*grid-column:\s*2 \/ 4;/)
  assert.match(pageCss, /\.settings-meter--danger\.settings-meter--compact \.settings-meter__value\s*\{\s*color:\s*var\(--danger-text, var\(--danger\)\);/)
})

test('Claude extra usage is a deliberate reversible account action', () => {
  assert.match(usageView, /Paid usage beyond your plan · \$\{enabled \? 'On' : 'Off'\}/)
  assert.match(usageView, /Enable' : 'Disable'\} paid extra usage\?/)
  assert.match(usageView, /onToggle\(next, enabled\)/)
  assert.match(settingsView, /api\.settings\.setClaudeExtraUsage\(enabled, expectedEnabled\)/)
})

test('Claude banked resets require a current provider offer and confirmation', () => {
  assert.match(usageView, /provider === 'claude'/)
  assert.match(usageView, /!resets\.redeemable/)
  assert.match(usageView, /resets\.nextCreditResetsLeft \|\| null/)
  assert.match(settingsView, /api\.settings\.redeemClaudeReset\(creditId, expectedResetsLeft\)/)
  assert.match(settingsView, /onRedeemClaudeReset: handleRedeemClaudeReset/)
})

test('a credit balance keeps enough precision that a small balance is never shown as none', () => {
  assert.equal(formatCreditBalance('54036.32 credits'), '54,036 credits')
  assert.equal(formatCreditBalance('12.6 credits'), '13 credits')
  assert.equal(formatCreditBalance('0.42 credits'), '0.4 credits')
  assert.equal(formatCreditBalance('9.94 credits'), '9.9 credits')
  assert.equal(formatCreditBalance('0.04 credits'), '<0.1 credits')
  assert.equal(formatCreditBalance('0 credits'), '0 credits')
  assert.equal(formatCreditBalance('-0.4 credits'), '-0.4 credits')
  assert.equal(formatCreditBalance('lots'), 'lots')
  // Möbius credits read as they do on the Credits page.
  assert.equal(formatCreditBalance('7089.6 credits', 'mobius'), '7,090 credits')
  assert.equal(formatCreditBalance('0.42 credits', 'mobius'), '0.42 credits')
  assert.equal(formatCreditBalance('1 credits', 'mobius'), '1 credit')
  assert.equal(formatCreditBalance('0 credits', 'mobius'), '0 credits')
})

test('the chat menu names the Möbius credits left, and only an unread balance is unknown', () => {
  const menu = snapshot => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
    client.setQueryData(settingsQueries.providerUsage.keyFor('mobius'), snapshot)
    let shown
    renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(BrainUsageButton, {
      provider: 'mobius', children: value => { shown = value; return null },
    })))
    client.clear()
    return shown
  }
  const held = menu({ state: 'ready', windows: [], credit_balance: '7400 credits', credit_spendable: true })
  assert.equal(held.providerUsage.allowanceSummary, '7,400 credits')
  assert.match(held.ariaLabel, /^Chat options\. 7,400 credits · /)
  assert.match(menu({ state: 'unavailable', windows: [], credit_balance: null }).ariaLabel, /Möbius usage: unknown/)

  // Another provider's credits stay on its own page.
  assert.equal(rowUsage({ state: 'ready', windows: [], credit_balance: '12.6 credits' }, new Date(), 'codex'), null)
  // An old reading says so, here and on the Settings row.
  const old = { state: 'ready', stale: true, windows: [], credit_balance: '7400 credits' }
  assert.equal(menu(old).providerUsage.allowanceSummary, '7,400 credits · last available')
  assert.equal(rowUsage(old, new Date(), 'mobius').summary, '7,400 credits available · last available reading')
})

test('a refused or outdated usage reading is asked for again until a fresh one arrives', () => {
  assert.equal(usageRecoveryInterval({ state: 'unavailable', refused: true, stale: false, windows: [] }), USAGE_RECOVERY_INTERVAL_MS)
  assert.equal(usageRecoveryInterval({ state: 'unavailable', stale: false, windows: [] }), false, 'a plan with nothing to read is not polled')
  assert.equal(usageRecoveryInterval({ state: 'ready', stale: true, windows: [] }), USAGE_RECOVERY_INTERVAL_MS)
  assert.equal(usageRecoveryInterval({ state: 'ready', stale: false, windows: [] }), false)
  assert.equal(usageRecoveryInterval(undefined), false, 'the first read is already on its way')
})
