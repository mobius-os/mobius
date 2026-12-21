// Chat tables in Chromium, rendered by the real markdown pipeline and chat
// stylesheets (chatTableFit.fixture.jsx). A table whose text can wrap to fit a
// phone fits it; a table that has to scroll anyway (an unbreakable code span
// wider than the chat) keeps its prose at a readable width instead of one or
// two words per line, so its drawn scrollbar stays close under its top.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'chatTableFit.fixture.jsx', 'the chat table fit test')

const DIGEST = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
const DESCRIPTION = 'The digest of the uploaded archive, recorded when the upload finished and '
  + 'checked again before every restore so that a damaged or replaced file is noticed before '
  + 'anything is written back into the project folder.'
const PROSE_TABLE = `| Step | What happens | Why it matters |
| --- | --- | --- |
| One | The agent reads the brief and the earlier notes | So nothing promised before is lost |
| Two | It runs the focused tests in the checkout | Failures show up before anyone reviews |`
const CODE_TABLE = `| Run | Result |
| --- | --- |
| \`run-2026-11-10\` | Finished without errors after retrying the upload once |`
const DIGEST_TABLE = `| Digest | Description |
| --- | --- |
| \`${DIGEST}\` | ${DESCRIPTION} |`
const DIGEST_ROW = `\n| \`${DIGEST.replace('e3', 'f4')}\` | ${DESCRIPTION} |`

async function open(width) {
  const context = await shell.browser.newContext({ viewport: { width, height: 900 }, deviceScaleFactor: 1 })
  const page = await context.newPage()
  page.on('pageerror', error => process.stderr.write(`Browser exception: ${error.stack}\n`))
  await page.goto(`${shell.origin}/shell/`)
  await page.waitForFunction(() => window.tableFixture, null, { timeout: 60000 })
  return { context, page }
}

const frames = page => page.evaluate(() => new Promise(done =>
  requestAnimationFrame(() => requestAnimationFrame(done))))

/** A resize reaches the table's layout through a render after the resize. */
async function barShown(page, shown) {
  await page.waitForFunction(want => !!document.querySelector('.md-table-scrollbar') === want, shown)
  await frames(page)
}

async function show(page, markdown) {
  await page.evaluate(text => window.tableFixture.show(text), markdown)
  await page.waitForFunction(count => document.querySelectorAll('.md-table-frame').length === count,
    markdown.split('\n\n').length)
  await frames(page)
}

/** Each table's fit, drawn bar, scroll position, and its last column's first
 * prose cell against that cell's 32ch cap. */
const tables = page => page.evaluate(() => [...document.querySelectorAll('.md-table-frame')].map(frame => {
  const wrap = frame.querySelector('.md-table-wrap')
  const prose = frame.querySelector('tbody tr:first-child td:last-child .md-table-cell')
  return {
    fits: wrap.scrollWidth <= wrap.clientWidth + 1,
    bar: !!frame.querySelector('.md-table-scrollbar'),
    scrollLeft: wrap.scrollLeft,
    maxScroll: wrap.scrollWidth - wrap.clientWidth,
    proseWidth: prose.getBoundingClientRect().width,
    proseCap: parseFloat(getComputedStyle(prose).maxWidth),
  }
}))

const readable = (table, label) => assert.ok(Math.abs(table.proseWidth - table.proseCap) < 1,
  `${label}: prose is ${table.proseWidth}px wide, not its readable ${table.proseCap}px`)

test('on a phone, wrapping tables fit while a table that must scroll keeps readable prose', { skip: shell.skip }, async () => {
  const { context, page } = await open(390)
  try {
    await show(page, [PROSE_TABLE, CODE_TABLE, DIGEST_TABLE].join('\n\n'))
    const [prose, code, digest] = await tables(page)
    assert.deepEqual([prose.fits, prose.bar], [true, false], 'three prose columns fit')
    assert.deepEqual([code.fits, code.bar], [true, false], 'a short code span beside prose fits')
    assert.deepEqual([digest.fits, digest.bar], [false, true], 'a 64-character code span scrolls')
    readable(digest, 'the scrolling table')
  } finally {
    await context.close()
  }
})

test('a scrolling table fits again once the chat is wide enough, and scrolls again when narrowed', { skip: shell.skip }, async () => {
  const { context, page } = await open(390)
  try {
    await show(page, DIGEST_TABLE)
    readable((await tables(page))[0], 'on a phone')

    await page.setViewportSize({ width: 1280, height: 900 })
    await barShown(page, false)
    const [wide] = await tables(page)
    assert.deepEqual([wide.fits, wide.bar], [true, false], 'the same table fits a desktop chat')

    await page.setViewportSize({ width: 390, height: 900 })
    await barShown(page, true)
    const [narrow] = await tables(page)
    assert.deepEqual([narrow.fits, narrow.bar], [false, true])
    readable(narrow, 'back on a phone')
  } finally {
    await context.close()
  }
})

test('a scrolled table keeps its place and readable prose when a row streams in', { skip: shell.skip }, async () => {
  const { context, page } = await open(390)
  try {
    await show(page, DIGEST_TABLE)
    await page.evaluate(() => {
      const wrap = document.querySelector('.md-table-wrap')
      wrap.scrollLeft = wrap.scrollWidth
    })
    const [before] = await tables(page)
    assert.ok(before.scrollLeft > 0 && before.scrollLeft === before.maxScroll)

    await show(page, DIGEST_TABLE + DIGEST_ROW)
    assert.equal(await page.locator('.md-table tbody tr').count(), 2)
    const [after] = await tables(page)
    assert.equal(after.scrollLeft, before.scrollLeft)
    readable(after, 'after the new row')
  } finally {
    await context.close()
  }
})

test('a streamed table fits once a closing link shortens its widest cell, without a resize', { skip: shell.skip }, async () => {
  // Mid-stream the link is still its literal text, a destination with no
  // break opportunity (no hyphen or slash), so beside the code span the
  // table cannot fit and scrolls at its readable width. The closing bracket
  // makes it a short label: the table could fit now, but its readable-width
  // box (the code span, and prose at its 32ch cap on as many lines) is the
  // same size, so no resize says so.
  const unfinished = `| Run | Notes |
| --- | --- |
| \`run-2026-11-10-upload-retry-01\` | Retried once and then finished cleanly. [Log](retry_notes_for_this_one_run.md`
  const { context, page } = await open(390)
  try {
    await show(page, unfinished)
    await barShown(page, true)
    const [streaming] = await tables(page)
    assert.deepEqual([streaming.fits, streaming.bar], [false, true], 'the literal destination scrolls')

    await show(page, `${unfinished})`)
    await barShown(page, false)
    const [finished] = await tables(page)
    assert.deepEqual([finished.fits, finished.bar], [true, false], 'the finished link fits in place')
  } finally {
    await context.close()
  }
})
