// Unit tests for the workspace pane ratio clamp.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { clampRatio } from '../splitHelper.js'

test('clampRatio keeps ratio within usable band', () => {
  // 120px min content, 96px min chat, 600px total → lo=0.2, hi=0.84
  const lo = 120 / 600
  const hi = 1 - 96 / 600
  assert.ok(clampRatio(0.5, 600, 120, 96) === 0.5)
  assert.ok(clampRatio(0, 600, 120, 96) >= lo)
  assert.ok(clampRatio(1, 600, 120, 96) <= hi)
})

test('clampRatio returns 0.5 when pane minimums exceed total', () => {
  assert.equal(clampRatio(0.3, 100, 80, 80), 0.5)
})

test('clampRatio with zero total returns ratio unchanged', () => {
  assert.equal(clampRatio(0.7, 0, 120, 96), 0.7)
})
