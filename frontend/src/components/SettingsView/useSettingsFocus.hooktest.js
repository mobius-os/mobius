import test from 'node:test'
import assert from 'node:assert/strict'
import { settingsFocusDestination } from './useSettingsFocus.js'

test('a page request opens that page, not the current model provider', () => {
  assert.deepEqual(settingsFocusDestination({ page: 'claude' }, 'codex'), {
    page: 'claude', anchor: null,
  })
  assert.deepEqual(settingsFocusDestination({ page: 'mobius' }, null), {
    page: 'mobius', anchor: null,
  })
})

test('section requests keep their existing destinations', () => {
  assert.deepEqual(settingsFocusDestination({ section: 'models' }, 'codex'), {
    page: 'codex', anchor: 'chat-models',
  })
  assert.deepEqual(settingsFocusDestination({ section: 'models' }, null), {
    page: null, anchor: 'ai-providers',
  })
  assert.deepEqual(settingsFocusDestination({ section: 'mobius-models' }, 'codex'), {
    page: 'mobius', anchor: null,
  })
  assert.deepEqual(settingsFocusDestination({ section: 'github' }, 'codex'), {
    page: null, anchor: 'github',
  })
})

test('customization is a known section focused on the overview, where the edit-mode switch sits', async () => {
  const { settingsSectionOrNull, settingsDeepLink } = await import('../../lib/settingsSections.js')
  assert.equal(settingsSectionOrNull('customization'), 'customization')
  assert.equal(settingsDeepLink('customization'), '/shell/?settings=customization')
  assert.deepEqual(settingsFocusDestination({ section: 'customization' }, 'codex'), {
    page: null, anchor: 'customization',
  })
})

test('devices and shared-mobius open their own pages, from any provider page', async () => {
  const { settingsSectionOrNull, settingsDeepLink } = await import('../../lib/settingsSections.js')
  for (const section of ['devices', 'shared-mobius']) {
    assert.equal(settingsSectionOrNull(section), section)
    assert.equal(settingsDeepLink(section), `/shell/?settings=${section}`)
    assert.deepEqual(settingsFocusDestination({ section }, 'codex'), { page: section, anchor: null })
    assert.deepEqual(settingsFocusDestination({ section }, null), { page: section, anchor: null })
  }
})
