/* A failed picker save blocks handoff until an explicit, successful retry. */
import assert from 'node:assert/strict'
import test from 'node:test'
import {
  afterSettingsSaved, discardFailedSettingsSave, failedSettingsSave, queueSettingsSave,
} from '../settingsSaveQueue.js'

for (const failure of ['HTTP', 'network']) {
  test(`${failure} failure blocks handoff; explicit Retry saves before POST`, async () => {
    const tail = { current: Promise.resolve() }
    const calls = []
    let attempts = 0
    const save = async () => {
      calls.push('PATCH')
      if (++attempts === 1) {
        if (failure === 'network') throw new Error('offline')
        return 'Could not save. Try again.'
      }
      return ''
    }
    const failed = await queueSettingsSave(tail, save, 'chat-a')
    assert.equal(failed.ok, false)
    const errors = []
    const handoff = () => { calls.push('POST'); return true }
    assert.equal(await afterSettingsSaved(tail, error => errors.push(error), handoff,
      { chatId: 'chat-a' }), false)
    assert.deepEqual(calls, ['PATCH'])
    assert.equal(errors.length, 1)
    assert.equal(await afterSettingsSaved(tail, error => errors.push(error), handoff,
      { chatId: 'chat-a', retryFailed: true }), true)
    assert.deepEqual(calls, ['PATCH', 'PATCH', 'POST'])
    assert.equal(errors.length, 1)
  })
}

test('failed explicit retry still cannot hand off; next confirmation can retry again', async () => {
  const tail = { current: Promise.resolve() }
  let patches = 0
  let posts = 0
  const save = async () => { patches++; return patches < 3 ? 'Could not save.' : '' }
  await queueSettingsSave(tail, save, 'chat-a')
  const retry = () => afterSettingsSaved(tail, () => {}, () => { posts++; return true },
    { chatId: 'chat-a', retryFailed: true })
  assert.equal(await retry(), false)
  assert.equal(posts, 0)
  assert.equal(await retry(), true)
  assert.equal(patches, 3)
  assert.equal(posts, 1)
})

test('a newer queued edit wins over an old failed save before handoff', async () => {
  const tail = { current: Promise.resolve() }
  let finishFirst
  const first = queueSettingsSave(tail, () => new Promise(resolve => { finishFirst = resolve }), 'chat-a')
  let posts = 0
  const switchAttempt = afterSettingsSaved(tail, () => assert.fail('old failure was superseded'),
    () => { posts++; return true }, { chatId: 'chat-a' })
  const second = queueSettingsSave(tail, async () => '', 'chat-a')
  await Promise.resolve()
  finishFirst('Could not save.')
  assert.equal((await first).ok, false)
  assert.equal((await second).ok, true)
  assert.equal(await switchAttempt, true)
  assert.equal(posts, 1)
})

test('a later complete picker write can recover a failed model choice before handoff', async () => {
  const tail = { current: Promise.resolve() }
  let saved = { model: 'old', effort: 'low' }
  await queueSettingsSave(tail, async () => 'Could not save.', 'chat-a')
  await queueSettingsSave(tail, async () => {
    saved = { model: 'new', effort: 'high' }
    return ''
  }, 'chat-a')
  assert.equal(await afterSettingsSaved(tail, () => assert.fail('latest write succeeded'), () => {
    assert.deepEqual(saved, { model: 'new', effort: 'high' })
    return true
  }, { chatId: 'chat-a' }), true)
})

test('queued writes stay ordered after a failed save', async () => {
  const tail = { current: Promise.resolve() }
  const calls = []
  let finishFirst
  const first = queueSettingsSave(tail, () => new Promise(resolve => { finishFirst = resolve }), 'chat-a')
  const second = queueSettingsSave(tail, async () => { calls.push('second'); return '' }, 'chat-a')
  await Promise.resolve()
  assert.deepEqual(calls, [])
  finishFirst('Could not save. Try again.')
  assert.equal((await first).ok, false)
  assert.equal((await second).ok, true)
  assert.deepEqual(calls, ['second'])
})

test('a reopened picker recovers its exact failed choice and error from the tail', async () => {
  const tail = { current: Promise.resolve() }
  const choice = { agent_settings_json: {
    model: 'new-model', effort: 'high', effort_by_provider: { claude: 'high' },
  } }
  await queueSettingsSave(tail, async () => 'Could not save. Try again.', 'chat-a', choice)
  const restored = await failedSettingsSave(tail, 'chat-a')
  assert.equal(restored.error, 'Could not save. Try again.')
  assert.deepEqual(restored.draft, choice)
  assert.equal(await failedSettingsSave(tail, 'chat-b'), null)
  await queueSettingsSave(tail, async () => '', 'chat-a', choice)
  assert.equal(await failedSettingsSave(tail, 'chat-a'), null)
})

test('reopen never restores a failed choice superseded by a newer pending edit', async () => {
  const tail = { current: Promise.resolve() }
  queueSettingsSave(tail, async () => 'Could not save.', 'chat-a', {
    agent_settings_json: { model: 'old-failed' },
  })
  // The popover reads the tail while the failed save is still its last write;
  // a newer edit is queued before that read settles.
  const read = failedSettingsSave(tail, 'chat-a')
  const newer = queueSettingsSave(tail, async () => '', 'chat-a', {
    agent_settings_json: { model: 'newer' },
  })
  assert.equal(await read, null)
  assert.equal((await newer).ok, true)
})

test('discarding a failed save frees the handoff, but never a newer save', async () => {
  const tail = { current: Promise.resolve() }
  await queueSettingsSave(tail, async () => 'Could not save.', 'chat-a', {})
  await discardFailedSettingsSave(tail, 'chat-a')
  assert.equal(await failedSettingsSave(tail, 'chat-a'), null)
  assert.equal(await afterSettingsSaved(tail, () => assert.fail('blocked'), async () => true,
    { chatId: 'chat-a' }), true)

  queueSettingsSave(tail, async () => 'Could not save.', 'chat-a', {})
  const discarding = discardFailedSettingsSave(tail, 'chat-a')
  const newer = queueSettingsSave(tail, async () => 'Still failing.', 'chat-a', {})
  await discarding
  assert.equal(tail.current, newer)
  assert.equal((await failedSettingsSave(tail, 'chat-a')).error, 'Still failing.')
})
