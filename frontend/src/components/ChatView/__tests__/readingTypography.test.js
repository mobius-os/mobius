import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const read = (path) => readFileSync(new URL(path, import.meta.url), 'utf8')
const chat = read('../ChatView.css')
const drawer = read('../../Drawer/Drawer.css')
const root = read('../../../index.css')

test('desktop reading type does not widen the transcript or change phone and embedded chat', () => {
  const desktop = chat.match(/\/\* Keep desktop drafting[\s\S]*?@media \(min-width: 1024px\) \{[\s\S]*?\n\}/)?.[0]
  assert.ok(desktop)
  assert.match(desktop, /\.chat:not\(\.chat-embed \*\) :is\(\.chat__text--assistant, \.chat__text--user, \.chat__input\)/)
  assert.match(desktop, /font-weight: 400/)
  assert.doesNotMatch(desktop, /max-width/)
  assert.match(chat, /\.chat__list \{[^}]*max-width: 768px/)
})

test('dark desktop uses native text smoothing while the phone retains its base setting', () => {
  assert.match(root, /body \{[^}]*-webkit-font-smoothing: antialiased/)
  assert.match(root, /@media \(min-width: 1024px\) \{\s*:root\[data-theme="dark"\] body \{\s*-webkit-font-smoothing: auto;\s*-moz-osx-font-smoothing: auto/)
})

test('desktop drawer selection adds ink without changing label weight', () => {
  assert.match(drawer, /@media \(min-width: 1024px\) \{\s*\/\* Selection gains ink[^]*?\.drawer__item\.drawer__item--active \{ font-weight: 400; \}/)
  assert.match(drawer, /\.drawer__item--active \.drawer__item-text,[^]*?-webkit-text-stroke: 0\.38px currentColor/)
})
