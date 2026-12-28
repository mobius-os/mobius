import assert from 'node:assert/strict'
import test from 'node:test'

import {
  _providerSwitchMemorySizeForTests,
  beginProviderSwitch,
  completeProviderSwitch,
  failProviderSwitch,
  clearProviderSwitch,
  createProviderSwitchId,
  getProviderSwitchState,
  isProviderSwitchBlocking,
  providerSwitchPayload,
  providerSwitchResponseData,
  providerSwitchSettled,
  resetProviderSwitchMemoryForTests,
  restorableProviderSwitch,
  resolveSwitchEffort,
  stageProviderSwitch,
  subscribeProviderSwitch,
} from '../providerSwitch.js'

test('staged cross-provider switch uses target Low default but preserves explicit None and Max', () => {
  const chatId = 'effort-handoff'
  const request = {
    chatId, sourceProvider: 'claude', provider: 'mobius', model: 'reflect',
    efforts: [{ value: 'none' }, { value: 'low' }, { value: 'high' }, { value: 'max' }],
    modelDefault: 'low', switchId: 'effort-handoff-1',
  }
  stageProviderSwitch(chatId, request)
  const pending = restorableProviderSwitch(getProviderSwitchState(chatId).request, chatId, 'claude')
  assert.equal(pending.modelDefault, 'low')
  for (const [saved, expected] of [[undefined, 'low'], ['none', 'none'], ['max', 'max']]) {
    const choice = resolveSwitchEffort(pending, 'medium', saved ? { mobius: saved } : {})
    assert.equal(choice.effort, expected)
    assert.equal(providerSwitchPayload({
      provider: pending.provider, model: pending.model,
      effort: choice.effort, effortByProvider: choice.effortByProvider,
      switchId: pending.switchId,
    }).agent_settings_json.effort, expected)
  }
  clearProviderSwitch(chatId)
})

test('a provider switch retries the installation originally picked, not a replacement', () => {
  const request = {
    chatId: 'target-installation', sourceProvider: 'claude', provider: 'app-8',
    model: 'ft-model', installation: 'original', switchId: 'switch-app',
  }
  stageProviderSwitch(request.chatId, request)
  const pending = getProviderSwitchState(request.chatId).request
  assert.equal(providerSwitchPayload(pending).expected_model_installation, 'original')
  clearProviderSwitch(request.chatId)
})

test('providerSwitchPayload carries the incoming model and stable request id', () => {
  const payload = providerSwitchPayload({
    provider: 'codex',
    model: 'gpt-5.4',
    effort: 'high',
    effortByProvider: { claude: 'medium', codex: 'high' },
    switchId: 'switch-stable',
  })

  assert.deepEqual(payload, {
    provider: 'codex',
    switch_id: 'switch-stable',
    agent_settings_json: {
      model: 'gpt-5.4',
      effort: 'high',
      effort_by_provider: { claude: 'medium', codex: 'high' },
    },
  })
})

test('providerSwitchPayload clears unsupported effort without erasing another provider memory', () => {
  assert.deepEqual(providerSwitchPayload({
    provider: 'mobius', model: 'no-effort', effort: null,
    effortByProvider: { claude: 'high' }, switchId: 'switch-no-effort',
  }), {
    provider: 'mobius', switch_id: 'switch-no-effort',
    agent_settings_json: {
      model: 'no-effort', effort: null, effort_by_provider: { claude: 'high' },
    },
  })
})

test('createProviderSwitchId returns a non-empty retry identity', () => {
  assert.match(createProviderSwitchId(), /\S+/)
})

test('provider switch retry identity survives a panel remount', () => {
  const saved = {
    chatId: 'chat-1',
    sourceProvider: 'claude',
    provider: 'codex',
    model: 'gpt-5.4',
    switchId: 'stable-after-close',
  }

  assert.equal(
    restorableProviderSwitch(saved, 'chat-1', 'claude'),
    saved,
  )
  assert.equal(restorableProviderSwitch(saved, 'chat-2', 'claude'), null)
  assert.equal(restorableProviderSwitch(saved, 'chat-1', 'codex'), null)
})

test('an unreadable 2xx body remains ambiguous instead of clearing retry state', async () => {
  const data = await providerSwitchResponseData({
    async json() {
      throw new Error('response body interrupted')
    },
  }, { provider: 'codex', switchId: 'switch-1' })
  assert.equal(data, null)
})

test('only the versioned response for this request is authoritative', async () => {
  const response = body => ({ async json() { return body } })
  const expected = { provider: 'codex', switchId: 'switch-1' }

  assert.equal(await providerSwitchResponseData(response({ ok: true }), expected), null)
  assert.equal(await providerSwitchResponseData(response({
    protocol: 'provider-switch-v1',
    switch_id: 'other-request',
    provider: 'codex',
  }), expected), null)
  assert.equal(await providerSwitchResponseData(response({
    protocol: 'provider-switch-v1',
    switch_id: 'switch-1',
    provider: 'claude',
  }), expected), null)

  const valid = {
    protocol: 'provider-switch-v1',
    switch_id: 'switch-1',
    provider: 'codex',
  }
  assert.deepEqual(
    await providerSwitchResponseData(response(valid), expected),
    valid,
  )
})

test('per-chat switching state survives a ChatView remount and blocks sends', () => {
  resetProviderSwitchMemoryForTests()
  const request = {
    chatId: 'chat-remount',
    sourceProvider: 'claude',
    provider: 'codex',
    switchId: 'stable-remount-id',
  }
  let notifications = 0
  const unsubscribe = subscribeProviderSwitch(
    request.chatId,
    () => { notifications += 1 },
  )

  stageProviderSwitch(request.chatId, request)
  beginProviderSwitch(request.chatId, request)
  assert.equal(getProviderSwitchState(request.chatId).request, request)
  assert.equal(getProviderSwitchState(request.chatId).status, 'switching')
  assert.equal(isProviderSwitchBlocking(request.chatId), true)
  assert.equal(notifications, 2)

  // A new subscriber is the store-level equivalent of the keyed ChatView
  // mounting again after A → B → A navigation.
  unsubscribe()
  assert.equal(getProviderSwitchState(request.chatId).request.switchId, 'stable-remount-id')
  clearProviderSwitch(request.chatId)
})

test('reload turns an orphaned in-flight request into an idempotent retry', () => {
  const items = new Map()
  const previousStorage = globalThis.sessionStorage
  globalThis.sessionStorage = {
    getItem: key => items.get(key) ?? null,
    setItem: (key, value) => items.set(key, value),
    removeItem: key => items.delete(key),
  }
  try {
    resetProviderSwitchMemoryForTests()
    const request = {
      chatId: 'chat-reload',
      sourceProvider: 'claude',
      provider: 'codex',
      switchId: 'stable-reload-id',
    }
    beginProviderSwitch(request.chatId, request)
    resetProviderSwitchMemoryForTests()

    const restored = getProviderSwitchState(request.chatId)
    assert.equal(restored.status, 'error')
    assert.equal(restored.request.switchId, 'stable-reload-id')
    assert.match(restored.error, /may have completed/i)
  } finally {
    resetProviderSwitchMemoryForTests()
    if (previousStorage === undefined) delete globalThis.sessionStorage
    else globalThis.sessionStorage = previousStorage
  }
})

test('clearing provider switches removes idle entries instead of caching them', () => {
  resetProviderSwitchMemoryForTests()
  for (let index = 0; index < 100; index += 1) {
    const chatId = `chat-idle-${index}`
    stageProviderSwitch(chatId, { chatId, switchId: `switch-${index}` })
    clearProviderSwitch(chatId)
  }
  assert.equal(_providerSwitchMemorySizeForTests(), 0)
})

test('dormant provider switch states preserve a large working set', () => {
  const items = new Map()
  const previousStorage = globalThis.sessionStorage
  globalThis.sessionStorage = {
    getItem: key => items.get(key) ?? null,
    setItem: (key, value) => items.set(key, value),
    removeItem: key => items.delete(key),
  }
  try {
    resetProviderSwitchMemoryForTests()
    const chatCount = 64
    for (let index = 0; index < chatCount; index += 1) {
      const chatId = `chat-dormant-${index}`
      stageProviderSwitch(chatId, {
        chatId,
        switchId: `switch-${index}`,
      })
    }

    assert.equal(
      _providerSwitchMemorySizeForTests(),
      chatCount,
    )
    assert.equal(getProviderSwitchState('chat-dormant-0').status, 'confirming')
    assert.equal(
      _providerSwitchMemorySizeForTests(),
      chatCount,
    )
  } finally {
    resetProviderSwitchMemoryForTests()
    if (previousStorage === undefined) delete globalThis.sessionStorage
    else globalThis.sessionStorage = previousStorage
  }
})

test('an answer waits out a provider switch in progress and learns whether it failed', async () => {
  const chatId = 'answer-during-switch'
  const request = { chatId, sourceProvider: 'claude', provider: 'codex', switchId: 'answer-1' }
  assert.equal(await providerSwitchSettled(chatId), true, 'no switch: nothing to wait for')
  stageProviderSwitch(chatId, request)
  assert.equal(await providerSwitchSettled(chatId), true, 'an unconfirmed pick changes nothing yet')

  for (const [settle, expected] of [
    [() => completeProviderSwitch(chatId, request, {}), true],
    [() => failProviderSwitch(chatId, request, 'No'), false],
  ]) {
    beginProviderSwitch(chatId, request)
    let outcome
    const settled = providerSwitchSettled(chatId).then(value => { outcome = value })
    await Promise.resolve()
    assert.equal(outcome, undefined, 'held while switching')
    settle()
    await settled
    assert.equal(outcome, expected)
  }
  clearProviderSwitch(chatId)
})
