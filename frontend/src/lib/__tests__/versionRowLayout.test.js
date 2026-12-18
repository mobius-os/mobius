// The Version row as Chromium lays it out: View changes reads as text while
// Settings has room, and becomes its code icon alone beside Change on a narrow
// Settings, keeping "View changes" as its name. The row is the real component,
// server-rendered, under the real stylesheets in a `settings` container.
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
      <div class="settings-list platform-updates">${row}</div>
    </div></body></html>`)
  return page.evaluate(() => {
    const box = node => { const rect = node.getBoundingClientRect(); return { width: rect.width, height: rect.height, top: rect.top } }
    const button = document.querySelector('.version-row__view')
    const change = document.querySelector('.release-channel__open')
    const icon = button.querySelector('svg')
    const label = button.querySelector('.version-row__view-label')
    return {
      name: button.getAttribute('aria-label'),
      button: box(button), change: box(change), changeText: change.textContent,
      icon: { display: getComputedStyle(icon).display, ...box(icon) },
      label: { display: getComputedStyle(label).display, ...box(label), text: label.textContent },
    }
  })
}

test('with room, View changes is text and shows no icon', { skip }, async () => {
  const wide = await layout(720)
  assert.equal(wide.icon.display, 'none')
  assert.ok(wide.label.width > 40, `label width ${wide.label.width}`)
  assert.ok(wide.button.width >= 130, `button width ${wide.button.width}`)
  // Both actions share one line beside the text.
  assert.equal(wide.button.top, wide.change.top)
})

for (const width of [520, 390, 320]) {
  test(`at ${width}px View changes is its icon alone, named View changes, beside Change`, { skip }, async () => {
    const narrow = await layout(width)
    assert.equal(narrow.name, 'View changes')
    assert.equal(narrow.label.text, 'View changes')
    assert.notEqual(narrow.icon.display, 'none')
    assert.ok(narrow.icon.width >= 14 && narrow.icon.width <= 20, `icon width ${narrow.icon.width}`)
    // The text is hidden from sight, not from the accessibility tree.
    assert.notEqual(narrow.label.display, 'none')
    assert.ok(narrow.label.width <= 1, `label width ${narrow.label.width}`)
    // A square icon button, never stretched by the list's or the phone's widths.
    assert.ok(narrow.button.width >= 40 && narrow.button.width <= 48, `button width ${narrow.button.width}`)
    assert.equal(narrow.changeText, 'Change')
    assert.equal(narrow.button.top, narrow.change.top)
  })
}
