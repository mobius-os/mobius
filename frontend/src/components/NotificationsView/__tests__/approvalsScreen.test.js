// Mounted contract for approving across chats: Notifications says how many
// approvals wait, one screen lists them by chat, a tick or Select all picks
// them, and one press sends each chat its own answers. The real App runs in
// Chromium against ownerBlockQuiet.fixture.jsx (`?elsewhere=1`).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from '../../ChatView/__tests__/ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockQuiet.fixture.jsx', 'the mounted approvals screen test')
const { skip } = shell
const DARK = `:root { color-scheme: dark; --bg: #000; --surface: #171717; --surface-2: #212121; --border: #2a2a2a;
  --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --accent-dim: rgba(139, 108, 247, .14);
  --green-text: #10b981; --danger-text: #f87171; }
  body { background: var(--bg); }`

const press = (mobile, target) => (mobile ? target.tap() : target.click())

// The app with its Notifications panel open on the approvals line.
async function withLine({ viewport, mobile }, run) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 2, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=quiet&elsewhere=1`)
    await page.waitForSelector('.owner-requests', { timeout: 60000 })
    await page.addStyleTag({ url: '/src/index.css?direct' })
    await page.addStyleTag({ url: '/vendor/fonts/mobius-fonts.css' })
    await page.addStyleTag({ content: DARK })
    await page.evaluate(() => document.fonts?.ready)
    await page.waitForFunction(() => window.approvalsRead)
    // Whether the approvals line is above the notifications, in every frame from the panel's opening.
    await page.evaluate(() => {
      window.lineSeen = new Set()
      const watch = () => {
        if (document.querySelector('.notifications__list')) window.lineSeen.add(!!document.querySelector('.approvals-line'))
        requestAnimationFrame(watch)
      }
      watch()
    })
    await press(mobile, page.getByRole('button', { name: /notifications/i }).first())
    const line = page.locator('.approvals-line')
    await line.waitFor({ timeout: 20000 })
    await run(page, line)
  } finally { await context.close() }
}

for (const [device, viewport, mobile] of [['phone', { width: 426, height: 860 }, true], ['desktop', { width: 1920, height: 1042 }, false]]) {
  test(`approvals from every chat are ticked and approved together (${device})`, { skip }, async () => {
    await withLine({ viewport, mobile }, async (page, line) => {
      assert.match(await line.innerText(), /4 approvals waiting\s+In 3 chats/)
      await settled(page)
      assert.deepEqual(await page.evaluate(() => [...window.lineSeen]), [true], 'the line never comes late and pushes the notifications down')
      await shot(page, `approvals-line-${device}.png`)
      await press(mobile, line)

      const panel = page.locator('#notification-preview')
      const box = panel.getByRole('checkbox')
      assert.equal(await box.count(), 4)
      assert.deepEqual(await panel.getByRole('heading', { level: 3 }).allInnerTexts(),
        ['Spring release notes', 'Garden planner: watering reminders that follow the weather', 'Site clean-up'])
      const fits = await panel.evaluate(node => {
        const { left, right, bottom } = node.getBoundingClientRect()
        const content = node.querySelector('.notifications__content')
        return left >= 0 && right <= innerWidth && bottom <= innerHeight && content.scrollWidth <= content.clientWidth
      })
      assert.ok(fits, 'the screen stays inside the window')
      assert.ok(await panel.evaluate(node => node.getBoundingClientRect().height > innerHeight * .6), 'and uses its height')
      assert.equal(await panel.getByRole('button', { name: 'Approve', exact: true }).isDisabled(), true)
      await settled(page)
      await shot(page, `approvals-screen-${device}.png`)

      await press(mobile, panel.getByRole('button', { name: 'Select all' }))
      await press(mobile, box.nth(1))
      await panel.getByRole('button', { name: 'Approve 3 of 4' }).waitFor()
      await shot(page, `approvals-screen-${device}-ticked.png`)

      // The garden chat reworded its request meanwhile: it keeps its row and
      // says so, and the other chats' approvals go through.
      await page.evaluate(() => { window.refuse = 'garden' })
      await press(mobile, panel.getByRole('button', { name: 'Approve 3 of 4' }))
      await panel.getByText('Approved 2').waitFor()
      const sent = await page.evaluate(() => window.elsewhereSent)
      assert.deepEqual(sent.map(({ chat, answers }) => [chat, answers]).sort(), [
        ['garden', [{ request_id: 'r-e3', revision: 1, selected: ['0'] }]],
        ['site', [{ request_id: 'r-close', revision: 1, selected: ['0'] }]],
        ['spring', [{ request_id: 'r-e1', revision: 1, selected: ['0'] }]],
      ])
      assert.equal(new Set(sent.map(item => item.cid)).size, 3, 'each chat gets a submission of its own')
      assert.match(await panel.getByRole('alert').innerText(), /changed while you were answering/)
      // What was sent stays in its place, greyed.
      assert.deepEqual(await panel.locator('[data-request-id]').evaluateAll(rows => rows.map(row => [row.dataset.requestId, row.dataset.state])),
        [['r-e1', 'sent'], ['r-e2', 'offered'], ['r-e3', 'changed'], ['r-close', 'sent']])
      await settled(page)
      await shot(page, `approvals-screen-${device}-partly.png`)

      await press(mobile, box.nth(2))
      await press(mobile, panel.getByRole('button', { name: 'Select all' }))
      await press(mobile, panel.getByRole('button', { name: 'Approve all 2' }))
      await panel.locator('[data-request-id="r-e3"][data-state="sent"]').waitFor()
      await press(mobile, panel.getByRole('button', { name: 'Back to notifications' }))
      assert.equal(await line.count(), 0)
    })
  })

  test(`sending approvals moves and resizes nothing on the screen (${device})`, { skip }, async () => {
    await withLine({ viewport, mobile }, async (page, line) => {
      await press(mobile, line)
      const panel = page.locator('#notification-preview')
      const states = () => panel.locator('[data-request-id]').evaluateAll(rows => rows.map(row => row.dataset.state))
      await press(mobile, panel.getByRole('button', { name: 'Select all' }))
      await press(mobile, panel.getByRole('checkbox').nth(2))
      await settled(page)
      // Every row's place and size, and the panel's own, in every frame from here.
      await page.evaluate(() => {
        window.shapes = new Set()
        const watch = () => {
          const node = document.querySelector('#notification-preview')
          const box = part => { const { left, top, width, height } = part.getBoundingClientRect(); return [left, top, width, height].map(Math.round).join() }
          window.shapes.add(JSON.stringify([box(node), box(node.querySelector('.approvals__foot')), ...[...node.querySelectorAll('[data-request-id], .approvals__chat-name, .owner-requests__check-head')].map(box)]))
          if (window.shapes) requestAnimationFrame(watch)
        }
        watch()
      })
      // One chat's only request, part of another's, and a third left alone; then the rest.
      await press(mobile, panel.getByRole('button', { name: 'Approve 3 of 4' }))
      await panel.getByText('Approved 3').waitFor()
      assert.deepEqual(await states(), ['sent', 'sent', 'offered', 'sent'])
      await settled(page)
      await shot(page, `approvals-screen-${device}-sent.png`)
      await press(mobile, panel.getByRole('checkbox').nth(2))
      await press(mobile, panel.getByRole('button', { name: 'Approve', exact: true }))
      await panel.getByRole('button', { name: 'Sent' }).waitFor()
      assert.deepEqual(await states(), ['sent', 'sent', 'sent', 'sent'])
      await settled(page)
      assert.equal(await page.evaluate(() => window.shapes.size), 1, JSON.stringify(await page.evaluate(() => [...window.shapes])))
    })
  })
}
