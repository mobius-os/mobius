// "Add an existing chat" in Chromium (projectChatLinker.fixture.jsx): moving a
// chat out of another project asks first, in a question that belongs to the
// picker, and only chats the picker shows can be picked with the keyboard.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open: openPage } = await mountedFixture('projectChatLinker.fixture.jsx')

async function open() {
  const page = await openPage({}, { viewport: { width: 390, height: 800 } })
  const picker = async () => {
    await page.getByRole('button', { name: 'Add an existing chat' }).click()
    await page.getByRole('option', { name: /Trip budget/ }).waitFor()
  }
  return {
    page, picker,
    question: page.getByRole('alertdialog'),
    window: page.getByRole('dialog', { name: 'Add an existing chat' }),
    linked: () => page.evaluate(() => window.linked),
    focused: () => page.evaluate(() => document.activeElement.textContent),
  }
}

test('the Move question takes focus and answers, also after another question was once open', { skip }, async () => {
  const { page, picker, question, linked, focused } = await open()
  // An earlier question leaves its host in the page, which the picker blocks.
  await page.evaluate(() => window.askSomethingElse())
  await question.getByRole('button', { name: 'Cancel' }).click()
  await picker()
  for (const answer of ['Cancel', 'Move']) {
    await page.getByRole('option', { name: /Trip budget/ }).click()
    await question.getByText('It leaves Holidays.').waitFor()
    assert.equal(await focused(), 'Cancel')
    await question.getByRole('button', { name: answer }).click({ timeout: 5000 })
    await question.waitFor({ state: 'detached' })
    assert.deepEqual(await linked(), answer === 'Move' ? ['c1'] : [])
  }
  await page.getByRole('option', { name: /Trip budget/ }).getByText('Added').waitFor()
  await page.context().close()
})

test('Back answers the question first, then closes the picker, and moves nothing', { skip }, async () => {
  const { page, picker, question, window: dialog, linked } = await open()
  await picker()
  await page.keyboard.press('Enter')
  await question.waitFor()
  await page.evaluate(() => window.goBack())
  assert.equal(await question.count(), 0)
  assert.equal(await dialog.count(), 1)
  assert.equal(await page.evaluate(() => document.activeElement.getAttribute('aria-label')), 'Search your chats')
  await page.evaluate(() => window.goBack())
  assert.equal(await dialog.count(), 0)
  assert.deepEqual(await linked(), [])
  await page.context().close()
})

test('Enter picks only what is shown, and never while an input method is composing', { skip }, async () => {
  const { page, picker, linked } = await open()
  await picker()
  const field = page.getByRole('combobox')
  await field.fill('Seed')
  // The second is Safari's, sent once composing has ended.
  for (const composing of [{ isComposing: true }, { isComposing: false, keyCode: 229 }]) {
    await field.evaluate((node, init) => node.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, ...init })), composing)
  }
  assert.deepEqual(await linked(), [])
  // A refresh that fails leaves the chats it had, still shown and still usable.
  await page.evaluate(async () => { window.failList = true; await window.client.refetchQueries({ queryKey: ['projects', 'linkable-chats'] }) })
  assert.equal(await page.getByRole('option').count(), 1)
  // With none to show, there is nothing to pick.
  await page.evaluate(() => window.client.resetQueries({ queryKey: ['projects', 'linkable-chats'] }))
  await page.getByText('Your chats could not be loaded.').waitFor()
  assert.equal(await page.getByRole('option').count(), 0)
  assert.equal(await field.getAttribute('aria-activedescendant'), null)
  await field.press('Enter')
  assert.deepEqual(await linked(), [])
  await page.evaluate(async () => { window.failList = false; await window.client.refetchQueries({ queryKey: ['projects', 'linkable-chats'] }) })
  await page.getByRole('option').waitFor()
  await field.press('Enter')
  await page.waitForFunction(() => window.linked.length === 1)
  assert.deepEqual(await linked(), ['c2'])
  await page.context().close()
})
