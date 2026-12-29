// The note about a replaced edit, in Chromium (projectReplacedNote.fixture.jsx):
// it fits a phone, is drawn at the size of Möbius's own notices, opens to all
// that was replaced, and several are answered one after another.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectReplacedNote.fixture.jsx')

for (const viewport of [{ width: 1100, height: 700 }, { width: 340, height: 640 }]) {
  test(`notes show both texts and are answered one after another (${viewport.width}px)`, { skip }, async () => {
    const page = await open({}, { viewport })
    page.setDefaultTimeout(5000)
    await page.getByText('Your edit in Instructions was replaced').waitFor()
    await page.getByText('1 of 3').waitFor()
    await page.getByText('Write everything in English.').waitFor()
    assert.equal(await page.getByText('Prices in KM.').count(), 0)
    const card = await page.locator('.m-notice').evaluate(node => ({
      lines: Math.max(...[...node.querySelectorAll('dd')].map(text => Math.round(text.clientHeight / parseFloat(getComputedStyle(text).lineHeight)))),
      fits: document.documentElement.scrollWidth <= window.innerWidth,
      sizes: [...new Set([...node.querySelectorAll('*')].filter(item => item.childNodes[0]?.nodeType === 3).map(item => getComputedStyle(item).fontSize))],
    }))
    assert.equal(card.lines, 3, 'the long text is cut to three lines')
    assert.equal(card.fits, true)
    assert.deepEqual(card.sizes, ['13px'])

    // Opened, all of it can be read, and the answers are still on screen.
    await page.getByRole('button', { name: 'Show all' }).click()
    await page.getByText('Prices in KM.').scrollIntoViewIfNeeded()
    assert.equal(await page.getByText('Prices in KM.').isVisible(), true)
    assert.equal(await page.locator('dd').first().evaluate(text => text.scrollHeight <= text.clientHeight + 1), true)
    const answer = await page.getByRole('button', { name: 'Bring mine back' }).boundingBox()
    assert.ok(answer.y + answer.height <= viewport.height)
    await page.getByRole('button', { name: 'Show less' }).click()
    await page.getByText('Prices in KM.').waitFor({ state: 'detached' })

    await page.getByRole('button', { name: 'Bring mine back' }).click()
    await page.getByText('Your edit in Memory was replaced').waitFor()
    assert.equal(await page.getByRole('button', { name: 'Show all' }).count(), 0, 'one short line is all there is')
    await page.getByRole('button', { name: 'Keep theirs' }).click()
    await page.getByText(/^Your edit in pictures\/.*logo\.png was replaced$/).waitFor()
    assert.equal(await page.getByText('Theirs', { exact: true }).count(), 0, 'nothing to quote of a picture')
    await page.getByRole('button', { name: 'Keep theirs' }).click()
    await page.locator('.m-notice').waitFor({ state: 'detached' })
    assert.deepEqual(await page.evaluate(() => window.answers), [['n1', 'restore'], ['short', 'dismiss'], ['n2', 'dismiss']])
  })
}

test('a long path wraps beside the count, and a failed answer is not blamed on the next note', { skip }, async () => {
  const page = await open({}, { viewport: { width: 360, height: 640 } })
  page.setDefaultTimeout(5000)
  await page.getByText('1 of 3').waitFor()
  await page.getByRole('button', { name: 'Keep theirs' }).click()
  await page.getByText('Your edit in Memory was replaced').waitFor()
  await page.evaluate(() => { window.gone = true })
  await page.getByRole('button', { name: 'Keep theirs' }).click()
  const title = page.getByText(/logo\.png was replaced$/)
  await title.waitFor()
  assert.equal(await page.getByRole('alert').count(), 0)
  const box = await title.boundingBox()
  assert.ok(box.x + box.width <= 360)
})
