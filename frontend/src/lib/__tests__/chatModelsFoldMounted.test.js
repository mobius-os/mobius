// A provider's folded chat models in Chromium, through the real ProviderPage,
// ChatModelsList and Settings stylesheets (chatModelsFold.fixture.jsx). The
// fold row opens in place: the rows it reveals appear under it, the row and the
// page do not move, focus stays on it, and a switch flipped in the revealed
// rows keeps its place.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from '../../components/ChatView/__tests__/ownerMountHarness.js'

const shell = await mountedShell(() => '../../SettingsView/__tests__/chatModelsFold.fixture.jsx', 'the folded chat models test')

const models = Array.from({ length: 12 }, (_, index) => ({ id: `claude-m${index + 1}`, label: `Claude M${index + 1}` }))
const hidden = models.slice(5).map((model) => model.id)

async function open(width, height = 900) {
  const context = await shell.browser.newContext({ viewport: { width, height }, deviceScaleFactor: 1 })
  const page = await context.newPage()
  page.on('pageerror', (error) => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${shell.origin}/shell/`)
  await page.waitForFunction(() => window.foldFixture, null, { timeout: 60000 })
  await page.evaluate(({ models, hidden }) => window.foldFixture.show({ models, hidden }), { models, hidden })
  await page.waitForSelector('.settings-item--fold')
  return { context, page }
}

const state = (page) => page.evaluate(() => {
  const fold = document.querySelector('.settings-item--fold')
  return {
    expanded: fold.getAttribute('aria-expanded'),
    label: fold.textContent,
    top: fold.getBoundingClientRect().top,
    height: fold.getBoundingClientRect().height,
    scroll: document.querySelector('.shell__settings-view').scrollTop,
    focused: document.activeElement === fold,
    titles: [...document.querySelectorAll('.settings-item__title')].map((node) => node.textContent),
    panelAfterFold: fold.nextElementSibling?.id === fold.getAttribute('aria-controls'),
  }
})

test('the fold row opens and closes in place without moving the row or the page', { skip: shell.skip }, async () => {
  const { context, page } = await open(1280, 700)
  try {
    // Put the fold row mid-screen, as when the owner scrolled down to it.
    await page.evaluate(() => {
      const fold = document.querySelector('.settings-item--fold')
      const view = document.querySelector('.shell__settings-view')
      view.scrollTop += fold.getBoundingClientRect().top - 300
    })
    const closed = await state(page)
    assert.equal(closed.expanded, 'false')
    assert.equal(closed.label, 'Show 7 older models')
    assert.ok(!closed.titles.includes('Claude M6'))
    await page.click('.settings-item--fold')
    const opened = await state(page)
    assert.equal(opened.expanded, 'true')
    assert.equal(opened.label, 'Show fewer')
    assert.ok(opened.panelAfterFold, 'the revealed rows open under the row')
    assert.deepEqual(opened.titles.filter((title) => title.startsWith('Claude')), models.map((model) => model.label))
    assert.equal(opened.top, closed.top)
    assert.equal(opened.scroll, closed.scroll)
    await page.click('.settings-item--fold')
    const again = await state(page)
    assert.equal(again.expanded, 'false')
    assert.equal(again.top, closed.top)
    assert.equal(again.scroll, closed.scroll)
  } finally {
    await context.close()
  }
})

test('the fold row works from the keyboard and keeps focus', { skip: shell.skip }, async () => {
  const { context, page } = await open(1280)
  try {
    await page.focus('.settings-item--fold')
    await page.keyboard.press('Enter')
    let now = await state(page)
    assert.equal(now.expanded, 'true')
    assert.ok(now.focused, 'focus stays on the fold row')
    // The next stop is the first revealed model's switch.
    await page.keyboard.press('Tab')
    assert.equal(await page.evaluate(() => document.activeElement.id), 'chat-model-claude-claude-m6')
    await page.keyboard.press('Shift+Tab')
    await page.keyboard.press('Space')
    now = await state(page)
    assert.equal(now.expanded, 'false')
    assert.ok(now.focused)
  } finally {
    await context.close()
  }
})

test('switching on a revealed model keeps it, and its focus, in place', { skip: shell.skip }, async () => {
  const { context, page } = await open(426, 860)
  try {
    const phone = await state(page)
    assert.ok(phone.height >= 44, `fold row is ${phone.height}px tall on a phone`)
    await page.click('.settings-item--fold')
    await page.focus('#chat-model-claude-claude-m8')
    await page.keyboard.press('Space')
    await page.waitForFunction(() => document.querySelector('#chat-model-claude-claude-m8').getAttribute('aria-checked') === 'true')
    const after = await page.evaluate(() => ({
      inPanel: !!document.querySelector('.settings-fold-panel #chat-model-claude-claude-m8'),
      focused: document.activeElement?.id,
    }))
    assert.deepEqual(after, { inPanel: true, focused: 'chat-model-claude-claude-m8' })
  } finally {
    await context.close()
  }
})
