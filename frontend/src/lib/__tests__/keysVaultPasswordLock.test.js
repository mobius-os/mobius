// Settings › Keys shows each key's lock and is where the vault password is
// set, a key is unlocked or its lock taken off, and a new key is confirmed.
// (The only other place it is typed is the Unlock card Möbius draws in a chat.)
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import { KeyPage, KeysPage } from '../../components/SettingsView/KeysSection.jsx'
import { KEYS_QUERY } from '../../components/SettingsView/keysQueries.js'

const SITE = { host: 'api.example.com', methods: ['GET'], paths: ['/*'] }
const LOCK = { password_set: true, unlock_minutes: 60, min_password: 10 }

function key(overrides = {}) {
  return {
    name: 'weather',
    revision: 1,
    inject: { type: 'query', name: 'api_key' },
    grants: { agents: true, sites: [SITE], apps: [] },
    parts: [{ name: 'value', label: '', secret: true, multiline: false }],
    locked: false,
    unlocked_until: null,
    ...overrides,
  }
}

function render(component, props, keys, lock = LOCK) {
  const client = new QueryClient()
  client.setQueryData(KEYS_QUERY, { available: true, keys, requests: [], lock })
  return renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(component, props)))
}

const keyPage = (keys, lock) => render(KeyPage, { name: 'weather', onOpenKey() {}, onClose() {} }, keys, lock)

test('a locked key asks for the vault password here and hides Show', () => {
  const page = keyPage([key({ locked: true })])
  assert.match(page, /Locked with your vault password/)
  assert.match(page, /Unlock for 60 minutes/)
  assert.match(page, /Remove the lock/)
  assert.match(page, /Unlock card that Möbius shows/)
  assert.doesNotMatch(page, />Show</)
})

test('an unlocked key says until when and can be locked again early', () => {
  const page = keyPage([key({ locked: true, unlocked_until: '2026-11-30T22:00:00Z' })])
  assert.match(page, /Unlocked until/)
  assert.match(page, /Lock now/)
  assert.match(page, />Show</)
})

test('a key can be locked only once a vault password is set', () => {
  assert.match(keyPage([key()]), />.*Lock<\/button>/s)
  const without = keyPage([key()], { ...LOCK, password_set: false })
  assert.match(without, /Set a vault password on the Keys page/)
  assert.doesNotMatch(without, /Unlock for/)
})

test('the Keys page offers the vault password and marks locked keys', () => {
  const page = render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, [key({ locked: true })])
  assert.match(page, /Vault password/)
  assert.match(page, /Password set/)
  assert.match(page, /Locked · /)
  const fresh = render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, [key()], { ...LOCK, password_set: false })
  assert.match(fresh, /Set password/)
})

test('with a vault password set, adding a key asks for it and the key starts locked', () => {
  const page = render(KeyPage, { name: '', onOpenKey() {}, onClose() {} }, [])
  assert.match(page, /Vault password/)
  assert.match(page, /The key is saved locked/)
  const without = render(KeyPage, { name: '', onOpenKey() {}, onClose() {} }, [], { ...LOCK, password_set: false })
  assert.doesNotMatch(without, /Vault password/)
})

test('once a vault password is set, the Keys pages open only after it', async () => {
  const { KeysGate, closeKeysPages } = await import('../../components/SettingsView/KeysSection.jsx')
  closeKeysPages()
  const gated = render(KeysGate, { children: createElement('p', null, 'SECRET LIST') }, [key()])
  assert.match(gated, /Enter your vault password to see and manage your keys/)
  assert.doesNotMatch(gated, /SECRET LIST/)
  const ungated = render(KeysGate, { children: createElement('p', null, 'SECRET LIST') }, [key()], { ...LOCK, password_set: false })
  assert.match(ungated, /SECRET LIST/)
})

test('locked keys never promise that agents can read them', async () => {
  const { usedByRows, requestWording } = await import('../keysSettingsText.js')
  assert.equal(usedByRows(key({ locked: true }), {}).agents.sub, 'Can use it while unlocked, never read it')
  assert.equal(usedByRows(key(), {}).agents.sub, 'Can use it and read it')
  const ask = { id: 'agent-weather', requester: 'agent', key: 'weather', sites: [SITE], status: 'pending' }
  assert.match(requestWording({ ...ask, key_exists: false }, {}, { lockSet: true }).note, /saved locked.*never read it/)
  assert.match(requestWording({ ...ask, key_exists: true, key_locked: true }, {}).note, /never read it/)
  assert.match(requestWording({ ...ask, key_exists: true, key_locked: false }, {}).note, /read it and send it/)
})
