/* Möbius model access on Settings: strict parsing, a confirmed trial activation, an honest provider state, and account reads only for the owner. */
import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { parseAgentAccess } from '../mobiusAccount.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

// Render the real section with real React and a seeded account cache.
const vite = await createSsrRenderServer()
const { MobiusModelAccess } = await vite.ssrLoadModule('/src/components/SettingsView/MobiusAccountPage.jsx')
const { mobiusAccountQueries, useMobiusAccountSummary } = await vite.ssrLoadModule('/src/hooks/mobiusAccountQueries.js')
const { settingsQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
const { beginSharedBrowserAuth } = await vite.ssrLoadModule('/src/api/client.js')
const { default: SettingsView } = await vite.ssrLoadModule('/src/components/SettingsView/SettingsView.jsx')
after(() => vite.close())
const signedOut = { agent_access: 'signed_out', models: [], balance: {}, trial: {}, retention: {} }
const available = {
  agent_access: 'available',
  models: [{ id: 'evolve', name: 'Evolve', pricing: { input: 1, cached_input: 0.1, output: 4 } }],
  balance: { available_units: 5_000_000 },
  trial: { state: 'active' },
  retention: { policy: 'local-testing-v1', notice: 'Requests are retained briefly for local testing.' },
}

test('signed-out model access may not carry prices, balance or trial data', () => {
  assert.deepEqual(parseAgentAccess(signedOut), signedOut)
  assert.throws(() => parseAgentAccess({ ...signedOut, models: available.models }), /without account access/)
  assert.throws(() => parseAgentAccess({ ...signedOut, balance: { available_units: 1 } }), /without account access/)
  assert.throws(() => parseAgentAccess({ ...signedOut, trial: { state: 'ready' } }), /without account access/)
})

test('unknown fields added by the identity service are ignored at every level', () => {
  const extended = {
    ...available,
    region: 'eu',
    models: [{ ...available.models[0], context_window: 200000, tier: 'pro', pricing: { ...available.models[0].pricing, batch: 0.5 } }],
    balance: { ...available.balance, available_usd: '5.00', currency: 'USD' },
    trial: { ...available.trial, expires_at: '2030-01-01T00:00:00Z' },
    retention: { ...available.retention, policy: 'a-new-policy', days: 30 },
  }
  assert.deepEqual(parseAgentAccess(extended), {
    agent_access: 'available',
    models: [{ id: 'evolve', name: 'Evolve', pricing: { input: 1, cached_input: 0.1, output: 4 } }],
    balance: { available_units: 5_000_000 },
    trial: { state: 'active' },
    retention: { notice: available.retention.notice },
    credits: null,
  })
  assert.deepEqual(parseAgentAccess({ ...signedOut, hint: 'sign in' }), signedOut)
})

test('fields the page renders are still validated', () => {
  assert.throws(() => parseAgentAccess({ ...available, agent_access: 'maybe' }), /invalid model access/)
  assert.throws(() => parseAgentAccess({ ...available, models: [{ id: 'evolve', name: 'Evolve', pricing: { input: -1, cached_input: 0, output: 0 } }] }), /invalid model prices/)
  assert.throws(() => parseAgentAccess({ ...available, models: [available.models[0], available.models[0]] }), /duplicate/)
  assert.throws(() => parseAgentAccess({ ...available, balance: { available_units: 1.5 } }), /invalid model balance/)
  assert.throws(() => parseAgentAccess({ ...available, trial: {} }), /invalid trial state/)
  assert.throws(() => parseAgentAccess({ ...available, retention: { policy: 'x' } }), /retention/)
})

function render(seed, props = {}, component = MobiusModelAccess) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  try {
    for (const [key, data] of seed) client.setQueryData(key, data)
    return renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(component, props)))
  } finally {
    client.clear()
  }
}

// Whether each account read would start on mount ('fetching') or never runs ('idle').
function AccountReads() {
  const reads = {
    identity: mobiusAccountQueries.identity.useQuery(),
    agent: mobiusAccountQueries.agent.useQuery(),
    railway: mobiusAccountQueries.railway.useQuery(),
    // The Möbius credit meter Settings and the composer show.
    mobiusUsage: settingsQueries.providerUsage.useQuery('mobius'),
    claudeUsage: settingsQueries.providerUsage.useQuery('claude'),
  }
  return JSON.stringify(Object.fromEntries(Object.entries(reads).map(([name, read]) => [name, read.fetchStatus])))
}
const accountReads = () => JSON.parse(render([], {}, AccountReads).replaceAll('&quot;', '"'))
const linked = { account_mode: 'linked', account_unavailable: false, profile: { handle: 'owner' }, deployments: [] }

test('a ready trial is offered behind a confirmation, never activated on sight', () => {
  const html = render([
    [mobiusAccountQueries.identity.key, linked],
    [mobiusAccountQueries.agent.key, { ...available, trial: { state: 'ready' }, balance: { available_units: 0 } }],
    [['auth', 'providers', 'status'], { mobius: { available: true } }],
  ])
  assert.match(html, />Activate…<\/button>/)
  assert.doesNotMatch(html, />Activate trial</)
})

test('signed-out model access offers sign-in through the account page', () => {
  const html = render([
    [mobiusAccountQueries.identity.key, { account_mode: 'signed_out', account_unavailable: false, profile: null, deployments: [] }],
    [['auth', 'providers', 'status'], { mobius: { available: true } }],
  ], { onSignIn: () => {} })
  assert.match(html, />Sign in<\/button>/)
  assert.match(html, /Show Möbius models in pickers/)
  assert.doesNotMatch(html, /Möbius · You/)
})

test('used-up credit is called out instead of showing a zero balance', () => {
  const html = render([
    [mobiusAccountQueries.identity.key, linked],
    [mobiusAccountQueries.agent.key, { ...available, trial: { state: 'expired' }, balance: { available_units: 0 } }],
    [['auth', 'providers', 'status'], { mobius: { available: true } }],
  ], { onOpenCredits: () => {} })
  assert.match(html, /Out of credits/)
  // This gateway sends no `credits`: buying some would not run a model.
  assert.match(html, /Ask your Möbius provider to add more/)
  assert.doesNotMatch(html, /Add credits|buy more/)
})

test('models show the one credit balance and their prices in credits, never dollars', () => {
  const credits = { usd_per_credit: 0.5, model_only_micro: 2_400_000, model_only_expires_at: null, bought_micro: 5_000_000, owed_micro: 0 }
  const page = (changes, props = {}) => render([
    [mobiusAccountQueries.identity.key, linked],
    [mobiusAccountQueries.agent.key, { ...available, credits, ...changes }],
    [['auth', 'providers', 'status'], { mobius: { available: true } }],
  ], props)
  const held = page({}, { onOpenCredits: () => {} })
  assert.match(held, />7,400 credits</)
  assert.match(held, /Includes 2,400 free credits for Möbius models\./)
  assert.match(held, />Add credits<\/button>/)
  // Credits bought before the free trial is started already pay for models.
  const bought = { ...credits, model_only_micro: 0 }
  const both = page({ trial: { state: 'ready' }, credits: bought }, { onOpenCredits: () => {} })
  assert.match(both, />5,000 credits</)
  assert.match(both, />Add credits<\/button>/)
  assert.match(both, /Get 4,000 free credits</)
  assert.doesNotMatch(both, /to start using/)
  const fresh = page({ trial: { state: 'ready' }, credits: { ...bought, bought_micro: 0 } }, { onOpenCredits: () => {} })
  assert.match(fresh, /Start with 4,000 free credits</)
  assert.doesNotMatch(fresh, /used all your credits|>Add credits</)
  const spent = page({ credits: { ...credits, model_only_micro: 0, bought_micro: 0 } }, { onOpenCredits: () => {} })
  assert.match(spent, /used all your credits/)
  assert.match(spent, />Add credits<\/button>/)
  // Where credits cannot be bought, the page says where they can.
  const none = { credits: { ...credits, model_only_micro: 0, bought_micro: 0 } }
  const elsewhere = page(none, { creditsSummary: { mode: 'unpaired' } })
  // Until the wallet is read, nobody knows whether they can be bought here.
  assert.doesNotMatch(page(none), /buy more/)
  assert.match(elsewhere, /You can buy more from a Möbius started on mobius\.you\./)
  assert.doesNotMatch(elsewhere, />Add credits</)
  assert.doesNotMatch(held + spent, /\$/)

  // The wallet, read after the gateway, already has what was just bought.
  const wallet = { mode: 'customer', payouts_url: 'https://www.mobius.you/payouts', balance: { available_micro: 15_000_000 }, read_at: Date.now() + 60_000 }
  assert.match(page({ credits: bought }, { creditsSummary: wallet }), />15,000 credits</)

  // Bought credits that cannot be spent, as during a dispute, are never offered for models.
  const stuck = page({ credits: { ...bought, bought_unusable: true } }, { onOpenCredits: () => {} })
  assert.match(stuck, />0 credits</)
  assert.match(stuck, /5,000 credits you bought can’t be spent right now\./)
  assert.match(stuck, />See credits<\/button>/)
  assert.doesNotMatch(stuck, />5,000 credits<|used all your credits|>Add credits</)
  const freeLeft = page({ credits: { ...credits, bought_unusable: true } })
  assert.match(freeLeft, />2,400 credits</)
  assert.match(freeLeft, /Includes 2,400 free credits for Möbius models\. 5,000 credits you bought can’t be spent right now\./)

  // A dispute that holds all of them leaves none to count: they were not used up.
  const allHeld = { ...bought, bought_micro: 0, on_hold: true }
  const heldPage = page({ credits: allHeld }, { onOpenCredits: () => {} })
  assert.match(heldPage, /Credits you bought are on hold after a disputed or refunded payment\./)
  assert.match(heldPage, />See credits<\/button>/)
  assert.doesNotMatch(heldPage, /used all your credits|Out of credits|>Add credits</)
  assert.match(page({ credits: { ...allHeld, model_only_micro: 2_400_000 } }), />2,400 credits<.*Includes 2,400 free credits for Möbius models\. Credits you bought are on hold/)
})

test('a balance that could not be read is never shown as used up', () => {
  const html = render([
    [mobiusAccountQueries.identity.key, linked],
    [mobiusAccountQueries.agent.key, { ...available, trial: { state: 'expired' }, balance: { available_units: 0 }, credits: { unreadable: true } }],
    [['auth', 'providers', 'status'], { mobius: { available: true } }],
  ], { onOpenCredits: () => {} })
  assert.match(html, /Your balance could not be read just now\./)
  assert.match(html, />Try again<\/button>/)
  assert.doesNotMatch(html, /run out|Out of credits|used all|\$0/)
})

test('the picker switch shows provider status, so a change made elsewhere shows here too', () => {
  const switchFor = available => render([
    [mobiusAccountQueries.identity.key, linked],
    [['auth', 'providers', 'status'], { mobius: { available } }],
  ]).match(/<button[^>]*id="mobius-models-visible"[^>]*>/)[0]
  assert.match(switchFor(true), /aria-checked="true"/)
  assert.match(switchFor(false), /aria-checked="false"/)
})

test('while the account is still loading the section waits quietly instead of asking to sign in', () => {
  const html = render([[['auth', 'providers', 'status'], { mobius: { available: true } }]], { onSignIn: () => {} })
  assert.match(html, /aria-busy="true"/)
  assert.doesNotMatch(html, /Sign in/)
})

// The Möbius row of Settings › Background agents for one provider status.
function mobiusProviderRow(mobiusStatus) {
  const html = render([
    [['settings'], { background_agents: [{ provider: 'mobius', enabled: true }] }],
    [['auth', 'providers', 'status'], { mobius: { name: 'Möbius', ...mobiusStatus } }],
    [['models', 'registry'], { mobius: [] }],
  ], {}, SettingsView)
  const row = html.split('class="settings-bg-row ').find(part => part.includes('Möbius provider settings'))
  assert.ok(row, 'the Möbius row is rendered')
  return row.slice(0, row.indexOf('</button>'))
}

test('Möbius models turned off read as turned off, not as a signed-out account', () => {
  const off = mobiusProviderRow({ configured: false, available: false, error: 'Möbius models are turned off in Settings.' })
  assert.match(off, /Turned off/)
  assert.doesNotMatch(off, /Not signed in|Sign in/)
  const signedOut = mobiusProviderRow({ configured: false, available: true, error: 'Sign in to your Möbius account in Settings to use Möbius models.' })
  assert.match(signedOut, /Not signed in/)
  assert.match(signedOut, />Sign in</)
})

// The Accounts row's summary, on a reload before the identity read lands.
const savedSummary = { status: 'linked', mode: 'linked', handle: 'test_handle', avatar: '' }
function SummaryProbe() {
  const { status, handle } = useMobiusAccountSummary()
  return `${status}:${handle}`
}
const summaryAfterReload = () => render([[['identity-summary'], savedSummary]], {}, SummaryProbe)

test('after a reload the Accounts row paints the saved handle before the account is read', () => {
  assert.equal(summaryAfterReload(), 'linked:test_handle')
})

test('a failed account read reports the account unavailable, not its saved state', () => {
  // retryOnMount off: report the settled failure rather than a fresh retry.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryOnMount: false, staleTime: Infinity } } })
  try {
    client.setQueryData(['identity-summary'], savedSummary)
    client.getQueryCache().build(client, { queryKey: mobiusAccountQueries.identity.key })
      .setState({ status: 'error', error: new Error('down'), fetchStatus: 'idle' })
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(SummaryProbe)))
    assert.equal(html, 'unavailable:test_handle')
  } finally {
    client.clear()
  }
})

function settingsHtml() {
  return render([
    [['settings'], { background_agents: [{ provider: 'mobius', enabled: true }] }],
    [['auth', 'providers', 'status'], { mobius: { name: 'Möbius', configured: false, available: true } }],
    [['models', 'registry'], { mobius: [] }],
  ], {}, SettingsView)
}

// Keep last: a shared-browser session cannot be ended within this process.
test('a shared-browser guest never reads the owner’s Möbius account or credit', () => {
  assert.match(settingsHtml(), /id="settings-accounts-title"/)
  assert.deepEqual(accountReads(), {
    identity: 'fetching', agent: 'fetching', railway: 'fetching', mobiusUsage: 'fetching', claudeUsage: 'fetching',
  })
  beginSharedBrowserAuth()
  // A guest's own provider usage still loads; the owner's Möbius credit never does.
  assert.deepEqual(accountReads(), {
    identity: 'idle', agent: 'idle', railway: 'idle', mobiusUsage: 'idle', claudeUsage: 'fetching',
  })
  // Nor are the owner's accounts (Möbius and GitHub) shown to a guest.
  const guestHtml = settingsHtml()
  assert.doesNotMatch(guestHtml, /id="settings-accounts-title"/)
  assert.match(guestHtml, /id="settings-ai-title"/)
  // Nor does a guest see a saved summary of the owner's account.
  assert.equal(summaryAfterReload(), 'loading:null')
  // Only the owner can sign in to the account, so a guest is never asked to.
  const guestRow = mobiusProviderRow({ configured: false, available: true })
  assert.match(guestRow, /Not signed in/)
  assert.doesNotMatch(guestRow, />Sign in</)
})
