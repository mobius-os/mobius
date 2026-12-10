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
  EmailResetRow, ForgotPassword, KeysGate, KeysPage, VaultPassword, closeKeysPages,
} from '../../components/SettingsView/KeysSection.jsx'
import { AccountSection } from '../../components/SettingsView/MobiusAccountPage.jsx'
import { KEYS_QUERY, RECOVERY_QUERY } from '../../components/SettingsView/keysQueries.js'
import {
  disconnectRecoveryWarning, recoveryAction, recoveryHint, recoveryRow, resetCodeDigits, resetCodeError,
} from '../keysSettingsText.js'

const LOCK = { password_set: true, unlock_minutes: 60, min_password: 10, recovery: true }
const ON = { available: true, enabled: true, configured: true, email_hint: 'o•••@example.com', reason: null }
const OFF = { ...ON, enabled: false, configured: false }
const OUTAGE = { available: false, enabled: false, configured: true, email_hint: null, reason: 'unavailable' }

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
  // Signing in again is not enough: email reset is turned on again with the vault password.
  assert.match(gate({ available: false, enabled: false, email_hint: null, reason: 'not_linked' }),
    /sign in to your Möbius account in Settings › Account, then turn email reset on from the Keys page with your vault password/)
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
  assert.match(recoveryHint({ available: false, reason: 'local_address' }), /its own web address/)
  assert.equal(recoveryRow(ON).title, 'Email reset is on')
  assert.equal(recoveryRow(OFF).title, 'Email reset is off')
})

test('Turn off stays on the Keys page while the account is out of reach, driven by the vault’s own half', () => {
  const page = recovery => render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, recovery)
  const outage = page(OUTAGE)
  assert.match(outage, /Email reset is set up here/)
  assert.match(outage, /can’t be reached to check it/)
  assert.match(outage, />Turn off</)
  assert.doesNotMatch(page({ ...OUTAGE, configured: false }), />Turn on<|>Turn off</)
  assert.equal(recoveryAction(OUTAGE), 'off')
  assert.equal(recoveryAction(ON), 'off')
  assert.equal(recoveryAction(OFF), 'on')
  // Set up here, but the account doesn't hold its half: turning on again finishes it.
  assert.equal(recoveryAction({ ...OFF, configured: true }), 'on')
  assert.equal(recoveryRow({ ...OFF, configured: true }).title, 'Email reset isn’t finished')
  assert.equal(recoveryAction(null), null)
  const off = render(EmailResetRow, { recovery: OUTAGE, initialOpen: true })
  assert.match(off, /Turn off email reset/)
  const pending = recoveryRow({ ...OUTAGE, configured: false, account_cleanup_pending: true })
  assert.equal(pending.title, 'Email reset is off')
  assert.match(pending.sub, /still keeps its old half, which opens nothing now/)
})

const passwordForm = (props, recovery = ON) => render(VaultPassword, {
  lock: LOCK, anyLocked: false, recovery, onSaved() {}, ...props,
})

test('changing the password asks for the current one, even with no key locked', () => {
  const change = passwordForm({ initialMode: 'change' })
  assert.match(change, /aria-label="Current password"/)
  assert.match(change, />Save password</)
  assert.match(change, /If you forget it, a code emailed to you sets a new one/)
  assert.doesNotMatch(change, /Reset it by email if I forget it/, 'a change keeps email reset as it is')
  // A new lock is a separate, explicit choice, and only while no key is locked.
  assert.match(change, /Forgot it\? Replace the lock/)
  assert.doesNotMatch(passwordForm({ initialMode: 'change', anyLocked: true }), /Replace the lock/)
})

test('replacing the lock says it turns email reset off, and offers it again', () => {
  const replace = passwordForm({ initialMode: 'replace' })
  assert.doesNotMatch(replace, /Current password/)
  assert.match(replace, /A new lock replaces this one, without your current password/)
  assert.match(replace, /Email reset is turned off: your Möbius account’s half won’t open the new lock/)
  assert.match(replace, />Replace the lock</)
  assert.match(replace, /Reset it by email if I forget it/)
  assert.match(replace, /I know the current password/)
  const noReset = passwordForm({ initialMode: 'replace' }, { ...OFF, available: false, reason: 'not_linked' })
  assert.doesNotMatch(noReset, /Email reset is turned off/, 'nothing to lose')
  assert.match(noReset, /locked keys can’t be opened again/)
})

test('disconnecting the account warns that email reset goes and needs the vault password again', () => {
  assert.equal(disconnectRecoveryWarning(null), '')
  assert.equal(disconnectRecoveryWarning(OFF), '')
  for (const recovery of [ON, OUTAGE]) {
    assert.match(disconnectRecoveryWarning(recovery), /turns off email reset of your vault password/)
    assert.match(disconnectRecoveryWarning(recovery), /Signing in again, even to the same account, doesn’t turn it back on/)
    assert.match(disconnectRecoveryWarning(recovery), /vault password in Settings › Keys/)
  }
  const section = (recovery, intent) => render(AccountSection, {
    identity: { account_mode: 'linked' }, intent, onIntent() {}, onDisconnected() {}, dashboard: '',
  }, recovery)
  assert.match(section(ON, 'disconnect'), /turns off email reset of your vault password/)
  assert.match(section(ON, 'reconnect'), /turns off email reset of your vault password/)
  assert.doesNotMatch(section(OFF, 'disconnect'), /email reset/)
  assert.doesNotMatch(section(ON, null), /email reset/, 'only once the owner chose to disconnect')
})
