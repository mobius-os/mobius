// The project finder (Ctrl+P) in Chromium: the match in a line of text is in
// view in the row and easy to read, however narrow, with its line number; the
// counts say when there is more; and the keyboard stays in the finder while
// more results are asked for.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from '../../components/ChatView/__tests__/mountedShellHarness.js'

const shell = await mountedShell(() => '../../../lib/__tests__/projectQuickOpen.fixture.jsx', 'the project finder test')
const { skip } = shell

async function finder(width, run, names = 0) {
  const context = await shell.browser.newContext({ viewport: { width, height: 800 } })
  const page = await context.newPage()
  try {
    await page.goto(`${shell.origin}/shell/?names=${names}`)
    await page.getByRole('combobox').fill('needle')
    page.setDefaultTimeout(5000) // the first load compiles the page; what follows is quick
    const answer = async reply => {
      await page.waitForFunction(() => window.answer)
      await page.evaluate(value => window.answer(value), reply)
    }
    await run(page, answer)
  } finally {
    await context.close()
  }
}
const hits = (from, to) => Array.from({ length: to - from }, (_, at) => ({ path: 'a.md', name: 'a.md', line: from + at + 1, text: `needle ${from + at}` }))

const name = 'a-rather-long-name-for-a-meeting-notes-file.md'
const path = `projects/2026/a-long-folder-name/${name}`
const rows = {
  'a late match': `…${'before '.repeat(8)}needle ${'after '.repeat(30)}…`,
  'a match with nothing after it': `${'before '.repeat(8)}needle`,
  'a match at the start': `needle ${'after '.repeat(30)}`,
}
for (const width of [360, 390, 1200]) {
  test(`the match is in view in the row at ${width} px`, { skip }, () => finder(width, async (page, answer) => {
    await answer({ names: [], lines: Object.values(rows).map((text, line) => ({ path, name, line: line + 1, text })), next: null })
    await page.locator('mark').first().waitFor()
    const places = page.locator('.project-search__place')
    assert.deepEqual(await places.evaluateAll(all => all.map(place => {
      const number = document.createRange()
      number.selectNodeContents(place.lastChild)
      return place.textContent.endsWith(number.toString()) && number.getBoundingClientRect().right <= place.getBoundingClientRect().right + 0.5
    })), [true, true, true], 'the whole line number shows')
    const seen = await page.locator('code').evaluateAll(lines => lines.map(line => {
      const box = line.getBoundingClientRect()
      const mark = line.querySelector('mark')
      const at = mark.getBoundingClientRect()
      // What is really painted at its two ends: the match, not something over it.
      const ends = [at.left + 1, at.right - 1].map(x => document.elementFromPoint(x, at.top + at.height / 2) === mark)
      return at.left >= box.left - 0.5 && at.right <= box.right + 0.5 && mark.scrollWidth <= mark.clientWidth && ends.every(Boolean)
    }))
    assert.deepEqual(Object.keys(rows).filter((_, at) => !seen[at]), [])
  }))
}

test('the match is drawn in the text colour, not the quieter one around it', { skip }, () => finder(390, async (page, answer) => {
  await answer({ names: [], lines: hits(0, 1), next: null })
  await page.addStyleTag({ content: ':root { --text: #111; --muted: #666; }' })
  const [mark, title] = await page.evaluate(() => ['mark', '.global-search__result-title'].map(selector => getComputedStyle(document.querySelector(selector)).color))
  assert.deepEqual([mark, title], ['rgb(17, 17, 17)', 'rgb(17, 17, 17)'])
}))

test('the Files count says when names are left out, before the search answers and after it fails', { skip }, () => finder(390, async (page, answer) => {
  const files = page.getByRole('heading', { name: 'Files', exact: false }).last()
  await page.waitForFunction(() => window.answer)
  assert.equal(await files.textContent(), 'Files 50+')
  await answer('Couldn’t reach it.')
  await page.getByRole('alert').waitFor()
  assert.equal(await files.textContent(), 'Files 50+')
  await page.getByRole('button', { name: 'Try again' }).click()
  await answer({ names: Array.from({ length: 60 }, (_, at) => ({ name: `needle-${at}.md`, path: `needle-${at}.md` })), lines: [], next: null })
  await page.getByText('needle-59.md').waitFor()
  assert.equal(await files.textContent(), 'Files 60')
}, 180))

test('a screen reader hears messages, not whole lists of results', { skip }, () => finder(390, async (page, answer) => {
  await answer({ names: [], lines: [], next: null })
  await page.getByRole('status').getByText('No matches').waitFor()
  assert.equal(await page.locator('.global-search__content').getAttribute('aria-live'), 'off')
}))

test('the space before the match stays before it', { skip }, () => finder(390, async (page, answer) => {
  await answer({ names: [], lines: ['a needle', `${'before '.repeat(20)}needle`].map((text, line) => ({ path, name, line: line + 1, text })), next: null })
  await page.locator('mark').first().waitFor()
  const gaps = await page.locator('mark').evaluateAll(marks => marks.map(mark => {
    const text = mark.previousElementSibling.querySelector('bdi').firstChild
    const range = document.createRange()
    range.setStart(text, text.length - 1)
    range.setEnd(text, text.length)
    const space = range.getBoundingClientRect()
    return space.width > 1 && Math.abs(space.right - mark.getBoundingClientRect().left) < 1
  }))
  assert.deepEqual(gaps, [true, true])
}))

const focused = page => page.evaluate(() => document.activeElement.textContent || document.activeElement.tagName)
test('the keyboard stays on the button while more is on its way, and goes to the first new row at the end', { skip }, () => finder(1200, async (page, answer) => {
  const more = page.getByRole('button', { name: 'Show more results' })
  const inFiles = page.getByRole('heading', { name: 'In files' })
  await answer({ names: [], lines: hits(0, 100), next: 'two' })
  await more.focus()
  assert.equal(await inFiles.textContent(), 'In files 100+', 'more matches are waiting')
  await page.keyboard.press('Enter')
  await page.waitForFunction(() => window.answer)
  assert.equal(await focused(page), 'Show more results')
  await page.keyboard.press('Enter') // still on its way: asks for nothing more
  assert.equal(await page.evaluate(() => window.asked), 2)
  await answer({ names: [], lines: hits(100, 200), next: 'three' })
  await page.getByText('needle 199').waitFor()
  assert.equal(await focused(page), 'Show more results')
  await page.keyboard.press('Enter')
  await answer({ names: [], lines: hits(200, 230), next: null })
  await more.waitFor({ state: 'detached' })
  assert.equal(await inFiles.textContent(), 'In files 230')
  assert.match(await focused(page), /needle 200/)
  await page.keyboard.press('Enter')
  await page.getByText('Opened a.md:201').waitFor()
}))

test('the keyboard stays on Try again through a failure, and is not taken from where the person moved it', { skip }, () => finder(1200, async (page, answer) => {
  const retry = page.getByRole('button', { name: 'Try again' })
  await answer('Couldn’t reach it.')
  await retry.focus()
  await page.keyboard.press('Enter')
  await page.waitForFunction(() => window.answer)
  assert.equal(await focused(page), 'Try again')
  await answer('Couldn’t reach it.')
  await page.getByRole('alert').waitFor()
  assert.equal(await focused(page), 'Try again')
  await page.keyboard.press('Enter')
  await page.waitForFunction(() => window.answer)
  await page.getByRole('combobox').focus()
  await answer({ names: [], lines: hits(0, 3), next: null })
  await retry.waitFor({ state: 'detached' })
  assert.equal(await focused(page), 'INPUT')
}))

test('with nothing new found, the keyboard goes to the last row, or to the search', { skip }, () => finder(1200, async (page, answer) => {
  const more = page.getByRole('button', { name: 'Show more results' })
  await answer({ names: [], lines: hits(0, 100), next: 'two' })
  await more.focus()
  await page.keyboard.press('Enter')
  await answer({ names: [], lines: [], next: null })
  await more.waitFor({ state: 'detached' })
  assert.match(await focused(page), /needle 99/)
  await page.getByRole('combobox').fill('other')
  await answer('Couldn’t reach it.')
  const retry = page.getByRole('button', { name: 'Try again' })
  await retry.focus()
  await page.keyboard.press('Enter')
  await answer({ names: [], lines: [], next: null })
  await page.getByText('No matches').waitFor()
  assert.equal(await focused(page), 'INPUT')
}))
