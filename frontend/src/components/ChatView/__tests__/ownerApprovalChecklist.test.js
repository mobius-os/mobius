// Mounted contract for approving several requests at once: the open approvals
// are one checklist, a tick or Select all picks each one's approving option,
// one press sends them all as separate answers, and the record that replaces
// them is the size they were. The real App runs in Chromium against the
// quiet-turn fake backend (ownerBlockQuiet.fixture.jsx, `?approvals=<n>`).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockQuiet.fixture.jsx', 'the mounted approvals checklist test')
const { skip } = shell
const DARK = `:root { color-scheme: dark; --bg: #000; --surface: #171717; --surface-2: #212121; --border: #2a2a2a;
  --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --accent-dim: rgba(139, 108, 247, .14); }
  body { background: var(--bg); }`

async function withPage({ viewport, mobile }, run) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 2, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    const sent = []
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.exposeFunction('recordAnswers', body => { sent.push(JSON.parse(body)) })
    await page.goto(`${shell.origin}/shell/?chat=quiet&approvals=17`)
    await page.waitForSelector('.owner-requests__entry--check', { timeout: 60000 })
    await page.evaluate(() => {
      const send = window.fetch
      window.fetch = (input, options) => {
        if (String(input?.url || input).includes('/input-requests/answers')) void window.recordAnswers(options.body)
        return send(input, options)
      }
    })
    await page.addStyleTag({ url: '/src/index.css?direct' })
    await page.addStyleTag({ url: '/vendor/fonts/mobius-fonts.css' })
    await page.addStyleTag({ content: DARK })
    await page.evaluate(() => document.fonts?.ready)
    await settled(page)
    return await run(page, sent)
  } finally { await context.close() }
}

const press = (mobile, target) => (mobile ? target.tap() : target.click())
const rows = page => page.locator('.owner-requests__entry--check:visible')
const ticked = page => rows(page).evaluateAll(list => list.filter(row => row.querySelector(':scope [role="checkbox"][aria-checked="true"]')).map(row => row.dataset.requestId))
const submitLabel = page => page.locator('.owner-requests:visible .qcard__submit').innerText()

for (const [device, viewport, mobile] of [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]) {
  test(`many approvals are ticked and approved together (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile }, async (page, sent) => {
      const head = page.locator('.owner-requests__check-head:visible')
      await head.scrollIntoViewIfNeeded()
      assert.match(await head.innerText(), /18 approvals/)
      // Together at the first one's place, the question after them.
      assert.deepEqual((await page.locator('.owner-requests:visible [data-request-id]').evaluateAll(list => list.map(node => node.dataset.requestId))).slice(-2), ['r-close', 'r-tone'])
      const sizes = await rows(page).evaluateAll(list => list.map(row => ({ height: row.getBoundingClientRect().height, spill: row.scrollWidth - row.clientWidth })))
      assert.ok(sizes.every(size => size.spill <= 0), 'nothing is wider than its row')
      assert.ok(sizes.every(size => size.height < 150), `a row stays short: ${sizes.map(size => size.height)}`)
      await shot(page, `approvals-${device}-open.png`)

      // A link opens its page and never ticks the row; Details opens in place.
      const first = rows(page).first()
      const link = first.locator('a')
      assert.equal(await link.getAttribute('href'), 'https://github.com/acme/notes/pull/120')
      await link.evaluate(node => node.addEventListener('click', event => event.preventDefault()))
      await press(mobile, link)
      assert.deepEqual(await ticked(page), [])
      // An option in its own words is said before it is ticked.
      assert.match(await rows(page).last().innerText(), /Approving means: Close #99/)

      await press(mobile, head.getByRole('button', { name: 'Select all' }))
      assert.equal((await ticked(page)).length, 18)
      assert.equal(await submitLabel(page), 'Approve all 18')
      // Leave two out: one unticked, one declined in its details.
      await press(mobile, rows(page).nth(1).locator('.qcard__opt-label').first())
      const third = rows(page).nth(2)
      await press(mobile, third.getByRole('button', { name: 'Details' }))
      await press(mobile, third.getByRole('radio', { name: 'Not now' }))
      assert.match(await third.innerText(), /Not now/)
      assert.equal(await submitLabel(page), 'Submit 17 of 19 answers')
      await press(mobile, third.getByRole('radio', { name: 'Not now' }))
      assert.equal(await submitLabel(page), 'Approve 16 of 18')
      await shot(page, `approvals-${device}-ticked.png`)

      const picked = await ticked(page)
      await press(mobile, page.locator('.owner-requests:visible .qcard__submit'))
      await page.waitForSelector('.owner-requests--record', { timeout: 10000 })
      await settled(page)
      assert.equal(sent.length, 1, 'one press, one submission')
      assert.deepEqual(sent[0].answers, picked.map(id => ({ request_id: id, revision: 1, selected: ['0'] })))
      const record = page.locator('.owner-requests--record:visible')
      assert.equal(await record.locator('.owner-requests__entry--check').count(), 16)
      assert.match(await record.innerText(), /16 approvals/)
      assert.equal(await record.getByRole('button', { name: 'Select all' }).count(), 0)
      await shot(page, `approvals-${device}-record.png`)
    })
  })

  test(`the record of approvals is the size they were when sent (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile }, async page => {
      await press(mobile, page.getByRole('button', { name: 'Select all' }))
      await page.evaluate(() => {
        window.sizes = []
        const watch = () => {
          const block = [...document.querySelectorAll('.owner-requests')].find(node => node.checkVisibility())
          const state = block?.matches('.owner-requests--record') ? 'record' : block?.querySelector('[data-state="sending"]') ? 'sending' : 'open'
          window.sizes.push([state, block?.getBoundingClientRect().height])
          requestAnimationFrame(watch)
        }
        watch()
      })
      await press(mobile, page.locator('.owner-requests:visible .qcard__submit'))
      await page.waitForSelector('.owner-requests--record', { timeout: 10000 })
      await settled(page)
      const sizes = await page.evaluate(() => window.sizes)
      const heights = state => [...new Set(sizes.filter(([name]) => name === state).map(([, height]) => height))]
      assert.equal(heights('sending').length, 1, `sent in one size: ${heights('sending')}`)
      assert.deepEqual(heights('record'), heights('sending'))
    })
  })
}

for (const [device, viewport, mobile] of [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]) {
  test(`opening and closing Details never moves the row (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile }, async page => {
      // A short context, a long one, and the last row, which has its own option words.
      for (const index of [0, 3, 17]) {
        const row = rows(page).nth(index)
        await row.evaluate(node => node.scrollIntoView({ block: 'center' }))
        await settled(page)
        await row.evaluate(node => {
          window.tops = []
          const watch = () => { window.tops.push(Math.round(node.getBoundingClientRect().top)); window.watching = requestAnimationFrame(watch) }
          watch()
        })
        const toggle = row.locator('.owner-requests__check-details')
        for (const open of ['true', 'false', 'true', 'false']) {
          await press(mobile, toggle)
          assert.equal(await toggle.getAttribute('aria-expanded'), open)
          await settled(page)
        }
        const tops = await page.evaluate(() => { cancelAnimationFrame(window.watching); return [...new Set(window.tops)] })
        assert.equal(tops.length, 1, `row ${index} stayed at one place in every frame: ${tops}`)
      }
    })
  })
}
