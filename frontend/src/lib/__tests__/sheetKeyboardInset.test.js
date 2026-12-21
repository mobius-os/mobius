import test from 'node:test'
import assert from 'node:assert/strict'
import { sheetKeyboardInset, isEditingField } from '../../components/SettingsView/sheetKeyboardInset.js'

test('a viewport/innerHeight mismatch without a focused field never lifts the sheet', () => {
  assert.equal(sheetKeyboardInset({ layoutHeight: 878, viewportHeight: 844, viewportTop: 0, editing: false }), 0)
})
test('keyboard inset is the hidden bottom strip while editing', () => {
  assert.equal(sheetKeyboardInset({ layoutHeight: 844, viewportHeight: 500, viewportTop: 0, editing: true }), 344)
  assert.equal(sheetKeyboardInset({ layoutHeight: 844, viewportHeight: 844, viewportTop: 10, editing: true }), 0)
})
test('only text-entry elements count as editing', () => {
  const el = selector => ({ matches: s => selector === 'input' && s.includes('input') })
  assert.equal(isEditingField(el('input')), true)
  assert.equal(isEditingField(null), false)
})
