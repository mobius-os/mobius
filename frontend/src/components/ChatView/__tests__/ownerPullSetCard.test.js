// Mounted contract for the set card: one approval for several of the owner's
// own pull requests. Each is a real checkbox, ticked to start; Approve names
// how many it approves and sends exactly the ticked ones; the record shows
// each one's state, read once, and Stop while the approval stands. The real
// App runs in Chromium against the quiet-turn fake backend
// (ownerBlockQuiet.fixture.jsx, `?pullset=1`), with made-up pull requests.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled, shot } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockQuiet.fixture.jsx', 'the mounted set card test')
const { skip } = shell
const DARK = `:root { color-scheme: dark; --bg: #000; --surface: #171717; --surface-2: #212121; --border: #2a2a2a;
  --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --accent-dim: rgba(139, 108, 247, .14);
  --green-text: #10b981; --danger-text: #f87171; }
  body { background: var(--bg); }`
const LIGHT = `:root { color-scheme: light; --bg: #fff; --surface: #f7f7f8; --surface-2: #efeff1; --border: #dcdce0;
  --border-light: #ececef; --text: #141414; --muted: #5f6068; --accent: #6d4fe0; --accent-dim: rgba(109, 79, 224, .12);
  --green-text: #047857; --danger-text: #b91c1c; }
  body { background: var(--bg); }`

async function withPage({ viewport, mobile, dark = false, query = '' }, run) {
  const context = await shell.browser.newContext({ viewport, deviceScaleFactor: 2, isMobile: mobile, hasTouch: mobile })
  try {
    const page = await context.newPage()
    const sent = []
    page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
    await page.exposeFunction('recordAnswers', body => { sent.push(JSON.parse(body)) })
    await page.goto(`${shell.origin}/shell/?chat=quiet&pullset=1${query}`)
    await page.waitForSelector('.pull-set', { timeout: 60000 })
    await page.evaluate(() => {
      const send = window.fetch
      window.fetch = (input, options) => {
        if (String(input?.url || input).includes('/input-requests/answers')) void window.recordAnswers(options.body)
        return send(input, options)
      }
    })
    await page.addStyleTag({ url: '/src/index.css?direct' })
    await page.addStyleTag({ url: '/vendor/fonts/mobius-fonts.css' })
    if (!dark) await page.evaluate(() => document.documentElement.setAttribute('data-theme', 'light'))
    await page.addStyleTag({ content: dark ? DARK : LIGHT })
    await page.evaluate(() => document.fonts?.ready)
    await settled(page)
    return await run(page, sent)
  } finally { await context.close() }
}

const press = (mobile, target) => (mobile ? target.tap() : target.click())
const card = page => page.locator('.owner-requests:not(.owner-requests--record) .pull-set:visible')
const record = page => page.locator('.owner-requests--record .pull-set:visible')
const approve = page => card(page).locator('.qcard__submit')
const noSpill = page => page.evaluate(() => {
  const block = [...document.querySelectorAll('.pull-set')].find(node => node.checkVisibility())
  return [...block.querySelectorAll('*')].filter(node => node.getBoundingClientRect().right > window.innerWidth + 0.5).length
})

const DEVICES = [
  ['phone', { width: 390, height: 844 }, true],
  ['desktop', { width: 1440, height: 900 }, false],
]

for (const [device, viewport, mobile] of DEVICES) {
  for (const dark of [false, true]) {
    const look = dark ? 'dark' : 'light'
    test(`the set card is ticked, approved and stopped (${device}, ${look})`, { skip }, async () => {
      await withPage({ viewport, mobile, dark }, async (page, sent) => {
        // One row per pull request, every one ticked, each a real labelled checkbox.
        const boxes = card(page).getByRole('checkbox')
        assert.equal(await boxes.count(), 3)
        assert.deepEqual(await boxes.evaluateAll(list => list.map(box => box.checked)), [true, true, true])
        const text = await card(page).innerText()
        assert.match(text, /Get these pull requests merged\?/)
        assert.match(text, /Untick any you want to leave out\./)
        assert.match(text, /#3128 · 16 files · \+229 −499/)
        assert.match(text, /Add the winter screenshots\s+Prepared here, not open yet/)
        assert.doesNotMatch(text, /acme\/notes/, 'one repository: its name is not repeated on each row')
        assert.match(text, /This allows the agent to:\s+ask for reviews\s+push reviewed fixes\s+merge each one once its review and checks pass/)
        assert.match(text, /Ends when all are merged or closed, or after 7 days\./)
        assert.equal(await approve(page).innerText(), 'Approve 3 pull requests')
        assert.equal(await noSpill(page), 0, 'nothing is wider than the screen')
        await shot(page, `set-card-${device}-${look}-open.png`)

        // One left out: the button says so, and only the ticked ones are sent.
        await press(mobile, card(page).getByRole('checkbox', { name: /Link every entry to its guide/ }))
        assert.equal(await approve(page).innerText(), 'Approve 2 pull requests')
        await shot(page, `set-card-${device}-${look}-one-unticked.png`)
        await press(mobile, approve(page))
        await page.waitForSelector('.owner-requests--record .pull-set__stop', { timeout: 10000 })
        await settled(page)
        assert.equal(sent.length, 1)
        assert.deepEqual(sent[0].answers, [{ request_id: 'r-set', revision: 1, selected: ['0'], rows: ['p1', 'p3'] }])

        // The record: each one's state, the one left out, and Stop. Read once.
        const rows = await record(page).locator('.pull-set__row').evaluateAll(list => list.map(row => row.querySelector('.pull-set__state').innerText))
        assert.deepEqual(rows, ['Open', 'Left out', 'Not open yet'])
        assert.equal(await page.evaluate(() => window.pullSetReads), 1)
        assert.match(await record(page).innerText(), /Ends when all are merged or closed, or after 7 days\./)
        assert.doesNotMatch(await record(page).innerText(), /Untick/, 'an answered card has nothing left to untick')
        await shot(page, `set-card-${device}-${look}-approved.png`)
        await press(mobile, record(page).getByRole('button', { name: 'Stop' }))
        await page.waitForSelector('.owner-requests--record .pull-set__ended', { timeout: 10000 })
        await settled(page)
        assert.match(await record(page).innerText(), /Stopped\. Nothing more happens under this approval\./)
        assert.doesNotMatch(await record(page).innerText(), /This allows|Ends when/, 'an ended card allows nothing')
        assert.equal(await record(page).getByRole('button', { name: 'Stop' }).count(), 0)
        assert.equal(await page.evaluate(() => [window.pullSetStops, window.pullSetReads]).then(String), '1,1')
        await shot(page, `set-card-${device}-${look}-ended.png`)
      })
    })
  }
}

test('at 360px the card fits, and untick every row leaves nothing to approve', { skip }, async () => {
  await withPage({ viewport: { width: 360, height: 760 }, mobile: true, query: '&repos=2' }, async (page, sent) => {
    assert.equal(await noSpill(page), 0, 'nothing is wider than the screen')
    // Across two repositories, each row names its own.
    assert.match(await card(page).innerText(), /acme\/notes#3128 · 16 files/)
    assert.match(await card(page).innerText(), /acme\/guides#3131/)
    for (const box of await card(page).getByRole('checkbox').all()) await box.tap()
    assert.equal(await approve(page).innerText(), 'Pick at least one')
    assert.equal(await approve(page).isDisabled(), true)
    await shot(page, 'set-card-360-none-ticked.png')
    assert.equal(sent.length, 0)
  })
})

test('the keyboard ticks a row and Not now sends no rows', { skip }, async () => {
  await withPage({ viewport: { width: 1440, height: 900 }, mobile: false }, async (page, sent) => {
    const first = card(page).getByRole('checkbox', { name: /Group the changelog by area/ })
    await first.focus()
    await page.keyboard.press('Space')
    assert.equal(await first.isChecked(), false)
    assert.equal(await approve(page).innerText(), 'Approve 2 pull requests')
    // The row's numbers are read with its tick.
    const said = await first.evaluate(box => document.getElementById(box.getAttribute('aria-describedby'))?.innerText)
    assert.equal(said, '#3128 · 16 files · +229 −499')
    await card(page).getByRole('button', { name: 'Not now' }).click()
    await page.waitForSelector('.owner-requests--record .pull-set', { timeout: 10000 })
    await settled(page)
    assert.deepEqual(sent[0].answers, [{ request_id: 'r-set', revision: 1, selected: ['1'] }])
    assert.match(await record(page).innerText(), /You chose Not now\./)
    assert.equal(await page.evaluate(() => window.pullSetReads), 0, 'a declined card reads nothing')
  })
})

test('Stop works even when the state of the card cannot be read', { skip }, async () => {
  await withPage({ viewport: { width: 390, height: 844 }, mobile: true, query: '&pullsetRead=fails' }, async page => {
    await press(true, approve(page))
    const stop = record(page).getByRole('button', { name: 'Stop' })
    await stop.waitFor({ timeout: 10000 })
    await press(true, stop)
    await page.waitForSelector('.owner-requests--record .pull-set__ended', { timeout: 10000 })
    assert.match(await record(page).innerText(), /Stopped\. Nothing more happens under this approval\./)
  })
})

test('someone who may not read the card is offered no Stop', { skip }, async () => {
  await withPage({ viewport: { width: 390, height: 844 }, mobile: true, query: '&pullsetRead=refused' }, async page => {
    await press(true, approve(page))
    await page.waitForFunction(() => window.pullSetReads === 1, null, { timeout: 10000 })
    await settled(page)
    assert.equal(await record(page).getByRole('button', { name: 'Stop' }).count(), 0)
  })
})

test('a card whose pull requests all merged shows that it ended', { skip }, async () => {
  await withPage({ viewport: { width: 390, height: 844 }, mobile: true, query: '&pullsetEnd=done' }, async page => {
    await press(true, card(page).getByRole('checkbox', { name: /Link every entry to its guide/ }))
    await press(true, card(page).getByRole('checkbox', { name: /Add the winter screenshots/ }))
    await press(true, approve(page))
    await page.waitForSelector('.owner-requests--record .pull-set__ended', { timeout: 10000 })
    await settled(page)
    const states = await record(page).locator('.pull-set__state').allInnerTexts()
    assert.deepEqual(states, ['Merged', 'Left out', 'Left out'])
    assert.match(await record(page).innerText(), /Ended: every pull request you ticked is merged or closed\./)
    assert.equal(await record(page).getByRole('button', { name: 'Stop' }).count(), 0)
  })
})
