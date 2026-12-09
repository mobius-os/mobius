/** KaTeX's stylesheet arrives with the first math, once, and never blocks rendering forever. */
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { KATEX_STYLESHEET, loadKatexStylesheet } from '../markdown/math.js'

function fakeDocument() {
  const links = []
  const head = {
    querySelector: selector => (selector.includes('data-katex-stylesheet')
      ? links.find(link => link.attributes['data-katex-stylesheet'] !== undefined) ?? null
      : null),
    append: link => links.push(link),
  }
  return {
    links,
    head,
    createElement: () => {
      const listeners = {}
      return {
        attributes: {},
        setAttribute(name, value) { this.attributes[name] = value },
        addEventListener: (type, listener) => { listeners[type] = listener },
        fire: type => listeners[type]?.(),
      }
    },
  }
}

test('the first math adds the KaTeX stylesheet once and waits for it to load', async () => {
  const doc = fakeDocument()
  let loaded = false
  const first = loadKatexStylesheet(doc).then(() => { loaded = true })
  const second = loadKatexStylesheet(doc)
  assert.equal(doc.links.length, 1)
  assert.equal(doc.links[0].rel, 'stylesheet')
  assert.equal(doc.links[0].href, KATEX_STYLESHEET)
  await Promise.resolve()
  assert.equal(loaded, false, 'math waits for its styles')
  doc.links[0].fire('load')
  await Promise.all([first, second])
  assert.equal(loaded, true)
})

test('a stylesheet that fails to load still lets math render', async () => {
  const doc = fakeDocument()
  const ready = loadKatexStylesheet(doc)
  doc.links[0].fire('error')
  await ready
})

test('rendering without a document skips the stylesheet', async () => {
  await loadKatexStylesheet(null)
})
