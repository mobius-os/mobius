import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  shouldDismissComposerKeyboardOnSubmit,
} from '../composerKeyboardPolicy.js'

test('mobile Send keeps the composer focused unless it is an explicit steer', () => {
  assert.equal(shouldDismissComposerKeyboardOnSubmit({ isTouchPrimary: true }), false)
  assert.equal(shouldDismissComposerKeyboardOnSubmit({
    isTouchPrimary: true,
    directSteer: true,
  }), true)
})

test('desktop submits retain composer focus', () => {
  assert.equal(shouldDismissComposerKeyboardOnSubmit({
    isTouchPrimary: false,
  }), false)
  assert.equal(shouldDismissComposerKeyboardOnSubmit({
    isTouchPrimary: false,
    directSteer: true,
  }), false)
})
