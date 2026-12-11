// A forgotten vault password is reset with a code mobius.you emails: the Keys
// gate offers "Forgot your password?" only while email reset is on, and the
// Keys page shows an Email reset row the owner turns on or off with the
// vault password. For now only deployments mobius.you manages offer it.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import {
  EmailResetRow, ForgotPassword, KeysGate, KeysPage, VaultPassword, closeKeysPages,
} from '../../components/SettingsView/KeysSection.jsx'
import { KEYS_QUERY, RECOVERY_QUERY } from '../../components/SettingsView/keysQueries.js'
import {
  MANAGED_ONLY, recoveryActions, recoveryHint, recoveryRow, resetCodeDigits, resetCodeError,
} from '../keysSettingsText.js'

const LOCK = { password_set: true, unlock_minutes: 60, min_password: 10, recovery: true }
const ON = { available: true, enabled: true, configured: true, email_hint: 'o•••@example.com', reason: null }
const OFF = { ...ON, enabled: false, configured: false }
const OUTAGE = { available: false, enabled: false, configured: true, email_hint: null, reason: 'unavailable' }
const UNCONFIRMED = { ...ON, enabled: false, configured: true }
const SELF_HOSTED = { available: false, enabled: false, configured: false, email_hint: null, reason: 'managed_only' }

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
  const selfHosted = gate(SELF_HOSTED)
  assert.doesNotMatch(selfHosted, /Forgot your password/)
  assert.match(selfHosted, /Email reset is available on Möbius deployments managed by mobius\.you\./)
  // Even a vault that somehow keeps a split never offers a code here.
  assert.doesNotMatch(gate({ ...SELF_HOSTED, configured: true }), /Forgot your password/)
  assert.doesNotMatch(gate(null), /Forgot your password|Email reset/, 'nothing flickers while it loads')
})

test('Forgot your password? says where the code goes, then asks for the code alone', () => {
  const first = render(ForgotPassword, { recovery: ON, minPassword: 10, onCancel() {}, onDone() {} })
  assert.match(first, /We&#x27;ll email a code to o•••@example\.com/)
  assert.match(first, />Send code</)
  assert.doesNotMatch(first, /New password|Code from the email/)
  const sent = render(ForgotPassword, {
    recovery: ON, minPassword: 10, onCancel() {}, onDone() {},
    initialSent: { email_hint: 'o•••@example.com', expires_in: 900 },
  })
  assert.match(sent, /We sent an 8-digit code to o•••@example\.com\. It works for 15 minutes\./)
  assert.match(sent, /Code from the email/)
  assert.match(sent, /autoComplete="one-time-code"|autocomplete="one-time-code"/)
  assert.match(sent, />Continue</)
  assert.match(sent, /Send a new code/)
  assert.doesNotMatch(sent, /New password|Reset password/, 'the password waits until the code is accepted')
  const done = render(ForgotPassword, {
    recovery: ON, minPassword: 10, onCancel() {}, onDone() {}, initialDone: { ok: true, recovery_enabled: false },
  })
  assert.match(done, /Your vault password is reset/)
  assert.match(done, /Email reset is off for now/)
})

test('once the code is accepted, the new password is asked for twice, and the code field goes', () => {
  const accepted = render(ForgotPassword, {
    recovery: ON, minPassword: 10, onCancel() {}, onDone() {},
    initialSent: { email_hint: 'o•••@example.com', expires_in: 900 },
    initialChecked: { ok: true, checked: true, expires_in: 840 },
  })
  assert.match(accepted, /Code accepted\. Choose a new vault password/)
  assert.match(accepted, /aria-label="New password"/)
  assert.match(accepted, /aria-label="New password again"/)
  assert.match(accepted, /At least 10 characters/)
  assert.match(accepted, />Reset password</)
  assert.doesNotMatch(accepted, /Code from the email|Send a new code|>Continue</)
  // An account that can't check codes yet: the reset checks it, so say nothing was accepted.
  const unchecked = render(ForgotPassword, {
    recovery: ON, minPassword: 10, onCancel() {}, onDone() {},
    initialSent: { email_hint: 'o•••@example.com', expires_in: 900 },
    initialChecked: { ok: true, checked: false, expires_in: null },
  })
  assert.match(unchecked, /Now choose a new vault password/)
  assert.doesNotMatch(unchecked, /Code accepted/)
})

test('the Keys page shows the Email reset row with Turn on or Turn off', () => {
  const page = recovery => render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, recovery)
  const on = page(ON)
  assert.match(on, /Email reset is on/)
  assert.match(on, /A code sent to o•••@example\.com sets a new one/)
  assert.match(on, />Turn off</)
  assert.match(page(OFF), />Turn on</)
  const selfHosted = page(SELF_HOSTED)
  assert.match(selfHosted, /Email reset is available on Möbius deployments managed by mobius\.you\./)
  assert.doesNotMatch(selfHosted, />Turn on<|>Turn off</)
  const noPassword = render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, OFF,
    { ...LOCK, password_set: false, recovery: false })
  assert.doesNotMatch(noPassword, /Email reset/, 'offered with the first password instead')
})

test('turning email reset on or off asks for the vault password', () => {
  const on = render(EmailResetRow, { recovery: OFF, initialOpen: 'on' })
  assert.match(on, /Vault password/)
  assert.match(on, /Turn on email reset/)
  const off = render(EmailResetRow, { recovery: ON, initialOpen: 'off' })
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
  assert.equal(recoveryHint(SELF_HOSTED), MANAGED_ONLY)
  assert.equal(MANAGED_ONLY, 'Email reset is available on Möbius deployments managed by mobius.you.')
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
  assert.deepEqual(recoveryActions(OUTAGE), ['off'])
  assert.deepEqual(recoveryActions(ON), ['off'])
  assert.deepEqual(recoveryActions(OFF), ['on'])
  assert.deepEqual(recoveryActions(null), [])
  const off = render(EmailResetRow, { recovery: OUTAGE, initialOpen: 'off' })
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
  const noReset = passwordForm({ initialMode: 'replace' }, SELF_HOSTED)
  assert.doesNotMatch(noReset, /Email reset is turned off|Reset it by email/, 'nothing to lose, nothing offered')
  assert.match(noReset, /locked keys can’t be opened again/)
})

test('a self-hosted Möbius offers no Turn on, but Turn off for a vault that keeps a split', () => {
  assert.deepEqual(recoveryActions(SELF_HOSTED), [])
  const stray = { ...SELF_HOSTED, configured: true }
  assert.deepEqual(recoveryActions(stray), ['off'])
  const page = render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, stray)
  assert.match(page, /Email reset is set up here/)
  assert.match(page, /managed by mobius\.you\. Turning it off works here regardless/)
  assert.match(page, />Turn off</)
  assert.doesNotMatch(page, />Turn on</)
  // The first password offers no email reset either.
  const first = passwordForm({ initialMode: 'set', lock: { ...LOCK, password_set: false, recovery: false } }, SELF_HOSTED)
  assert.doesNotMatch(first, /Reset it by email if I forget it/)
})

test('an email reset set up here but not confirmed by the account offers Turn on and Turn off', () => {
  assert.deepEqual(recoveryActions(UNCONFIRMED), ['on', 'off'])
  const row = recoveryRow(UNCONFIRMED)
  assert.equal(row.title, 'Email reset isn’t confirmed')
  assert.match(row.sub, /hasn’t confirmed it holds the matching half/)
  assert.doesNotMatch(row.sub, /doesn’t hold its half/, 'the account may hold it: unconfirmed, not absent')
  assert.match(recoveryHint(UNCONFIRMED), /isn’t confirmed/)
  const page = render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, UNCONFIRMED)
  assert.match(page, />Turn on</)
  assert.match(page, />Turn off</)
})

test('the email reset form keeps the action the owner chose when the status changes', () => {
  // Opened as Turn off during an outage; the account answers again with the
  // setup unconfirmed, where Turn on comes first: the form still turns off.
  const off = render(EmailResetRow, { recovery: UNCONFIRMED, initialOpen: 'off' })
  assert.match(off, />Turn off email reset</)
  assert.doesNotMatch(off, /Turn on email reset/)
  assert.match(off, /a forgotten password can’t be reset/)
  // Opened as Turn on; a refresh then says it is on, which offers only Turn off.
  const on = render(EmailResetRow, { recovery: ON, initialOpen: 'on' })
  assert.match(on, />Turn on email reset</)
  assert.doesNotMatch(on, /Turn off email reset/)
  // While a form is open, the row offers no other action to switch to.
  assert.doesNotMatch(on, />Turn off</)
})
