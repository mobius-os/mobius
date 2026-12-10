// A forgotten vault password is reset with a code mobius.you emails: the Keys
// gate offers "Forgot your password?" only while email reset is on, and the
// Keys page shows an Email reset row the owner turns on or off with the
// vault password.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import {
  EmailResetRow, ForgotPassword, KeysGate, KeysPage, closeKeysPages,
} from '../../components/SettingsView/KeysSection.jsx'
import { KEYS_QUERY, RECOVERY_QUERY } from '../../components/SettingsView/keysQueries.js'
import { recoveryHint, recoveryRow, resetCodeDigits, resetCodeError } from '../keysSettingsText.js'

const LOCK = { password_set: true, unlock_minutes: 60, min_password: 10, recovery: true }
const ON = { available: true, enabled: true, email_hint: 'o•••@example.com', reason: null }
const OFF = { ...ON, enabled: false }

function render(component, props, recovery, lock = LOCK) {
  const client = new QueryClient()
  client.setQueryData(KEYS_QUERY, { available: true, keys: [], requests: [], lock })
  if (recovery) client.setQueryData(RECOVERY_QUERY, recovery)
  return renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(component, props)))
}

const gate = recovery => {
  closeKeysPages()
  return render(KeysGate, { children: createElement('p', null, 'SECRET LIST') }, recovery)
}

test('the Keys gate offers Forgot your password? only while email reset is on', () => {
  const on = gate(ON)
  assert.match(on, /Forgot your password\?/)
  assert.doesNotMatch(on, /SECRET LIST/)
  const off = gate(OFF)
  assert.doesNotMatch(off, /Forgot your password/)
  assert.match(off, /Email reset is off, so a forgotten password can’t be reset/)
  assert.match(gate({ available: false, enabled: false, email_hint: null, reason: 'relink_needed' }),
    /connect your Möbius account again/)
  assert.match(gate({ available: false, enabled: false, email_hint: null, reason: 'not_linked' }),
    /Sign in to a Möbius account/)
  assert.doesNotMatch(gate(null), /Forgot your password|Email reset/, 'nothing flickers while it loads')
})

test('Forgot your password? first says where the code goes, then asks for it and a new password twice', () => {
  const first = render(ForgotPassword, { recovery: ON, minPassword: 10, onCancel() {}, onDone() {} })
  assert.match(first, /We&#x27;ll email a code to o•••@example\.com/)
  assert.match(first, />Send code</)
  assert.doesNotMatch(first, /New password/)
  const sent = render(ForgotPassword, {
    recovery: ON, minPassword: 10, onCancel() {}, onDone() {},
    initialSent: { email_hint: 'o•••@example.com', expires_in: 900 },
  })
  assert.match(sent, /We sent an 8-digit code to o•••@example\.com\. It works for 15 minutes\./)
  assert.match(sent, /Code from the email/)
  assert.match(sent, /autoComplete="one-time-code"|autocomplete="one-time-code"/)
  assert.match(sent, /aria-label="New password"/)
  assert.match(sent, /aria-label="New password again"/)
  assert.match(sent, /At least 10 characters/)
  assert.match(sent, />Reset password</)
  assert.match(sent, /Send a new code/)
  const done = render(ForgotPassword, {
    recovery: ON, minPassword: 10, onCancel() {}, onDone() {}, initialDone: { ok: true, recovery_enabled: false },
  })
  assert.match(done, /Your vault password is reset/)
  assert.match(done, /Email reset is off for now/)
})

test('the Keys page shows the Email reset row with Turn on or Turn off', () => {
  const page = recovery => render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, recovery)
  const on = page(ON)
  assert.match(on, /Email reset is on/)
  assert.match(on, /A code sent to o•••@example\.com sets a new one/)
  assert.match(on, />Turn off</)
  assert.match(page(OFF), />Turn on</)
  const unavailable = page({ available: false, enabled: false, email_hint: null, reason: 'relink_needed' })
  assert.match(unavailable, /connect your Möbius account again/)
  assert.doesNotMatch(unavailable, />Turn on<|>Turn off</)
  const noPassword = render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, OFF,
    { ...LOCK, password_set: false, recovery: false })
  assert.doesNotMatch(noPassword, /Email reset/, 'offered with the first password instead')
})

test('turning email reset on or off asks for the vault password', () => {
  const on = render(EmailResetRow, { recovery: OFF, initialOpen: true })
  assert.match(on, /Vault password/)
  assert.match(on, /Turn on email reset/)
  const off = render(EmailResetRow, { recovery: ON, initialOpen: true })
  assert.match(off, /Turn off email reset/)
})

test('a refused code says how many tries are left, or to ask for a new one', () => {
  const wrong = left => Object.assign(new Error('That code is wrong or has expired.'),
    { code: 'wrong_code', detail: { code: 'wrong_code', attempts_left: left } })
  assert.equal(resetCodeError(wrong(3)), 'That code is wrong or has expired. 3 tries left.')
  assert.equal(resetCodeError(wrong(1)), 'That code is wrong or has expired. 1 try left.')
  assert.equal(resetCodeError(wrong(0)), 'That code is wrong or has expired. Ask for a new code.')
  const burned = Object.assign(new Error('Too many attempts. Ask for a new code.'), { code: 'too_many_attempts' })
  assert.equal(resetCodeError(burned), 'Too many attempts. Ask for a new code.')
  assert.equal(resetCodeDigits(' 4829 1307 '), '48291307')
  assert.equal(resetCodeDigits('4829-1307'), '48291307')
})

test('the row and hint say why email reset is unavailable', () => {
  assert.equal(recoveryHint(null), '')
  assert.equal(recoveryHint(ON), '')
  assert.match(recoveryHint({ available: false, reason: 'unavailable' }), /can’t be reached/)
  assert.equal(recoveryRow(ON).title, 'Email reset is on')
  assert.equal(recoveryRow(OFF).title, 'Email reset is off')
})
