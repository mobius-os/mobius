/** The Recents preference (in Customization) has one named switch and a native full-row label. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: GroupRecentsRow } = await vite.ssrLoadModule('/src/components/SettingsView/SidebarSettings.jsx')
after(() => vite.close())

test('Recents row labels its switch so its title, description and empty space activate the same control', () => {
  const html = renderToStaticMarkup(createElement(GroupRecentsRow))
  assert.match(html, /<label[^>]*class="settings-item settings-item--toggle customize__row customize__row--toggle"[^>]*for="settings-group-recents"/)
  assert.match(html, /<button[^>]*id="settings-group-recents"/)
  assert.match(html, /<button[^>]*aria-labelledby="settings-group-recents-title"/)
  assert.match(html, /id="settings-group-recents-title">Group recents by date</)
  assert.equal((html.match(/role="switch"/g) || []).length, 1)
  assert.match(html, /aria-checked="true"/)
})
