/* Only the iPhone app hides credit purchases; the Android and desktop apps and browsers keep them. */
import test from 'node:test'
import assert from 'node:assert/strict'
import { canBuyCredits } from '../nativePurchases.js'

test('credits are for sale everywhere but in the iPhone app', () => {
  assert.equal(canBuyCredits(undefined), true)
  assert.equal(canBuyCredits({ signOut() {} }), true)
  assert.equal(canBuyCredits({ signOut() {}, openAiSharing() {} }), false)
})
