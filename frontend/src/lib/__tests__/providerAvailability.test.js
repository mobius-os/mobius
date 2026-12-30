import test from 'node:test'
import assert from 'node:assert/strict'
import {
  PROVIDER_AVAILABILITY_PHASE,
  configuredProviderOrder,
  configuredProviderSet,
  mobiusCreditProblem,
  providerAvailabilityNeedsAttention,
  resolveProviderAvailability,
  visibleProviderModels,
} from '../providerAvailability.js'

test('availability has explicit loading, ready, and error phases', () => {
  assert.equal(
    resolveProviderAvailability({ data: undefined, isError: false }).phase,
    PROVIDER_AVAILABILITY_PHASE.LOADING,
  )
  assert.equal(
    resolveProviderAvailability({ data: {}, isError: false }).phase,
    PROVIDER_AVAILABILITY_PHASE.READY,
  )
  assert.equal(
    resolveProviderAvailability({ data: undefined, isError: true }).phase,
    PROVIDER_AVAILABILITY_PHASE.ERROR,
  )
})

test('provider-specific settings list only connected providers', () => {
  assert.deepEqual(
    configuredProviderOrder(['claude', 'codex'], new Set(['codex'])),
    ['codex'],
  )
  assert.deepEqual(
    configuredProviderOrder(['claude', 'codex'], new Set()),
    [],
  )
})

test('configured is the only provider availability authority', () => {
  const configured = configuredProviderSet({
    codex: { configured: true },
    claude: { configured: false },
    retiredAlias: { authenticated: true },
    unavailable: { configured: true, available: false },
    future: {},
  })

  assert.deepEqual([...configured], ['codex'])
})

test('an unavailable retained provider exposes only its selected model', () => {
  const models = [{ id: 'one' }, { id: 'two' }]
  const configured = new Set(['codex'])

  assert.deepEqual(visibleProviderModels('codex', models, configured), models)
  assert.deepEqual(
    visibleProviderModels('claude', models, configured, 'claude', 'two'),
    [{ id: 'two' }],
  )
  assert.deepEqual(visibleProviderModels('future', models, configured, 'claude', 'two'), [])
})

test('attention means status failure or no configured provider, not optional disconnects', () => {
  assert.equal(providerAvailabilityNeedsAttention({
    phase: PROVIDER_AVAILABILITY_PHASE.ERROR,
    configuredProviders: new Set(),
  }), true)
  assert.equal(providerAvailabilityNeedsAttention({
    phase: PROVIDER_AVAILABILITY_PHASE.READY,
    configuredProviders: new Set(),
  }), true)
  assert.equal(providerAvailabilityNeedsAttention({
    phase: PROVIDER_AVAILABILITY_PHASE.READY,
    configuredProviders: new Set(['codex']),
  }), false)
})

test('Möbius is out of credit only when its balance says nothing is spendable', () => {
  assert.equal(mobiusCreditProblem({ trial: { balance: { spendable_units: 0 } } }), 'Out of credits')
  assert.equal(mobiusCreditProblem({ trial: { balance: { spendable_units: 1_250_000 } } }), '')
  const empty = { spendable_units: 0 }
  assert.equal(mobiusCreditProblem({ trial: { balance: empty, credits: { bought_micro: 0 } } }), 'Out of credits')
  // Bought credits nobody could read are not used-up ones.
  assert.equal(mobiusCreditProblem({ trial: { balance: empty, credits: { bought_micro: null } } }), '')
  // A dispute can hold all of them: nothing was used up.
  const held = { bought_micro: 0, restriction: 'a card payment is disputed' }
  assert.equal(mobiusCreditProblem({ trial: { balance: empty, credits: held } }), 'Credits on hold')
  assert.equal(mobiusCreditProblem({ trial: { balance: { spendable_units: 5 }, credits: held } }), '')
  // No balance (signed out, app caller, broker unreachable) is not a verdict.
  assert.equal(mobiusCreditProblem({ trial: null }), '')
  assert.equal(mobiusCreditProblem(undefined), '')
})
