import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import { IconStripToggle } from '../IconStrip.jsx'

const render = props => renderToStaticMarkup(createElement(IconStripToggle, props))

test('Show all names what it reveals when the strip says what it holds', () => {
  const html = render({ expanded: false, controls: 'drawer-installed-apps', itemsLabel: 'installed apps' })
  assert.match(html, /aria-expanded="false"/)
  assert.match(html, /aria-controls="drawer-installed-apps"/)
  assert.match(html, /aria-label="Show all installed apps"/)
  assert.match(html, />Show all</)
})

test('Show less keeps its visible text as the name, and an unlabelled strip adds none', () => {
  const expanded = render({ expanded: true, controls: 'row', itemsLabel: 'artifacts' })
  assert.match(expanded, />Show less</)
  assert.doesNotMatch(expanded, /aria-label=/)
  assert.doesNotMatch(render({ expanded: false }), /aria-label=/)
})
