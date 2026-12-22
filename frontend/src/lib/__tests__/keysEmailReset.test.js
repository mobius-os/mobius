// A forgotten vault password is reset with a code mobius.you emails. Email
// reset is always on where this Möbius can keep it: the vault password sets
// it up, there is no Turn off, and the Keys gate always offers "Forgot your
// password?", saying why when no code can be sent. For now only deployments
// mobius.you manages can keep it.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import {
  EmailResetRow, ForgotPassword, KeysGate, KeysPage, NoEmailReset, VaultPassword, closeKeysPages,
} from '../../components/SettingsView/KeysSection.jsx'
import { KEYS_QUERY, RECOVERY_QUERY } from '../../components/SettingsView/keysQueries.js'
import {
  MANAGED_ONLY, forgotWithoutReset, offersSetUp, recoveryHint, recoveryRow, resetCodeDigits, resetCodeError,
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

test('the Keys gate always offers Forgot your password?', () => {
  for (const recovery of [ON, OFF, UNCONFIRMED, OUTAGE, SELF_HOSTED, null]) {
    const shown = gate(recovery)
    assert.match(shown, /Forgot your password\?/, JSON.stringify(recovery))
    assert.doesNotMatch(shown, /SECRET LIST/)
    assert.doesNotMatch(shown, /Turn it on/, 'nothing points at a switch behind the gate')
  }
})

test('Forgot your password? says why when no code can be sent', () => {
  const notYet = render(NoEmailReset, { recovery: OFF, onBack() {}, onRetry() {} })
  assert.match(notYet, /Email reset isn’t set up on this vault yet/)
  assert.match(notYet, /sets itself up the next time you open Keys with your vault password/)
  assert.match(notYet, /locked keys stay locked/)
  assert.doesNotMatch(notYet, /Try again/)
  assert.match(notYet, />Back</)
  const selfHosted = render(NoEmailReset, { recovery: SELF_HOSTED, onBack() {}, onRetry() {} })
  assert.match(selfHosted, /Email reset is available on Möbius deployments managed by mobius\.you\./)
  const outage = render(NoEmailReset, { recovery: OUTAGE, onBack() {}, onRetry() {} })
  assert.match(outage, /can’t be reached right now, so no code can be sent/)
  assert.match(outage, />Try again</)
  assert.equal(forgotWithoutReset(null).retry, true, 'an answer not in yet is asked for again')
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
  assert.match(done, /It sets itself up the next time you open Keys with your password/)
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

test('the Keys page shows the Email reset row, with no Turn off', () => {
  const page = recovery => render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, recovery)
  const on = page(ON)
  assert.match(on, /Email reset is on/)
  assert.match(on, /A code sent to o•••@example\.com sets a new one/)
  assert.doesNotMatch(on, /Turn off|Set up now/)
  const off = page(OFF)
  assert.match(off, /Email reset isn’t set up yet/)
  assert.match(off, />Set up now</)
  assert.doesNotMatch(off, /Turn off|Turn on/)
  const selfHosted = page(SELF_HOSTED)
  assert.match(selfHosted, /Email reset is available on Möbius deployments managed by mobius\.you\./)
  assert.doesNotMatch(selfHosted, /Set up now|Turn off/)
  const noPassword = render(KeysPage, { onOpenKey() {}, onAddKey() {}, onOpenChat() {} }, OFF,
    { ...LOCK, password_set: false, recovery: false })
  assert.doesNotMatch(noPassword, /Email reset/, 'the first password sets it up')
})

test('setting email reset up now asks for the vault password', () => {
  const open = render(EmailResetRow, { recovery: OFF, initialOpen: true })
  assert.match(open, /Vault password/)
  assert.match(open, />Set up email reset</)
  assert.doesNotMatch(open, />Set up now</, 'no second action while the form is open')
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
  assert.match(recoveryHint(OFF), /sets itself up/)
  assert.equal(MANAGED_ONLY, 'Email reset is available on Möbius deployments managed by mobius.you.')
  assert.equal(recoveryRow(ON).title, 'Email reset is on')
  assert.equal(recoveryRow(OFF).title, 'Email reset isn’t set up yet')
  assert.match(recoveryRow(UNCONFIRMED).sub, /hasn’t confirmed it holds its half yet/)
  assert.equal(recoveryRow(OUTAGE).title, 'Email reset is set up here')
  assert.match(recoveryRow(OUTAGE).sub, /can’t be reached to check it/)
})

test('Set up now is offered only while this Möbius can keep a share and email reset is not on', () => {
  assert.equal(offersSetUp(OFF), true)
  assert.equal(offersSetUp(UNCONFIRMED), true)
  for (const recovery of [ON, OUTAGE, SELF_HOSTED, { ...SELF_HOSTED, configured: true }, null]) {
    assert.equal(offersSetUp(recovery), false, JSON.stringify(recovery))
  }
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

test('replacing the lock or setting the first password offers no email reset switch', () => {
  const replace = passwordForm({ initialMode: 'replace' })
  assert.doesNotMatch(replace, /Current password/)
  assert.match(replace, /A new lock replaces this one, without your current password/)
  assert.match(replace, />Replace the lock</)
  assert.match(replace, /I know the current password/)
  assert.match(replace, /If you forget it, a code emailed to you sets a new one/)
  assert.doesNotMatch(replace, /Reset it by email if I forget it|Email reset is turned off/)
  const first = passwordForm({ initialMode: 'set', lock: { ...LOCK, password_set: false, recovery: false } }, OFF)
  assert.doesNotMatch(first, /Reset it by email if I forget it/)
  assert.match(first, /If you forget it, a code emailed to you sets a new one/)
  const noReset = passwordForm({ initialMode: 'replace' }, SELF_HOSTED)
  assert.match(noReset, /locked keys can’t be opened again/)
})
