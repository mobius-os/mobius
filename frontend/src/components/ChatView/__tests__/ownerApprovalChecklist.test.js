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
  --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --accent-dim: rgba(139, 108, 247, .14);
  --green-text: #10b981; --danger-text: #f87171; }
  body { background: var(--bg); }`

async function withPage({ viewport, mobile, query = '' }, run) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 2, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    const sent = []
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.exposeFunction('recordAnswers', body => { sent.push(JSON.parse(body)) })
    await page.goto(`${shell.origin}/shell/?chat=quiet&approvals=17${query}`)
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

const press = (mobile, target, at) => (mobile ? target.tap(at) : target.click(at))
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
      // A long prompt may wrap once more in a wider font; a full entry is far taller.
      assert.ok(sizes.every(size => size.height < 200), `a row stays short: ${sizes.map(size => size.height)}`)
      await shot(page, `approvals-${device}-open.png`)

      // How much each changes: the files, then lines added in green and removed in red.
      const size = rows(page).nth(1).locator('.owner-requests__changes')
      assert.equal((await size.innerText()).replace(/\s+/g, ' '), '2 files changed +1,041 −16')
      const tint = await size.evaluate(node => [...node.children].map(part => getComputedStyle(part).color.match(/[\d.]+/g).map(Number)))
      assert.ok(tint[1][1] > tint[1][0] && tint[2][0] > tint[2][1], `green, then red: ${JSON.stringify(tint)}`)

      // The title's own link opens its page and never ticks the row; the title names the tick.
      const first = rows(page).first()
      const link = first.locator('.qcard__opt-label a')
      assert.equal(await first.locator('a').count(), 1, 'the pull request is linked once')
      assert.equal(await first.getByRole('checkbox', { name: 'Squash and merge acme/notes#120' }).count(), 1)
      assert.equal(await rows(page).last().locator('.owner-requests__links a').innerText(), 'acme/notes#99', 'one its title does not name keeps its own line')
      assert.equal(await link.getAttribute('href'), 'https://github.com/acme/notes/pull/120')
      await link.evaluate(node => node.addEventListener('click', event => event.preventDefault()))
      await press(mobile, link)
      assert.deepEqual(await ticked(page), [])
      // An option in its own words is said before it is ticked.
      const own = await rows(page).last().innerText()
      assert.match(own, /\nClose #99\n/)
      assert.doesNotMatch(own, /Approving means|With a comment linking its replacement/, 'its explanation waits under Details')
      const said = await rows(page).last().getByRole('checkbox').first().evaluate(tick => document.getElementById(tick.getAttribute('aria-describedby'))?.innerText)
      assert.match(said || '', /^Close #99$/, 'and announced with the tick')

      await press(mobile, head.getByRole('button', { name: 'Select all' }))
      assert.equal((await ticked(page)).length, 18)
      assert.equal(await submitLabel(page), 'Approve all 18')
      // Leave two out: one unticked, one declined in its details.
      await press(mobile, rows(page).nth(1).locator('.qcard__opt-label').first(), { position: { x: 20, y: 10 } })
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
      assert.match(await record.innerText(), /1 file changed\s+\+1,040\s+−15/)
      assert.equal(await record.getByRole('button', { name: 'Select all' }).count(), 0)
      await shot(page, `approvals-${device}-record.png`)
    })
  })

  test(`each approval keeps its size from the block to its record (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile }, async page => {
      await press(mobile, page.getByRole('button', { name: 'Select all' }))
      await page.evaluate(() => {
        window.sizes = []
        const watch = () => {
          const block = [...document.querySelectorAll('.owner-requests')].find(node => node.checkVisibility())
          const state = !block?.matches('.owner-requests--record') ? 'open' : block.querySelector('.qcard__submit').textContent === 'Submitted' ? 'saved' : 'sending'
          window.sizes.push([state, [...(block?.querySelectorAll('.owner-requests__entry--check') || [])].map(row => row.getBoundingClientRect().height).join(' ')])
          requestAnimationFrame(watch)
        }
        watch()
      })
      await press(mobile, page.locator('.owner-requests:visible .qcard__submit'))
      await page.waitForFunction(() => window.sizes.at(-1)[0] === 'saved', null, { timeout: 10000 })
      await settled(page)
      const sizes = await page.evaluate(() => window.sizes)
      const heights = state => [...new Set(sizes.filter(([name]) => name === state).map(([, height]) => height))]
      assert.equal(heights('open').length, 1, `answered in one size: ${heights('open')}`)
      assert.deepEqual(heights('sending'), heights('open'))
      assert.deepEqual(heights('saved'), heights('open'))
    })
  })
}

/** Scroll to the very bottom, as a reader does, so the chat follows its end. */
async function followTheEnd(page) {
  await page.locator('.chat__scroll:visible').evaluate(async scroller => {
    for (const deltaY of [-200, 5000]) {
      scroller.dispatchEvent(new WheelEvent('wheel', { deltaY, bubbles: true }))
      scroller.scrollTop += deltaY
      await new Promise(done => setTimeout(done, 300))
    }
  })
  await settled(page)
  assert.equal(await page.locator('.chat__scroll:visible').getAttribute('data-scroll-mode'), 'FOLLOW_BOTTOM')
}

/** Open and close a row's Details twice, and the places its top was in any frame. */
async function topsThroughDetails(page, mobile, row) {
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
  return page.evaluate(() => { cancelAnimationFrame(window.watching); return [...new Set(window.tops)] })
}

for (const [device, viewport, mobile] of [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]) {
  test(`opening and closing Details never moves the row (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile }, async page => {
      // At the very bottom of the chat, which otherwise follows its end.
      await followTheEnd(page)
      const last = await topsThroughDetails(page, mobile, rows(page).nth(17))
      assert.equal(last.length, 1, `the last row stayed at one place at the bottom: ${last}`)
      // A short context, then a long one, mid-chat.
      for (const index of [0, 3]) {
        const row = rows(page).nth(index)
        await row.evaluate(node => node.scrollIntoView({ block: 'center' }))
        await settled(page)
        const tops = await topsThroughDetails(page, mobile, row)
        assert.equal(tops.length, 1, `row ${index} stayed at one place in every frame: ${tops}`)
      }
    })
  })
}

test('an approval that sends a note shows all of it on its row, before and after (phone)', { skip }, async () => {
  await withPage({ viewport: { width: 390, height: 844 }, mobile: true, query: '&ask=1' }, async page => {
    const cut = row => row.locator('.owner-requests__context').first().evaluate(node => node.scrollHeight > node.clientHeight)
    const row = page.locator('[data-request-id="r-ask"]:visible')
    assert.equal(await cut(row), false, 'nothing is hidden behind Details')
    assert.equal(await cut(rows(page).nth(3)), true, 'an ordinary long context is still a preview')
    await page.getByRole('button', { name: 'Select all' }).tap()
    await page.locator('.owner-requests:visible .qcard__submit').tap()
    await page.waitForSelector('.owner-requests--record', { timeout: 10000 })
    await settled(page)
    assert.equal(await cut(page.locator('.owner-requests--record:visible [data-request-id="r-ask"]')), false)
  })
})

for (const [device, viewport, mobile] of [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1440, height: 900 }, false]]) {
  test(`approving after reading Details at the chat's end follows the reply again (${device})`, { skip }, async () => {
    await withPage({ viewport, mobile }, async page => {
      await followTheEnd(page)
      const mode = () => page.locator('.chat__scroll:visible').getAttribute('data-scroll-mode')
      await press(mobile, rows(page).nth(17).locator('.owner-requests__check-details'))
      await settled(page)
      assert.equal(await mode(), 'ANCHOR_AT')
      await press(mobile, rows(page).nth(17).locator('.qcard__opt-label').first(), { position: { x: 20, y: 10 } })
      await press(mobile, page.locator('.owner-requests:visible .qcard__submit'))
      await page.waitForSelector('.owner-requests--record', { timeout: 10000 })
      await settled(page)
      assert.equal(await mode(), 'FOLLOW_BOTTOM')
    })
  })
}
