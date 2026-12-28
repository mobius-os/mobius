// The General memory switch on a project's Memory page, in Chromium
// (generalMemorySwitch.fixture.jsx).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('generalMemorySwitch.fixture.jsx')

async function memoryPage(query = {}, viewport = { width: 1280, height: 860 }) {
  const page = await open(query, { viewport, reducedMotion: 'reduce' })
  page.setDefaultTimeout(5000)
  await page.getByRole('heading', { name: 'Memory', exact: true }).waitFor()
  return page
}

test('it turns general memory off, and keeps the saved choice when a change fails', { skip }, async () => {
  const page = await memoryPage()
  const control = page.getByRole('switch', { name: 'General memory' })
  assert.equal(await control.getAttribute('aria-checked'), 'true')
  await page.getByText('General memory', { exact: true }).click()
  await page.getByText('Agents use only what’s in this project.').waitFor()
  assert.equal(await control.getAttribute('aria-checked'), 'false')
  await page.evaluate(() => { window.refuse = true })
  await control.click()
  await page.getByRole('alert').getByText('Not now.').waitFor()
  assert.equal(await control.getAttribute('aria-checked'), 'false')
})

test('a refresh that began before it was pressed does not bring the old choice back', { skip }, async () => {
  const page = await memoryPage()
  const control = page.getByRole('switch', { name: 'General memory' })
  await page.evaluate(() => { window.holdRefresh() })
  await control.click()
  await page.getByText('Agents use only what’s in this project').waitFor()
  await page.waitForFunction(() => !document.querySelector('[role="switch"]').disabled)
  await page.evaluate(async () => { window.release(); await new Promise(done => setTimeout(done, 200)) })
  assert.equal(await control.getAttribute('aria-checked'), 'false')
})

test('a shared project keeps it off, and a member is not shown it', { skip }, async () => {
  const shared = await memoryPage({ shared: 1 })
  const control = shared.getByRole('switch')
  assert.equal(await control.getAttribute('aria-checked'), 'false')
  assert.equal(await control.isDisabled(), true)
  await shared.getByText('Everyone here can see this project’s memory.').waitFor()
  for (const light of [0, 1]) {
    const page = await memoryPage({ shared: 1, ...(light && { light }) })
    const [track, row] = await page.evaluate(() => ['[role="switch"]', '.settings-list']
      .map(part => getComputedStyle(document.querySelector(part)).backgroundColor))
    assert.notEqual(track, row, light ? 'light' : 'dark')
  }
  const viewer = await memoryPage({ member: 'viewer' })
  await viewer.getByText('Notes agents add as they work here. Everyone in this project can see them.').waitFor()
  assert.equal(await viewer.getByRole('switch').count(), 0)
})

test('on a phone it fits the page', { skip }, async () => {
  const page = await memoryPage({ compact: 1 }, { width: 390, height: 844 })
  await page.getByRole('switch', { name: 'General memory' }).waitFor()
  assert.ok(await page.evaluate(() => { const s = document.querySelector('.settings'); return s.scrollWidth <= s.clientWidth }))
})
