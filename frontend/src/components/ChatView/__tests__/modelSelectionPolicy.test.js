import test from 'node:test'
import assert from 'node:assert/strict'

import {
  needsModelSelection,
  newChatInfo,
  resolvedChatSettings,
  selectedChatModel,
} from '../modelSelectionPolicy.js'


test('interactive chats require a model before sending', () => {
  assert.equal(needsModelSelection({
    showPicker: true,
    chatInfo: { effective: { model: null } },
  }), true)
})

test('a cold activation defers unknown model state to the authoritative send guard', () => {
  assert.equal(needsModelSelection({
    showPicker: true,
    chatInfo: null,
  }), false)
})

test('an explicit effective model lets the composer send', () => {
  assert.equal(needsModelSelection({
    showPicker: true,
    chatInfo: { effective: { model: 'gpt-5.6-sol' } },
  }), false)
})

test('a retained cache cannot hide the explicit per-chat model', () => {
  const chatInfo = {
    agent_settings_json: { model: 'gpt-5.6-sol', effort: 'high' },
    effective: { model: null, effort: 'xhigh' },
  }
  assert.equal(selectedChatModel(chatInfo), 'gpt-5.6-sol')
  assert.deepEqual(resolvedChatSettings(chatInfo), {
    model: 'gpt-5.6-sol',
    effort: 'xhigh',
  })
  assert.equal(needsModelSelection({ showPicker: true, chatInfo }), false)
})

test('app embeds that intentionally hide the picker retain their configured send path', () => {
  assert.equal(needsModelSelection({
    showPicker: false,
    chatInfo: { effective: { model: null } },
  }), false)
})

test('a New Chat shows the agent it will start with, then the one picked in it', () => {
  const owners = { provider: 'claude', model: 'opus', effort: 'high', effort_by_provider: { claude: 'high', codex: 'low' } }
  assert.equal(newChatInfo(null, null), null)
  assert.deepEqual(newChatInfo(owners, null), { provider: 'claude', effective: owners })
  const picked = newChatInfo(owners, {
    provider: 'app-7', expected_model_installation: 'install-1',
    agent_settings_json: { model: 'flash', effort: 'low' },
  })
  assert.equal(picked.provider, 'app-7')
  assert.equal(selectedChatModel(picked), 'flash')
  assert.equal(picked.effective.model_installation, 'install-1')
  assert.equal(picked.effective.effort, 'low')
})
