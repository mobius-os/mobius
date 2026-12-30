// A project's Memory page in Chromium (projectNotes.fixture.jsx): the graph,
// the list, and one note's reader and editor.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectNotes.fixture.jsx')
const DESKTOP = { viewport: { width: 1280, height: 860 }, reducedMotion: 'reduce' }
const PHONE = { viewport: { width: 390, height: 844 }, reducedMotion: 'reduce', hasTouch: true, isMobile: true }

async function memoryPage(query = {}, context = DESKTOP) {
  const page = await open(query, context)
  page.setDefaultTimeout(5000)
  await page.getByRole('heading', { name: 'Memory', exact: true }).waitFor()
  return page
}
const reader = page => page.getByRole('dialog')
const listed = async page => { await page.getByRole('button', { name: 'List', exact: true }).click(); return page }

test('people on a shared project are told that everyone can see the notes', { skip }, async () => {
  // The owner reads it beside the General memory switch.
  for (const [query, line] of [
    [{ shared: 1 }, 'Everyone here can see this project’s memory.'],
    [{ member: 'viewer' }, 'Everyone in this project can see them.'],
  ]) {
    const page = await memoryPage(query)
    await page.getByText('12 notes · 17 links').waitFor()
    await page.getByText(line).waitFor()
  }
})

test('the graph opens a note from the keyboard and closes back to it', { skip }, async () => {
  const page = await memoryPage()
  await page.getByText('12 notes · 17 links').waitFor()
  await page.getByRole('application').focus()
  await page.keyboard.press('ArrowRight')
  await page.keyboard.press('Enter')
  await reader(page).waitFor()
  await page.keyboard.press('Escape')
  await reader(page).waitFor({ state: 'detached' })
  assert.equal(await page.evaluate(() => document.activeElement.className), 'mg-graph-canvas')
})

test('a note shows its text, and its links lead to other notes and back', { skip }, async () => {
  const page = await listed(await memoryPage())
  await page.getByRole('button', { name: /Water twice a week/ }).click()
  const note = reader(page)
  await note.getByText('Tuesday and Friday').waitFor()
  assert.equal(await note.getByRole('heading', { name: 'Water twice a week, deeply' }).count(), 1)
  assert.equal(await note.locator('img').count(), 0)
  assert.equal(await note.getByText('topics:').count(), 0)
  await note.getByRole('link', { name: 'tomato bed' }).click()
  await note.getByRole('heading', { name: 'Tomatoes go against the south wall' }).waitFor()
  await note.getByRole('button', { name: 'Back to Water twice a week, deeply' }).click()
  await note.getByText('Tuesday and Friday').waitFor()
  await note.getByRole('button', { name: 'Discuss in a new chat' }).click()
  await note.waitFor({ state: 'detached' })
  assert.equal(await page.evaluate(() => window.discussed), '.mobius/memory/watering-days.md')
})

test('the graph takes the whole page, zooms, and its colours lead to topics', { skip }, async () => {
  const page = await memoryPage()
  const canvas = await page.getByRole('application').boundingBox()
  assert.deepEqual([canvas.x, canvas.width, canvas.y + canvas.height], [0, 1280, 860])
  assert.ok(canvas.height > 680, `the header leaves the graph ${canvas.height}px`)
  const picture = () => page.getByRole('application').evaluate(node => node.toDataURL())
  const whole = await picture()
  await page.getByRole('button', { name: 'Zoom out' }).click()
  await page.waitForTimeout(100)
  assert.notEqual(await picture(), whole)
  await page.getByRole('button', { name: 'Fit graph to view' }).click()
  await page.waitForTimeout(100)
  assert.equal(await picture(), whole)
  await page.getByRole('button', { name: /Map colors/ }).click()
  await page.getByRole('button', { name: 'Watering' }).click()
  await reader(page).getByRole('heading', { name: 'Watering' }).waitFor()
})

test('a note shows the notes around it, as far as asked', { skip }, async () => {
  const page = await listed(await memoryPage())
  await page.getByRole('button', { name: /The timer skips/ }).click()
  const note = reader(page)
  await note.getByRole('button', { name: 'Linked notes' }).click()
  await note.getByText('2 notes · 1 link').waitFor()
  await note.getByRole('button', { name: '2', exact: true }).click()
  await note.getByText('4 notes · 3 links').waitFor()
  await note.getByRole('application').focus()
  await page.keyboard.press('Escape')
  await note.waitFor({ state: 'detached' })
})

test('the list sorts by its columns', { skip }, async () => {
  const page = await listed(await memoryPage())
  const first = () => page.locator('.notes-list tbody tr').first().textContent()
  await page.getByRole('button', { name: 'Note', exact: true }).click()
  assert.match(await first(), /^Beans before tomatoes/)
  await page.getByRole('button', { name: 'Note', exact: true }).click()
  assert.match(await first(), /^We stopped growing kale/)
})

test('unsaved text in a note outlives its reader and the page, and saves to the note', { skip }, async () => {
  const page = await listed(await memoryPage())
  await page.getByRole('button', { name: /We stopped growing kale/ }).click()
  await reader(page).getByRole('button', { name: 'Edit' }).click()
  await reader(page).getByRole('textbox').press('Control+End')
  await page.keyboard.type('Maybe next year.')
  await reader(page).getByRole('button', { name: 'Close note' }).click()
  const row = page.getByRole('row', { name: /We stopped growing kale/ })
  assert.match(await row.textContent(), /Unsaved changes/)
  await page.getByRole('button', { name: 'Back to Settings' }).click()
  assert.match(await page.locator('[data-page="memory"]').textContent(), /Unsaved changes/)
  assert.doesNotMatch(await page.locator('[data-page="skills"]').textContent(), /Unsaved changes/)
  await page.locator('[data-page="memory"]').click()
  await listed(page)
  await row.click()
  await reader(page).getByRole('button', { name: 'Save', exact: true }).click()
  await reader(page).getByText('Saved', { exact: true }).waitFor()
  assert.match(await page.evaluate(() => window.saved['.mobius/memory/no-kale.md']), /topics: \[crops\][^]*not worth it\.\nMaybe next year\.$/)
})

test('without notes the page says so, and opens the overview to edit', { skip }, async () => {
  const page = await memoryPage({ notes: 0 })
  await page.getByRole('heading', { name: 'No linked notes yet' }).waitFor()
  await page.getByRole('button', { name: 'Open the overview' }).click()
  await reader(page).getByText('A small garden').waitFor()
  await reader(page).getByRole('button', { name: 'Edit' }).click()
  await reader(page).getByRole('textbox', { name: 'Overview' }).fill('Two people garden here.')
  await reader(page).getByRole('button', { name: 'Save', exact: true }).click()
  await reader(page).getByText('Saved', { exact: true }).waitFor()
  assert.equal(await page.evaluate(() => window.saved['.mobius/memory.md']), 'Two people garden here.')
})

test('on a phone the reader covers the page and nothing runs off the side', { skip }, async () => {
  const page = await memoryPage({ compact: 1 }, PHONE)
  await page.getByText('tap a note').waitFor()
  await page.getByRole('switch', { name: 'General memory' }).waitFor()
  await listed(page)
  await page.getByRole('button', { name: /The back beds/ }).click()
  const box = await page.locator('.note-reader__panel').boundingBox()
  assert.deepEqual([box.x, box.width, box.height], [0, 390, 844])
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390)
})

test('on a phone a wide table in a note scrolls on its own', { skip }, async () => {
  const page = await listed(await memoryPage({ compact: 1 }, PHONE))
  await page.getByRole('button', { name: /Beans before tomatoes/ }).click()
  await reader(page).getByRole('cell', { name: 'keep' }).waitFor()
  const over = selector => page.locator(selector).evaluate(node => node.scrollWidth - node.clientWidth)
  assert.equal(await over('.note-reader__scroll'), 0)
  assert.ok(await over('.file-document__table') > 0)
})

test('facts not filed yet can be read, and the owner has them filed now', { skip }, async () => {
  const page = await memoryPage({ waiting: 1 })
  await page.getByText('2 new facts become notes tonight').click()
  await page.getByText('The shed key hangs inside the pump house.').waitFor()
  await page.evaluate(() => { window.refuse = true })
  await page.getByRole('button', { name: 'Do it now' }).click()
  await page.getByRole('alert').getByText('Not now.').waitFor()
  await page.evaluate(() => { window.refuse = false })
  await page.getByRole('button', { name: 'Do it now' }).click()
  await page.getByText('2 new facts').waitFor({ state: 'detached' })
  const viewer = await memoryPage({ waiting: 1, member: 'viewer' })
  await viewer.getByText('2 new facts become notes tonight').waitFor()
  assert.equal(await viewer.getByRole('button', { name: 'Do it now' }).count(), 0)
})

test('a filing that failed says so, also when only chats were left to look through', { skip }, async () => {
  const chats = await memoryPage({ failed: 1 })
  await chats.getByText('couldn’t look through this project’s chats').waitFor()
  const facts = await memoryPage({ failed: 1, waiting: 1 })
  await facts.getByText('The last try didn’t work.').waitFor()
  assert.equal(await facts.getByText('couldn’t look through this project’s chats').count(), 0)
})

test('facts left out of the notes can be read with the reason', { skip }, async () => {
  const page = await memoryPage({ left: 1, compact: 1 }, PHONE)
  await page.getByText('2 saved facts recently left out of the notes').click()
  await page.getByText('A progress report that no later work needs.').waitFor()
  assert.equal(await page.locator('.notes-waiting li p').count(), 1)
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390)
})

test('a fact can be removed before it becomes a note, by whoever may edit', { skip }, async () => {
  const page = await memoryPage({ waiting: 1, compact: 1 }, PHONE)
  await page.getByText('2 new facts become notes tonight').click()
  const removes = page.getByRole('button', { name: 'Remove this fact' })
  await removes.nth(1).click()
  await page.getByRole('button', { name: 'Cancel' }).click()
  assert.equal(await removes.count(), 2)
  await page.evaluate(() => { window.refuse = true })
  await removes.nth(1).click()
  await page.getByRole('button', { name: 'Remove', exact: true }).click()
  await page.getByRole('alert').getByText('Not now.').waitFor()
  await page.evaluate(() => { window.refuse = false })
  await removes.nth(1).click()
  await page.getByRole('button', { name: 'Remove', exact: true }).click()
  await page.getByText('1 new fact becomes a note tonight').waitFor()
  assert.equal(await page.getByText('The shed key').count(), 0)
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390)
  const viewer = await memoryPage({ waiting: 1, member: 'viewer' })
  await viewer.getByText('2 new facts become notes tonight').click()
  await viewer.getByText('The shed key').waitFor()
  assert.equal(await viewer.getByRole('button', { name: 'Remove this fact' }).count(), 0)
})
