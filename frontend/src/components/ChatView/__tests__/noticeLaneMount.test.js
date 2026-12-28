// Quiet notices in Chromium: their text, and what they open, starts where the
// activity rows beside them do, and keyboard focus draws the accent ring.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'noticeLane.fixture.jsx', 'the mounted notice lane test')

for (const width of [390, 1280]) {
  test(`notice lines and their details line up with activity rows at ${width}px`, { skip: shell.skip }, async () => {
    const context = await shell.browser.newContext({ viewport: { width, height: 900 } })
    try {
      const page = await context.newPage()
      await page.goto(`${shell.origin}/shell/`)
      await page.locator('.chat__marker-header').first().waitFor()
      for (const header of await page.locator('button.chat__marker-header').all()) await header.click()
      const places = await page.locator('section').evaluateAll(sections => sections.map(section => {
        const left = selector => [...section.querySelectorAll(selector)].map(node => {
          const range = document.createRange()
          range.selectNodeContents(node)
          return range.getBoundingClientRect().left
        })
        return {
          place: section.dataset.place,
          activity: left('.chat__activity-label')[0],
          notices: left('.chat__marker-title, .chat__wait-history .chat__goal-history-kicker, .chat__recovery-events li span, .chat__marker-body .md-paragraph'),
        }
      }))
      assert.deepEqual(places.map(place => place.place), ['chat', 'embed', 'project', 'preview'])
      for (const { place, activity, notices } of places) {
        assert.equal(notices.length, 6, place)
        for (const left of notices) assert.ok(Math.abs(left - activity) <= 1, `${place}: ${left} beside ${activity}`)
      }
    } finally { await context.close() }
  })
}

test('keyboard focus draws the accent ring on the line; a mouse press does not', { skip: shell.skip }, async () => {
  const context = await shell.browser.newContext({ viewport: { width: 390, height: 900 } })
  try {
    const page = await context.newPage()
    await page.goto(`${shell.origin}/shell/`)
    const header = page.locator('button.chat__marker-header').first()
    const outline = () => header.evaluate(node => getComputedStyle(node).outlineStyle)
    await header.click()
    assert.equal(await outline(), 'none')
    await page.locator('.chat__activity-header').first().focus()
    for (let i = 0; i < 6 && !await header.evaluate(node => node === document.activeElement); i += 1) await page.keyboard.press('Tab')
    assert.ok(await header.evaluate(node => node === document.activeElement), 'Tab reaches the line')
    assert.equal(await outline(), 'solid')
  } finally { await context.close() }
})
