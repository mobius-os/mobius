import assert from 'node:assert/strict'
import test from 'node:test'

import { customizationPrefs, onCustomizationPrefsChange, syncCustomizationPrefs } from '../customizationPrefs.js'
import { markWhatsNewSeen, unseenWhatsNew, WHATS_NEW } from '../whatsNew.js'

function memoryStore() {
  const data = new Map()
  return { getItem: (k) => data.get(k) ?? null, setItem: (k, v) => data.set(k, String(v)) }
}

function fakeDocument(vars) {
  const attrs = new Map()
  const root = {
    vars,
    setAttribute: (name, value) => attrs.set(name, value),
    removeAttribute: (name) => attrs.delete(name),
  }
  return { doc: { documentElement: root }, attrs }
}

test("What's new announces each entry until it is seen, once per id", () => {
  const store = memoryStore()
  assert.deepEqual(unseenWhatsNew(store).map((e) => e.id), WHATS_NEW.map((e) => e.id))
  markWhatsNewSeen(WHATS_NEW[0].id, store)
  markWhatsNewSeen(WHATS_NEW[0].id, store)
  assert.equal(unseenWhatsNew(store).some((e) => e.id === WHATS_NEW[0].id), false)
  assert.equal(new Set(WHATS_NEW.map((e) => e.id)).size, WHATS_NEW.length, 'ids never repeat')
  const broken = { getItem: () => '{not json', setItem: () => { throw new Error('quota') } }
  assert.equal(unseenWhatsNew(broken).length, WHATS_NEW.length)
  assert.doesNotThrow(() => markWhatsNewSeen('x', broken))
})

test('sidebar and density choices come from the painted theme and reach <html> and listeners', (t) => {
  const original = globalThis.getComputedStyle
  globalThis.getComputedStyle = (el) => ({ getPropertyValue: (name) => el.vars[name] ?? '' })
  t.after(() => { globalThis.getComputedStyle = original })
  let changes = 0
  const off = onCustomizationPrefsChange(() => { changes += 1 })
  t.after(off)

  const chosen = fakeDocument({ '--m-pref-sidebar': ' auto', '--m-pref-density': 'compact' })
  assert.deepEqual(syncCustomizationPrefs(chosen.doc), { sidebar: 'auto', density: 'compact' })
  assert.equal(chosen.attrs.get('data-m-sidebar'), 'auto')
  assert.equal(chosen.attrs.get('data-m-density'), 'compact')
  assert.equal(changes, 1)
  syncCustomizationPrefs(chosen.doc)
  assert.equal(changes, 1, 'the same choice does not notify again')

  // Unknown values and defaults fall back to the default and clear the attribute.
  const reset = fakeDocument({ '--m-pref-sidebar': 'floating' })
  reset.attrs.set('data-m-sidebar', 'auto')
  assert.deepEqual(syncCustomizationPrefs(reset.doc), { sidebar: 'shown', density: 'comfortable' })
  assert.equal(reset.attrs.has('data-m-sidebar'), false)
  assert.deepEqual(customizationPrefs(), { sidebar: 'shown', density: 'comfortable' })
  assert.equal(changes, 2)
})
