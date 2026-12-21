/** Job agent choices are explicit, cancel-safe and use the chat picker's own
 *  list and live model metadata. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import { authQueries, modelQueries } from '../../hooks/queries.js'
import useUpdateAgentChoice from '../../components/SettingsView/useUpdateAgentChoice.jsx'
// The catalog hook only combines query hooks (mocked here) and keeps no React
// state, so a test may read it outside a render.
import {
  agentModelChoices, agentModelRows, useAgentModelCatalog as readAgentModelCatalog,
} from '../../components/ui/AgentModelList.jsx'
import { chooserNotice, resolveAgentChoice } from '../../components/ui/AgentChooserDialog.jsx'

test('closing or unmounting the job picker cancels without a selection', async () => {
  const hook = renderHook(useUpdateAgentChoice)
  const first = hook.result.current.chooseAgent()
  assert.equal(hook.result.current.chooseAgent(), first, 'double click shares the one choice')
  hook.result.current.agentPicker.props.onCancel()
  assert.equal(await first, null)
  assert.equal(hook.result.current.agentPicker, null)
  const second = hook.result.current.chooseAgent()
  hook.unmount()
  assert.equal(await second, null)
})

test('confirming resolves the exact choice and permits another independent job', async () => {
  const hook = renderHook(useUpdateAgentChoice)
  const request = hook.result.current.chooseAgent()
  const picker = hook.result.current.agentPicker
  assert.equal(picker.props.title, 'Update agent')
  assert.equal(picker.props.confirmLabel, 'Start update agent')
  assert.match(picker.props.description, /Uses your latest chat agent/)
  const choice = { provider: 'codex', model: 'codex-test', effort: 'high' }
  picker.props.onChoose(choice)
  assert.deepEqual(await request, choice)
  const next = hook.result.current.chooseAgent()
  assert.notEqual(request, next)
  hook.unmount()
  assert.equal(await next, null)
})

const registry = {
  providers: {
    codex: [{ id: 'codex-test', label: 'Codex Test', effort_levels: ['low', 'high'] }, { id: 'hidden', label: 'Hidden' }],
    claude: [{ id: 'claude-test', label: 'Claude Test', effort_levels: ['medium'] }],
    mobius: [{ id: 'offline-model', label: 'Offline' }],
  },
  // Legacy replacement metadata must never swap out the saved choice.
  replacements: { codex: { retired: 'codex-test' } },
}
const statuses = {
  codex: { configured: true }, claude: { configured: true }, mobius: { configured: true, available: false },
}
const prefs = {
  hidden_ids: ['hidden'], recent_ids: ['claude-test'],
  selected_agent: { provider: 'codex', model: 'codex-test', effort: 'high' },
}

// The catalog the pickers read, from the real hook over mocked queries.
function mockCatalog(t, {
  registryData = registry, prefsData = prefs, statusData = statuses,
  prefsReadFailed = false, prefsFetching = false, registryReadFailed = false, statusReadFailed = false,
  statusCached = true,
} = {}) {
  const query = (data, extra = {}) => ({
    data, isPending: false, isLoading: false, isFetching: false, isError: false, isSuccess: true, refetch() {}, ...extra,
  })
  t.mock.method(modelQueries.registry, 'useQuery', () => query(registryData, { isError: registryReadFailed }))
  t.mock.method(modelQueries.prefs, 'useQuery', () => query(prefsData, {
    isError: prefsReadFailed, isFetching: prefsFetching,
  }))
  t.mock.method(authQueries.provider.statuses, 'useQuery', () => query(statusCached ? statusData : undefined, {
    isError: statusReadFailed, isSuccess: !statusReadFailed,
  }))
  return readAgentModelCatalog()
}

test('the list is one recency-ordered mix of connected providers without hidden models', t => {
  const catalog = mockCatalog(t)
  const base = { registry, prefs, configuredProviders: catalog.availability.configuredProviders }
  const rows = agentModelRows({ ...base, selection: { provider: 'codex', model: 'codex-test' } })
  assert.deepEqual(rows.map(({ pid, model }) => `${pid}:${model.id}`), ['claude:claude-test', 'codex:codex-test'])
  const selectedHidden = agentModelRows({ ...base, selection: { provider: 'codex', model: 'hidden' } })
  assert.ok(selectedHidden.some(row => row.model.id === 'hidden'), 'a hidden model stays visible while selected')
})

test('a disconnected active provider keeps only its active row, for context', () => {
  const rows = agentModelRows({
    registry: { providers: { ...registry.providers, mobius: [{ id: 'a' }, { id: 'b' }] } },
    prefs: { hidden_ids: [], recent_ids: [] },
    configuredProviders: new Set(['codex', 'claude']),
    selection: { provider: 'mobius', model: 'b' },
  })
  assert.deepEqual(rows.filter(row => row.pid === 'mobius').map(row => row.model.id), ['b'])
})

test('the Brain recovery can list one provider and reveal hidden models without new prefs', t => {
  const catalog = mockCatalog(t)
  const base = { registry, prefs, configuredProviders: catalog.availability.configuredProviders }
  const ids = rows => rows.map(({ pid, model }) => `${pid}:${model.id}`)
  assert.deepEqual(ids(agentModelRows({ ...base, onlyProvider: 'codex' })), ['codex:codex-test'])
  assert.deepEqual(
    ids(agentModelRows({ ...base, onlyProvider: 'codex', revealHidden: true })),
    ['codex:codex-test', 'codex:hidden'],
  )
  const { order, displayed } = agentModelChoices({ registry, prefs, onlyProvider: 'codex' })
  assert.deepEqual(order, ['codex'])
  assert.deepEqual(displayed.codex.map(m => m.id), ['codex-test'])
  assert.deepEqual(prefs.hidden_ids, ['hidden'], 'revealing never edits preferences')
})

test('the job agent starts as the latest chat agent and a pick only stages another', t => {
  const catalog = mockCatalog(t)
  const saved = resolveAgentChoice(catalog)
  assert.deepEqual(saved.selection, { provider: 'codex', model: 'codex-test' })
  assert.deepEqual(saved.agent, { provider: 'codex', model: 'codex-test', effort: 'high' })
  assert.equal(saved.confirmable, true)
  const staged = resolveAgentChoice(catalog, { provider: 'claude', model: 'claude-test', effort: 'high' })
  assert.deepEqual(staged.agent, { provider: 'claude', model: 'claude-test', effort: 'medium' },
    'an effort the model does not take falls back to one it does')
})

test('the job chooser uses the live model default without erasing explicit None or Max', t => {
  const catalog = mockCatalog(t, {
    registryData: { providers: { mobius: [
      { id: 'reflect', label: 'Reflect', effort_levels: ['none', 'low', 'high', 'max'], default_effort: 'low' },
    ] } },
    statusData: { mobius: { configured: true } },
  })
  for (const [saved, expected] of [[undefined, 'low'], ['none', 'none'], ['max', 'max']]) {
    const choice = resolveAgentChoice(catalog, { provider: 'mobius', model: 'reflect', effort: saved })
    assert.equal(choice.agent.effort, expected)
  }
})

test('an unavailable saved agent stays shown but can never be confirmed as another model', t => {
  for (const selected_agent of [
    { provider: 'codex', model: 'retired', effort: 'high' },
    { provider: 'mobius', model: 'offline-model' },
    null,
  ]) {
    const catalog = mockCatalog(t, { prefsData: { ...prefs, selected_agent } })
    const choice = resolveAgentChoice(catalog)
    assert.equal(choice.agent, null, JSON.stringify(selected_agent))
    assert.equal(choice.confirmable, false)
    assert.equal(choice.problem, selected_agent ? 'unavailable' : 'none')
    assert.equal(choice.selection.model, selected_agent?.model || '')
    const picked = resolveAgentChoice(catalog, { provider: 'codex', model: 'codex-test', effort: 'high' })
    assert.equal(picked.confirmable, true, 'an explicit listed pick can be confirmed')
  }
})

test('a failed or in-flight preference read cannot confirm the cached agent', t => {
  // A failed read keeps the last-known preferences beside the error.
  assert.equal(resolveAgentChoice(mockCatalog(t, { prefsReadFailed: true })).confirmable, false)
  const refreshing = resolveAgentChoice(mockCatalog(t, { prefsFetching: true }))
  assert.equal(refreshing.confirmable, false)
  assert.equal(refreshing.problem, 'refreshing', 'the disabled confirm says why: the agents are loading')
})

test('a failed catalog or provider-status read cannot confirm the cached agent', t => {
  const registryFailed = resolveAgentChoice(mockCatalog(t, { registryReadFailed: true }))
  assert.equal(registryFailed.confirmable, false)
  assert.equal(registryFailed.problem, 'load')
  const cached = mockCatalog(t, { statusReadFailed: true })
  const statusFailed = resolveAgentChoice(cached)
  assert.equal(statusFailed.confirmable, false)
  assert.equal(statusFailed.problem, 'verify')
  assert.equal(chooserNotice(statusFailed, cached), 'verify',
    'with statuses cached the list shows no warning, so the chooser explains the disabled confirm')
})

test('unreadable provider status is not reported as an unavailable saved agent', t => {
  // Nothing cached: no provider counts as connected, so the saved agent has
  // no runnable row. The list's own Retry warning explains why.
  const uncached = mockCatalog(t, { statusCached: false, statusReadFailed: true })
  const choice = resolveAgentChoice(uncached)
  assert.equal(choice.agent, null)
  assert.equal(choice.problem, 'verify')
  assert.equal(chooserNotice(choice, uncached), null, 'the list already shows its Retry warning')
})
