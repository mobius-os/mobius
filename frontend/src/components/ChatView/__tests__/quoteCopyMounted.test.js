// A quote in a reply is usually a draft to send somewhere else, so it has a copy
// button. In Chromium, rendered by the real markdown pipeline and stylesheets
// (chatTableFit.fixture.jsx): the button copies the words without the quote
// markers, and never covers them.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'chatTableFit.fixture.jsx', 'the quote copy test')
const { skip } = shell
const COPY = '.md-block-copy[aria-label="Copy text"]:visible'
const LONG = 'a line long enough to wrap and reach the right edge of the box on any screen '.repeat(3).trim()

async function open(width) {
  const context = await shell.browser.newContext({ viewport: { width, height: 900 }, permissions: ['clipboard-read', 'clipboard-write'] })
  const page = await context.newPage()
  await page.goto(`${shell.origin}/shell/`)
  await page.waitForFunction(() => window.tableFixture, null, { timeout: 60000 })
  return { context, page }
}

async function show(page, markdown) {
  await page.evaluate(text => window.tableFixture.show(text), markdown)
  await page.locator(COPY).first().waitFor()
}

test('copying a quoted draft gives its text ready to paste, without quote markers', { skip }, async () => {
  const { context, page } = await open(390)
  try {
    await show(page, '**Draft:**\n\n> Hi **Sam**,\n>\n> - Company: ACME\n> - Number: 42\n>\n> > earlier note\n>\n> Best,\n> Alex\n\nAfter it.')
    assert.equal(await page.locator(COPY).count(), 1, 'a quote inside the quote has no button of its own')
    await page.locator(COPY).click()
    await page.locator('.md-block-copy[aria-label="Copied"]').waitFor()
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()),
      'Hi Sam,\n\n- Company: ACME\n- Number: 42\n\n> earlier note\n\nBest,\nAlex')
    // Pasted into the chat box it keeps its formatting.
    const html = await page.evaluate(async () => (await (await navigator.clipboard.read())[0].getType('text/html')).text())
    assert.match(decodeURIComponent(html), /Hi \*\*Sam\*\*,/)
  } finally {
    await context.close()
  }
})

test('a quote gets its button once it has words, and a finger can tell it from a code block\'s', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: { width: 390, height: 900 }, hasTouch: true, isMobile: true })
  const page = await context.newPage()
  try {
    await page.goto(`${shell.origin}/shell/`)
    await page.waitForFunction(() => window.tableFixture, null, { timeout: 60000 })
    await page.evaluate(() => window.tableFixture.show('>'))
    await page.locator('.md-blockquote').waitFor()
    assert.equal(await page.locator(COPY).count(), 0, 'nothing to copy yet')
    await show(page, '> Run:\n>\n> ```\n> npm test\n> ```')
    const [code, quote] = await page.evaluate(() => [...document.querySelectorAll('.md-block-copy')].map(button => {
      const { top, bottom } = button.getBoundingClientRect()
      // Offsets count from inside the button's border.
      const reach = -parseFloat(getComputedStyle(button, '::after').top) - button.clientTop
      return { top: top - reach, bottom: bottom + reach }
    }))
    assert.ok(quote.bottom - quote.top >= 44, 'a finger-sized target')
    assert.ok(code.bottom <= quote.top, `the two targets do not overlap (${code.bottom} against ${quote.top})`)
  } finally {
    await context.close()
  }
})

for (const width of [360, 1280]) {
  test(`the button never covers a quote's words, whatever ends it (${width}px)`, { skip }, async () => {
    const { context, page } = await open(width)
    try {
      const endings = {
        'one line': '> Short.',
        paragraph: `> ${LONG}`,
        list: `> Items:\n>\n> - ${LONG}`,
        'nested list': `> - One\n>   - ${LONG}`,
        code: `> Run:\n>\n> \`\`\`\n> ${LONG}\n> \`\`\``,
        table: `> | A | B |\n> | --- | --- |\n> | ${LONG} | ${LONG} |`,
        quote: `> Reply\n>\n> > ${LONG}`,
      }
      for (const [ending, markdown] of Object.entries(endings)) {
        await show(page, markdown)
        const covered = await page.evaluate(() => {
          const quote = document.querySelector('.md-blockquote')
          const button = quote.querySelector(':scope > .md-block-copy').getBoundingClientRect()
          const hits = box => box.right > button.left && box.left < button.right && box.bottom > button.top && box.top < button.bottom
          const boxes = [...quote.querySelectorAll('.md-code-wrap, .md-table-frame, .md-blockquote')].map(node => node.getBoundingClientRect())
          const walker = document.createTreeWalker(quote, NodeFilter.SHOW_TEXT)
          while (walker.nextNode()) {
            if (walker.currentNode.parentElement.closest('.md-code-wrap, .md-table-frame')) continue
            const range = document.createRange()
            range.selectNodeContents(walker.currentNode)
            boxes.push(...range.getClientRects())
          }
          const box = quote.getBoundingClientRect()
          return { hit: boxes.some(hits), inside: button.top >= box.top && button.bottom <= box.bottom }
        })
        assert.deepEqual(covered, { hit: false, inside: true }, `a quote ending in ${ending}`)
      }
    } finally {
      await context.close()
    }
  })
}
