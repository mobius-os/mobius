import test from 'node:test'
import assert from 'node:assert/strict'
import { modelEfforts, modelSelectionSettings, rememberEffort, validEffort } from '../../ui/modelEfforts.js'

const providerEfforts = [
  { value: 'low', label: 'Low' },
  { value: 'medium', label: 'Medium' },
  { value: 'high', label: 'High' },
]

test('modelEfforts keeps provider defaults for legacy registry rows', () => {
  assert.equal(modelEfforts(providerEfforts, { id: 'legacy' }), providerEfforts)
})

test('modelEfforts honors model-specific levels and future values', () => {
  assert.deepEqual(
    modelEfforts(providerEfforts, {
      id: 'future',
      effort_levels: ['low', 'high', { value: 'max', label: 'Maximum' }],
    }),
    [
      { value: 'low', label: 'Low' },
      { value: 'high', label: 'High' },
      { value: 'max', label: 'Maximum' },
    ],
  )
})

test('modelEfforts hides effort for a model that takes no effort setting', () => {
  const efforts = modelEfforts(providerEfforts, { id: 'haiku', effort_levels: [] })
  assert.deepEqual(efforts, [])
  assert.equal(validEffort(efforts, 'high'), null)
  assert.deepEqual(rememberEffort({ claude: 'high', mobius: 'medium' }, 'mobius', null), { claude: 'high' })
  assert.deepEqual(modelSelectionSettings('no-effort', null, { claude: 'high' }), {
    model: 'no-effort', effort: null, effort_by_provider: { claude: 'high' },
  })
})

test('validEffort replaces a level unsupported by the selected model', () => {
  assert.equal(validEffort(providerEfforts, 'max'), 'medium')
  assert.equal(validEffort(providerEfforts, 'high'), 'high')
})

test('validEffort uses the listed model default instead of None on a new selection', () => {
  const reflect = modelEfforts(providerEfforts, {
    id: 'reflect', effort_levels: ['none', 'low', 'high', 'max'], default_effort: 'low',
  })
  assert.deepEqual(reflect.map(({ value }) => value), ['none', 'low', 'high', 'max'])
  assert.equal(validEffort(reflect, undefined, 'low'), 'low')
  assert.equal(validEffort(reflect, 'none', 'low'), 'none')
  assert.equal(validEffort(reflect, 'max', 'low'), 'max')
})
