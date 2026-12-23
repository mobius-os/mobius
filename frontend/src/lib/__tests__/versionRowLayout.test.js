// The Version row as Chromium lays it out: the changes icon is a square beside
// the Latest or Stable switch, on one line at every Settings width, inside a
// 44px touch target. The row is the real component, server-rendered, under the
// real stylesheets in a `settings` container.
import { after, before, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { findChromium } from './chromium.mjs'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const STYLES = [
  'index.css',
  'components/ui/Button.css',
  'components/SettingsView/settingsButtons.css',
  'components/SettingsView/SettingsPage.css',
  'components/SettingsView/PlatformUpdates.css',
  'components/SettingsView/VersionRows.css',
]
const { skip, launch } = await findChromium('the Version row layout test')
let browser, page, css, row

const sha = 'a'.repeat(40)
const view = {
  channel: 'main', stable_available: true, waiting: null, stable_release: null, saved: 1,
  running: { sha, committed_at: null, version: null, behind: 4 },
  local: { head_sha: 'b'.repeat(40), comparison_sha: sha, tree_sha: 'c'.repeat(40), commits: 3, uncommitted: true, files: 6, insertions: 9, deletions: 2 },
}

before(async () => {
  if (skip) return
  const vite = await createSsrRenderServer()
  try {
    const sheets = await Promise.all(STYLES.map(file => vite.ssrLoadModule(`/src/${file}?inline`)))
    css = sheets.map(sheet => sheet.default).join('\n')
    const { VersionRowsView } = await vite.ssrLoadModule('/src/components/SettingsView/VersionRows.jsx')
    row = renderToStaticMarkup(createElement(VersionRowsView, { view, choose: async () => true }))
  } finally {
    await vite.close()
  }
  browser = await launch()
  page = await browser.newPage()
})

after(async () => { await browser?.close() })

async function layout(width) {
  await page.setViewportSize({ width: 1200, height: 900 })
  await page.setContent(`<!doctype html><html data-theme="dark"><head><style>${css}</style></head><body>
    <div style="container: settings / inline-size; width: ${width}px">
      <div class="settings-list settings-list--compact platform-updates">${row}</div>
    </div></body></html>`)
  return page.evaluate(() => {
    const box = node => { const { width, height, left, right, top } = node.getBoundingClientRect(); return { width, height, left, right, middle: top + height / 2 } }
    return {
      name: document.querySelector('.version-row__view').getAttribute('aria-label'),
      row: box(document.querySelector('.settings-item')),
      title: box(document.querySelector('.settings-item__title')),
      button: box(document.querySelector('.version-row__view')),
      icon: box(document.querySelector('.version-row__view svg')),
      channel: box(document.querySelector('.release-channel')),
    }
  })
}

for (const width of [720, 390, 320, 280]) {
  test(`at ${width}px the changes icon is a square on one line with the switch`, { skip }, async () => {
    const at = await layout(width)
    assert.equal(at.name, 'View changes')
    assert.ok(at.icon.width >= 14 && at.icon.width <= 20, `icon width ${at.icon.width}`)
    assert.ok(at.button.width >= 32 && at.button.width <= 36, `button width ${at.button.width}`)
    assert.ok(Math.abs(at.button.middle - at.channel.middle) <= 1, 'the icon and the switch share a line')
    assert.ok(at.title.right <= at.button.left && at.button.right < at.channel.left, 'nothing overlaps')
    assert.ok(at.channel.right <= at.row.right, 'the switch stays inside the row')
  })
}
