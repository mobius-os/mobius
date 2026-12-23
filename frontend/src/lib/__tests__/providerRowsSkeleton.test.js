/* While providers load, Settings shows placeholder rows of the loaded rows'
   size. They announce the wait as text, and reserve a usage bar only where the
   loaded row will have one. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { ProviderRowsSkeleton } = await vite.ssrLoadModule('/src/components/SettingsView/SettingsView.jsx')
after(() => vite.close())

const render = props => renderToStaticMarkup(createElement(ProviderRowsSkeleton, props))
const bars = html => (html.match(/settings-meter--pending/g) || []).length

test('the placeholder announces "Loading providers…" as visually hidden text', () => {
  const html = render({ providers: ['claude', 'gemini'] })
  assert.match(html, /<span class="settings-sr-only" role="status">Loading providers…<\/span>/)
  // The first row is the list's first child, which draws the card's rounded top.
  assert.match(html, /<div class="settings-list settings-bg-list" aria-hidden="true"><div class="settings-bg-row /)
})

test('before connections are known, providers with usage readings keep a bar in place', () => {
  assert.equal(bars(render({ providers: ['claude', 'codex', 'gemini'] })), 2)
})

test('a provider known to be unconnected gets no usage bar', () => {
  const html = render({ providers: ['claude', 'codex', 'gemini'], connected: new Set(['claude']) })
  assert.equal(bars(html), 1)
})
