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
// The screen's button is gone once it closes: the line has the focus, so what was sent is heard.
const lineHasFocus = page => page.evaluate(() => !!document.activeElement?.matches('.approvals-line'))

// The app with its Notifications panel open on the approvals line.
async function withLine({ viewport, mobile, query = '' }, run) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 2, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.goto(`${shell.origin}/shell/?chat=quiet&elsewhere=1${query}`)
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
      // Everything ticked went through: the screen closes itself, and the line says what was sent.
      await panel.getByRole('heading', { name: 'Notifications' }).waitFor()
      assert.match(await line.innerText(), /Approved 4\s+In 3 chats/)
      assert.ok(await lineHasFocus(page), 'focus is on the line')
      assert.equal(await panel.locator('[data-request-id]').count(), 0)
      await settled(page)
      await shot(page, `approvals-screen-${device}-done.png`)
    })
  })

  test(`approving some closes the screen with nothing moved first, and the rest wait on the line (${device})`, { skip }, async () => {
    await withLine({ viewport, mobile }, async (page, line) => {
      // By key, focus goes in with the screen and comes back out with it.
      const back = page.getByRole('button', { name: 'Back to notifications' })
      await line.focus()
      await page.keyboard.press('Enter')
      await back.waitFor()
      assert.ok(await back.evaluate(node => node === document.activeElement), 'Back has the focus')
      await page.keyboard.press('Enter')
      await back.waitFor({ state: 'detached' })
      assert.ok(await lineHasFocus(page), 'focus is back on the line')

      await press(mobile, line)
      const panel = page.locator('#notification-preview')
      await press(mobile, panel.getByRole('button', { name: 'Select all' }))
      await press(mobile, panel.getByRole('checkbox').nth(2))
      await settled(page)
      // Every row's place and size, and the panel's own, in every frame until the screen closes.
      await page.evaluate(() => {
        window.shapes = new Set()
        const watch = () => {
          const node = document.querySelector('#notification-preview')
          const foot = node?.querySelector('.approvals__foot')
          if (!foot) return
          if (node.querySelector('[data-state="sending"]')) window.sendingSeen = true
          const box = part => { const { left, top, width, height } = part.getBoundingClientRect(); return [left, top, width, height].map(Math.round).join() }
          window.shapes.add(JSON.stringify([box(node), box(foot), ...[...node.querySelectorAll('[data-request-id], .approvals__chat-name, .owner-requests__check-head')].map(box)]))
          requestAnimationFrame(watch)
        }
        watch()
      })
      // One chat's only request, part of another's, and a third left alone.
      await press(mobile, panel.getByRole('button', { name: 'Approve 3 of 4' }))
      await panel.getByRole('heading', { name: 'Notifications' }).waitFor()
      assert.ok(await page.evaluate(() => window.sendingSeen), 'watched while it sent')
      assert.equal(await page.evaluate(() => window.shapes.size), 1, JSON.stringify(await page.evaluate(() => [...window.shapes])))
      assert.match(await line.innerText(), /1 approval waiting\s+Approved 3/)
      assert.ok(await lineHasFocus(page), 'focus is on the line')
      await settled(page)
      await shot(page, `approvals-screen-${device}-sent.png`)

      // The one left alone is still there to approve.
      await press(mobile, line)
      await press(mobile, panel.getByRole('checkbox'))
      await press(mobile, panel.getByRole('button', { name: 'Approve', exact: true }))
      await panel.getByRole('heading', { name: 'Notifications' }).waitFor()
      assert.match(await line.innerText(), /Approved 1\s+Garden planner/)
      assert.ok(await lineHasFocus(page), 'focus is on the line')
    })
  })

  test(`approving the last one, from a single chat, leads to that chat (${device})`, { skip }, async () => {
    await withLine({ viewport, mobile, query: '&only=site' }, async (page, line) => {
      await press(mobile, line)
      const panel = page.locator('#notification-preview')
      await press(mobile, panel.getByRole('checkbox'))
      // A tap while the draft's keyboard is up leaves the focus in the draft
      // (NotificationCenter); a press that moves no focus stands in for it.
      // Here the chat is behind the drawer, out of the keyboard's reach, so a
      // draft of its own stands in for the chat's.
      const draft = page.locator('textarea.chat__input[data-stand-in]')
      await page.evaluate(() => document.body.insertAdjacentHTML('beforeend', '<textarea class="chat__input" data-stand-in></textarea>'))
      await draft.focus()
      assert.ok(await draft.evaluate(node => node === document.activeElement), 'the draft has the focus')
      await panel.getByRole('button', { name: 'Approve', exact: true }).dispatchEvent('click')
      await panel.getByText('Approved 1').waitFor()
      assert.match(await line.innerText(), /Approved 1\s+Site clean-up/)
      assert.ok(await draft.evaluate(node => node === document.activeElement), 'the focus stays in the draft')
      await page.evaluate(() => window.asked.clear())
      await press(mobile, line)
      await panel.waitFor({ state: 'detached' })
      await page.waitForFunction(() => window.asked.has('/api/chats/site'))
    })
  })
}
