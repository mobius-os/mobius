import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { formatTime } from '../dateTimeFormat.js'

import {
  bankedResetCredits,
  claudeRedeemOutcomeMessage,
  claudeResetCredits,
  providerAllowance,
  providerAllowanceSummary,
  providerWeeklyAllowance,
} from '../../components/SettingsView/providerUsage.js'
import { providerExtraUsage, rowUsage, signInExpiryNotice } from '../../components/SettingsView/providerUsage.js'

// Settings and its provider page rendered with real React and a seeded cache.
const vite = await createSsrRenderServer()
const { default: SettingsView, modelsForProvider, normalizeBackgroundAgents } = await vite.ssrLoadModule('/src/components/SettingsView/SettingsView.jsx')
const { default: ProviderPage, backgroundModelEffort } = await vite.ssrLoadModule('/src/components/SettingsView/ProviderPage.jsx')
const { default: ProviderUsage } = await vite.ssrLoadModule('/src/components/SettingsView/ProviderUsage.jsx')
const { default: BrainUsageButton } = await vite.ssrLoadModule('/src/components/ChatView/BrainUsageButton.jsx')
const { default: ChatSettingsPanel } = await vite.ssrLoadModule('/src/components/ChatView/ChatSettingsPanel.jsx')
const { default: ClaudeContextLimit, contextLimitChoices } = await vite.ssrLoadModule('/src/components/SettingsView/ClaudeContextLimit.jsx')
const { settingsQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
after(() => vite.close())

test('background model picker keeps the catalogue default through Settings projection', () => {
  const registry = { providers: { mobius: [
    { id: 'flow', label: 'Flow', effort_levels: ['low', 'high', 'max'], default_effort: 'low' },
    { id: 'reflect', label: 'Reflect', effort_levels: ['none', 'low', 'high', 'max'], default_effort: 'low' },
  ] } }
  const rows = modelsForProvider(registry, 'mobius')
  assert.equal(rows[1].default_effort, 'low')
  const providerEfforts = [{ value: 'low', label: 'Low' }, { value: 'high', label: 'High' }]
  assert.equal(backgroundModelEffort(providerEfforts, rows[1], undefined), 'low')
  assert.equal(backgroundModelEffort(providerEfforts, rows[1], 'none'), 'none')
  assert.equal(backgroundModelEffort(providerEfforts, rows[0], 'none'), 'low')
  assert.equal(backgroundModelEffort(providerEfforts, rows[1], 'max'), 'max')
})

test('reloading background agents honours the model effort default, never a synthetic medium', () => {
  const registry = { defaults: { mobius: 'reflect' }, providers: { mobius: [
    { id: 'reflect', label: 'Reflect', effort_levels: ['none', 'low', 'high', 'max'], default_effort: 'low' },
    { id: 'quiet', label: 'Quiet', effort_levels: [] },
  ] } }
  // A low-default model saved without a stored effort resolves to its own
  // default, not the synthetic provider "medium" the old picker injected.
  const picked = row => normalizeBackgroundAgents(
    { providers: [{ provider: 'mobius', ...row, enabled: true }] }, 'mobius', registry,
  ).find(r => r.provider === 'mobius')
  assert.equal(picked({ model: 'reflect' }).effort, 'low')
  // An explicit saved effort survives a reload untouched.
  assert.equal(picked({ model: 'reflect', effort: 'max' }).effort, 'max')
  // A model that takes no effort stays cleared on reload: a previously
  // persisted null is not resurrected into a provider default.
  assert.equal(picked({ model: 'quiet', effort: null }).effort, '')
})


test('plan providers follow typed weekly meaning, not display labels or other limits', () => {
  assert.deepEqual(providerAllowance('codex', {
    state: 'ready',
    windows: [
      { kind: 'other', label: 'Weekly', used_percent: 20 },
      { kind: 'weekly', label: 'Renamed allowance', used_percent: 58 },
      { kind: 'other', label: 'Extra usage', used_percent: 75 },
    ],
  }), {
    kind: 'weekly',
    label: 'Weekly usage',
    usedPercent: 58,
    expiresAt: null,
  })
  assert.deepEqual(providerAllowance('claude', { state: 'ready', windows: [] }), {
    kind: 'five_hour',
    label: '5-hour usage',
    usedPercent: null,
    expiresAt: null,
  })
})

test('the brain gauges the 5-hour window and lists weekly beside it', () => {
  const snapshot = {
    state: 'ready',
    windows: [
      { kind: 'five_hour', label: '5-hour', used_percent: 25 },
      { kind: 'weekly', label: 'Weekly', used_percent: 10 },
      { kind: 'other', label: 'Opus weekly', used_percent: 90 },
    ],
  }
  const gauge = providerAllowance('claude', snapshot)
  assert.deepEqual(gauge, {
    kind: 'five_hour',
    label: '5-hour usage',
    usedPercent: 25,
    expiresAt: null,
  })
  assert.equal(providerAllowanceSummary('claude', gauge), '25% 5-hour usage')
  const weekly = providerWeeklyAllowance('claude', snapshot)
  assert.equal(providerAllowanceSummary('claude', weekly), '10% weekly usage')
})

test('weekly is gauged only when no 5-hour window is reported', () => {
  const snapshot = {
    state: 'ready',
    windows: [{ kind: 'weekly', label: '7-day', used_percent: 40 }],
  }
  assert.equal(providerAllowance('codex', snapshot).label, '7-day usage')
  assert.equal(providerWeeklyAllowance('codex', snapshot), null)
  assert.equal(providerWeeklyAllowance('mobius', {
    state: 'ready',
    windows: [{ kind: 'weekly', used_percent: 40 }],
  }), null)
})

function renderBrainUsage(provider, windows) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(settingsQueries.providerUsage.keyFor(provider), { state: 'ready', windows })
  try {
    return renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(BrainUsageButton, { provider }, ({ providerUsage }) =>
        createElement(ChatSettingsPanel, { provider, providerUsage, chatId: 'brain-usage' }),
      ),
    ))
  } finally {
    client.clear()
  }
}

test('the Brain shows the active Claude 5-hour reset in local time next to its usage', () => {
  const resetsAt = new Date(Date.now() + 60 * 60_000).toISOString()
  const weeklyResetsAt = new Date(Date.now() + 4 * 86_400_000).toISOString()
  const html = renderBrainUsage('claude', [
    { kind: 'five_hour', used_percent: 25, resets_at: resetsAt },
    { kind: 'weekly', used_percent: 10, resets_at: weeklyResetsAt },
  ])
  assert.match(html, /25% 5-hour usage<span class="csp__usage-key-reset">resets <time/)
  const reset = html.match(/<time datetime="([^"]+)">(?:today|tomorrow) at (\d{2}:\d{2})<\/time>/i)
  assert.deepEqual(reset?.slice(1), [resetsAt, formatTime(resetsAt)])
  assert.ok(html.includes('10% weekly usage'))
  assert.ok(!html.includes(weeklyResetsAt))
})

test('the Brain omits reset copy for Codex and for missing, invalid, or passed Claude 5-hour resets', () => {
  const future = new Date(Date.now() + 60 * 60_000).toISOString()
  const past = new Date(Date.now() - 60 * 60_000).toISOString()
  const window = (kind, resets_at) => ({ kind, used_percent: 25, resets_at })
  assert.doesNotMatch(renderBrainUsage('codex', [window('five_hour', future)]), /resets <time/)
  for (const windows of [
    [window('weekly', future)],
    [window('five_hour', null)],
    [window('five_hour', 'unknown')],
    [window('five_hour', past)],
  ]) {
    assert.doesNotMatch(renderBrainUsage('claude', windows), /resets <time/)
  }
})

test('Codex names its 10,080-minute allowance as a 7-day window', () => {
  assert.deepEqual(providerAllowance('codex', {
    state: 'ready',
    windows: [
      { kind: 'weekly', label: '7-day', used_percent: 12 },
    ],
  }), {
    kind: 'weekly',
    label: '7-day usage',
    usedPercent: 12,
    expiresAt: null,
  })
})

test('Möbius follows typed API-credit usage instead of weekly windows', () => {
  assert.deepEqual(providerAllowance('mobius', {
    state: 'ready',
    windows: [
      { kind: 'weekly', used_percent: 80 },
      {
        kind: 'api_credits',
        used_percent: 0,
        remaining_percent: 99.98,
        expires_at: '2026-09-07T19:40:34.682998+00:00',
      },
    ],
  }), {
    kind: 'api_credits',
    label: 'API credits usage',
    usedPercent: 0,
    expiresAt: '2026-09-07T19:40:34.682998+00:00',
  })
  assert.deepEqual(providerAllowance('mobius', { state: 'unavailable' }), {
    kind: 'api_credits',
    label: 'API credits usage',
    usedPercent: null,
    expiresAt: null,
  })
})

test('Möbius allowance copy matches the consumed brain gauge at integer precision', () => {
  const now = new Date('2026-08-25T20:00:00Z')
  assert.equal(providerAllowanceSummary('mobius', {
    usedPercent: 0.0163,
    expiresAt: '2026-09-07T19:40:34.682998+00:00',
  }, now), '0% used · 13d left')
  assert.equal(providerAllowanceSummary('mobius', {
    usedPercent: 2.5,
    expiresAt: '2026-09-07T19:40:34.682998+00:00',
  }, now), '3% used · 13d left')
})

test('plan allowance copy identifies a recent fallback reading', () => {
  const allowance = providerAllowance('claude', {
    state: 'ready',
    stale: true,
    windows: [
      { kind: 'weekly', label: 'Weekly', used_percent: 24 },
    ],
  })

  assert.equal(allowance.stale, true)
  assert.equal(
    providerAllowanceSummary('claude', allowance),
    '24% weekly usage · last available',
  )
})

test('banked reset count preserves an explicit zero while rejecting missing data', () => {
  assert.deepEqual(bankedResetCredits({ reset_credits: { available_count: 0, credits: [] } }), {
    availableCount: 0,
    credits: [],
  })
  assert.deepEqual(bankedResetCredits({}), { availableCount: 0, credits: [] })
  assert.equal(bankedResetCredits(null), null)
})

test('Claude reset helper preserves the provider-selected redeemable grant', () => {
  assert.deepEqual(claudeResetCredits({
    reset_credits: {
      available_count: 2,
      credits: [{ id: 'grant-next', resets_left: 2 }],
      eligible: true,
      redeemable: true,
      next_credit_id: 'grant-next',
    },
  }), {
    availableCount: 2,
    credits: [{ id: 'grant-next', resets_left: 2 }],
    eligible: true,
    redeemable: true,
    nextCreditId: 'grant-next',
    nextCreditResetsLeft: 2,
  })
  assert.equal(claudeResetCredits({}), null)
  assert.deepEqual(claudeRedeemOutcomeMessage('not_limited'), {
    tone: 'info',
    text: 'Your limits are already clear — no reset was spent.',
  })
  assert.deepEqual(claudeRedeemOutcomeMessage('unknown'), {
    tone: 'info',
    text: 'Claude may have applied that reset. Möbius will reconcile it before another reset.',
  })
})


test('enabled paid extra usage reports its separate percentage', () => {
  assert.deepEqual(providerExtraUsage({
    extra_usage: { enabled: true, used_percent: 37.5 },
  }), {
    label: 'Extra usage',
    usedPercent: 37.5,
    summary: '37.5% extra usage used',
  })
  assert.equal(providerExtraUsage({
    extra_usage: { enabled: false, used_percent: 0 },
  }), null)
})


test('enabled extra usage keeps a missing percentage unknown', () => {
  assert.deepEqual(providerExtraUsage({
    extra_usage: { enabled: true, available: null, used_percent: null },
  }), {
    label: 'Extra usage',
    usedPercent: null,
    summary: 'Extra usage enabled',
  })
})

test('a sign-in warns a week before its earliest possible end, then asks for a reconnect, never says expired', () => {
  const now = new Date('2026-11-06T12:00:00Z')
  // Quiet while far out or unknown.
  assert.equal(signInExpiryNotice('2026-11-20T12:00:00Z', now), null)
  assert.equal(signInExpiryNotice(null, now), null)
  assert.equal(signInExpiryNotice('not a date', now), null)
  // Claude may end a sign-in up to three days before the reported end, so the
  // week of notice counts down to that earlier point.
  assert.equal(signInExpiryNotice('2026-11-16T12:00:00Z', now).label, 'Reconnect within 7 days')
  assert.equal(signInExpiryNotice('2026-11-17T12:00:01Z', now), null)
  assert.equal(signInExpiryNotice('2026-11-12T08:00:00Z', now).label, 'Reconnect within 3 days')
  assert.equal(signInExpiryNotice('2026-11-09T20:00:00Z', now).label, 'Reconnect within a day')
  assert.equal(signInExpiryNotice('2026-11-07T12:00:00Z', now).label, 'Reconnect today')
  // Past the reported end the current access token may still work.
  const passed = signInExpiryNotice('2026-11-05T12:00:00Z', now)
  assert.equal(passed.label, 'Reconnect now')
  assert.equal(passed.endsBy.toISOString(), '2026-11-05T12:00:00.000Z')
})

test('the passed reconnect date reads as passed, not as a date the sign-in may end by', () => {
  const now = new Date('2026-11-06T12:00:00Z')
  assert.match(signInExpiryNotice('2026-11-10T12:00:00Z', now).title, /^May end by /)
  const passed = signInExpiryNotice('2026-11-05T12:00:00Z', now).title
  assert.match(passed, /^Reported to end .*; it may stop at any time$/)
  assert.doesNotMatch(passed, /May end by/)
})

const DAY_MS = 86_400_000
const inDays = days => new Date(Date.now() + days * DAY_MS).toISOString()

// The Claude row of the Settings overview, rendered from a seeded provider status.
function claudeRow(claudeStatus) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  try {
    client.setQueryData(['settings'], { background_agents: [{ provider: 'claude', enabled: true }] })
    client.setQueryData(['auth', 'providers', 'status'], { claude: { name: 'Claude', configured: true, ...claudeStatus } })
    client.setQueryData(['models', 'registry'], { claude: [] })
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(SettingsView, { active: true })))
    const start = html.indexOf('aria-label="Claude Code provider settings"')
    assert.ok(start >= 0, 'the Claude row is rendered')
    return html.slice(start, html.indexOf('</button>', start))
  } finally {
    client.clear()
  }
}

test('the overview row asks for a reconnect in place of the background model once the sign-in nears its end', () => {
  // Earliest possible end is three days before the reported one.
  const near = claudeRow({ login_expires_at: inDays(5.5) })
  assert.match(near, /class="settings-provider-summary__notice">Reconnect within 3 days</)
  assert.doesNotMatch(near, /Background:/)
  assert.match(claudeRow({ login_expires_at: inDays(-1) }), /settings-provider-summary__notice">Reconnect now</)
  for (const status of [{ login_expires_at: inDays(30) }, {}]) {
    const quiet = claudeRow(status)
    assert.match(quiet, /Background:/)
    assert.doesNotMatch(quiet, /Reconnect/)
  }
  // A provider that is not connected has nothing to reconnect.
  assert.doesNotMatch(claudeRow({ configured: false, login_expires_at: inDays(-1) }), /Reconnect/)
})

function claudePage(props) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, enabled: false } } })
  return renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(ProviderPage, {
    provider: 'claude',
    info: { label: 'Claude' },
    models: [],
    configured: true,
    enabled: true,
    connection: createElement('span', null, 'connection panel'),
    connectionDetails: [{ label: 'Version', value: '2.1.0' }],
    ...props,
  })))
}

test('the provider page lists the sign-in notice first in its Connection section', () => {
  const now = new Date()
  const near = claudePage({ signInNotice: signInExpiryNotice(inDays(5.5), now) })
  // The date is visible text beside the badge, not only a hover title.
  assert.match(near, /Sign-in<\/span><\/span><span class="settings-item__value"><span class="settings-signin-notice"><span class="settings-badge settings-badge--warning">Reconnect within 3 days<\/span><span class="settings-signin-notice__when">May end by [^<]+</)
  assert.doesNotMatch(near, /title="May end by/)
  assert.ok(near.indexOf('Sign-in') < near.indexOf('Version'))
  assert.match(claudePage({ signInNotice: signInExpiryNotice(inDays(-1), now) }), />Reconnect now<\/span><span class="settings-signin-notice__when">Reported to end [^<]+</)
  const quiet = claudePage({ signInNotice: signInExpiryNotice(inDays(30), now) })
  assert.doesNotMatch(quiet, /Sign-in|Reconnect/)
  assert.match(quiet, /Version/)
})

test('a models request lands on the provider page\'s Chat models section', () => {
  const chatModelsRef = () => {}
  // The section the focus request scrolls to and focuses carries its anchor.
  // Read from inside a render, where the page's own state works.
  let tree
  renderToStaticMarkup(createElement(function Probe() {
    tree = ProviderPage({ provider: 'claude', info: { label: 'Claude' }, models: [], configured: true, chatModelsRef, chatModelsAttention: true })
    return null
  }))
  const chatModels = tree.props.children.flat().find(child => child?.props?.['aria-labelledby'] === 'settings-claude-chat-models')
  assert.equal(chatModels.props.ref, chatModelsRef)
  assert.equal(chatModels.props.tabIndex, -1)
  assert.match(chatModels.props.className, /settings-setup-target/)
  assert.doesNotMatch(claudePage({ chatModelsAttention: false }), /settings-setup-target/)
})

test('a window whose reset has passed reads as unknown in the row and the composer meters', () => {
  const now = new Date('2026-11-07T12:00:00Z')
  const restored = {
    state: 'ready',
    windows: [
      { kind: 'five_hour', label: '5-hour', used_percent: 92, resets_at: '2026-11-07T10:00:00Z' },
      { kind: 'weekly', label: 'Weekly', used_percent: 64, resets_at: '2026-11-06T00:00:00Z' },
    ],
  }
  // Overview row: no stale percentage for either window.
  assert.equal(rowUsage(restored, now), null)
  // Composer: the gauge and the weekly line beside it are unknown.
  assert.equal(providerAllowance('claude', restored, now).usedPercent, null)
  assert.equal(providerAllowanceSummary('claude', providerAllowance('claude', restored, now)), '5-hour usage')
  assert.equal(providerWeeklyAllowance('claude', restored, now), null)

  // A window still running keeps its reading; a passed one never stands in for it.
  const mixed = {
    state: 'ready',
    windows: [
      { kind: 'five_hour', label: '5-hour', used_percent: 30, resets_at: '2026-11-07T14:00:00Z' },
      { kind: 'weekly', label: 'Weekly', used_percent: 64, resets_at: '2026-11-06T00:00:00Z' },
    ],
  }
  assert.equal(providerAllowance('claude', mixed, now).usedPercent, 30)
  assert.equal(providerWeeklyAllowance('claude', mixed, now), null)
  assert.equal(rowUsage(mixed, now).kind, 'five_hour')
  assert.equal(rowUsage({
    state: 'ready',
    windows: [{ kind: 'weekly', label: 'Weekly', used_percent: 64, resets_at: '2026-11-10T00:00:00Z' }],
  }, now).percent, 64)
})

test('the provider page\'s Usage section never shows a window whose reset has passed', () => {
  const usage = windows => renderToStaticMarkup(createElement(ProviderUsage, {
    id: 'provider-usage-claude',
    snapshot: { state: 'ready', observed_at: inDays(-0.2), windows },
    failed: true,
  }))
  // The last reading restored from disk, taken before its 5-hour window reset.
  const passed = usage([{ id: 'five_hour', kind: 'five_hour', label: '5-hour', used_percent: 92, resets_at: inDays(-0.1) }])
  assert.doesNotMatch(passed, /92%|Resets /)
  assert.match(passed, /Usage unavailable/)
  // Beside it, a window still running keeps its reading.
  const mixed = usage([
    { id: 'five_hour', kind: 'five_hour', label: '5-hour', used_percent: 92, resets_at: inDays(-0.1) },
    { id: 'weekly', kind: 'weekly', label: 'Weekly', used_percent: 64, resets_at: inDays(3) },
  ])
  assert.doesNotMatch(mixed, /92%/)
  assert.match(mixed, /Weekly<\/span><span class="provider-usage__percent">64%</)
  assert.doesNotMatch(mixed, /Usage unavailable/)
})

function contextLimitRow(settings) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, enabled: false } } })
  if (settings) client.setQueryData(settingsQueries.owner.key, settings)
  return renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(ClaudeContextLimit)))
}

test('the context limit row selects the saved size, and Default when none is chosen', () => {
  assert.match(contextLimitRow({ claude_compact_window: 1_000_000 }), /<option value="1000000" selected="">1M</)
  assert.match(contextLimitRow({ claude_compact_window: null }), /<option value="" selected="">Default</)
  // Nothing can be saved before the server has reported the setting.
  assert.match(contextLimitRow({ claude_compact_window: null }), /<select(?![^>]*disabled)/)
  assert.match(contextLimitRow(null), /<select[^>]*disabled/)
})

test('a saved size outside the offered ones stays selectable, in order', () => {
  assert.deepEqual(contextLimitChoices(450_000).slice(1, 5), [300_000, 400_000, 450_000, 500_000])
  assert.equal(contextLimitChoices(400_000), contextLimitChoices(null))
})

test('only a provider whose context limit can be set names it in the section title', () => {
  const title = contextLimit => renderToStaticMarkup(createElement(ProviderUsage, { id: 'u', contextLimit })).match(/<h2[^>]*>([^<]+)</)[1]
  assert.equal(title(null), 'Usage')
  assert.equal(title('row'), 'Usage and context')
})

// An app provider's Settings row, with whatever its usage read returned.
function appRow(usage) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  try {
    client.setQueryData(['settings'], { background_agents: { providers: [{ provider: 'app-34', enabled: true }] } })
    client.setQueryData(['auth', 'providers', 'status'], { 'app-34': { name: 'OpenRouter', configured: true } })
    client.setQueryData(['models', 'registry'], { 'app-34': [] })
    if (usage) client.setQueryData(settingsQueries.providerUsage.keyFor('app-34'), usage)
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(SettingsView, { active: true })))
    const start = html.search(/class="settings-provider-summary"[^>]*aria-label="(?:OpenRouter|app-34)[^"]*"/)
    assert.ok(start >= 0, 'the app provider row is rendered')
    return html.slice(start, html.indexOf('</button>', start))
  } finally {
    client.clear()
  }
}

test('an app provider shows its limit in Settings, and no bar when it reports none', () => {
  const window = { id: 'limit', kind: 'limit', label: 'Weekly spending limit', used_percent: 20, resets_at: inDays(3), used: 10, limit: 50, currency: 'USD' }
  const snapshot = { state: 'ready', windows: [window] }
  assert.match(appRow(snapshot), /<span>Limit<\/span><span class="settings-meter__value">20%</)
  for (const none of [null, { state: 'unavailable', windows: [] }]) assert.doesNotMatch(appRow(none), /settings-meter/)

  const page = renderToStaticMarkup(createElement(ProviderUsage, { id: 'provider-usage-app-34', snapshot }))
  assert.match(page, /Weekly spending limit/)
  assert.match(page, /\$10\.00 of \$50\.00 used · Resets /)
  const plain = { ...window, label: 'Limit', used: 1500, limit: 7500, currency: null }
  const plainPage = renderToStaticMarkup(createElement(ProviderUsage, { id: 'provider-usage-app-34', snapshot: { state: 'ready', windows: [plain] } }))
  assert.match(plainPage, /1,500 of 7,500 used · Resets /)
})
