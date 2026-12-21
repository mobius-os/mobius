import test from 'node:test'
import assert from 'node:assert/strict'

import { redeemDesktopSignIn, DESKTOP_SIGN_IN_PASS } from '../desktopSignIn.js'


function windowWithPass(pass) {
  return { [DESKTOP_SIGN_IN_PASS]: pass }
}


test('redeems the desktop pass into a session and spends it once', async () => {
  const windowTarget = windowWithPass('one-use-pass')
  const saved = []
  let redeemed
  const result = await redeemDesktopSignIn({
    windowTarget,
    hasToken: () => false,
    redeem: async (pass) => {
      redeemed = pass
      return { ok: true, json: async () => ({ access_token: 'desktop-owner-session' }) }
    },
    saveToken: token => saved.push(token),
  })
  assert.equal(result, true)
  assert.equal(redeemed, 'one-use-pass')
  assert.deepEqual(saved, ['desktop-owner-session'])
  // The pass is dropped from the page whether or not it succeeded.
  assert.equal(DESKTOP_SIGN_IN_PASS in windowTarget, false)
})


test('does nothing when there is no pass', async () => {
  let calls = 0
  const result = await redeemDesktopSignIn({
    windowTarget: {},
    hasToken: () => false,
    redeem: async () => { calls += 1 },
  })
  assert.equal(result, false)
  assert.equal(calls, 0)
})


test('leaves an existing session untouched and never redeems', async () => {
  const windowTarget = windowWithPass('one-use-pass')
  let calls = 0
  const result = await redeemDesktopSignIn({
    windowTarget,
    hasToken: () => true,
    redeem: async () => { calls += 1 },
  })
  assert.equal(result, false)
  assert.equal(calls, 0)
})


test('drops the pass and reports failure when redemption is rejected', async () => {
  const windowTarget = windowWithPass('spent-pass')
  const result = await redeemDesktopSignIn({
    windowTarget,
    hasToken: () => false,
    redeem: async () => ({ ok: false, json: async () => ({}) }),
    saveToken: () => assert.fail('must not save a token on failure'),
  })
  assert.equal(result, false)
  assert.equal(DESKTOP_SIGN_IN_PASS in windowTarget, false)
})


test('a stalled request falls back to manual sign-in at the deadline', async () => {
  const windowTarget = windowWithPass('one-use-pass')
  let signal
  const result = await redeemDesktopSignIn({
    windowTarget,
    hasToken: () => false,
    redeem: (_pass, options) => {
      signal = options.signal
      return new Promise(() => {})
    },
    saveToken: () => assert.fail('must not save a token after the deadline'),
    timeoutMs: 10,
  })
  assert.equal(result, false)
  assert.equal(signal.aborted, true, 'the stalled request is released')
  assert.equal(DESKTOP_SIGN_IN_PASS in windowTarget, false)
})


test('a response body that never finishes is bounded by the same deadline', async () => {
  const result = await redeemDesktopSignIn({
    windowTarget: windowWithPass('one-use-pass'),
    hasToken: () => false,
    redeem: async () => ({ ok: true, json: () => new Promise(() => {}) }),
    saveToken: () => assert.fail('must not save a token after the deadline'),
    timeoutMs: 10,
  })
  assert.equal(result, false)
})


test('an answer that arrives after the deadline never saves a session', async () => {
  let answer
  const saved = []
  const result = await redeemDesktopSignIn({
    windowTarget: windowWithPass('one-use-pass'),
    hasToken: () => false,
    redeem: () => new Promise((resolve) => { answer = resolve }),
    saveToken: token => saved.push(token),
    timeoutMs: 10,
  })
  assert.equal(result, false)
  // The owner is already on the sign-in screen; a late session must not
  // appear behind it.
  answer({ ok: true, json: async () => ({ access_token: 'late-session' }) })
  await new Promise(resolve => setTimeout(resolve, 20))
  assert.deepEqual(saved, [])
})
