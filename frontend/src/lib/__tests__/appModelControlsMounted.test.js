// Presses on the model controls an app opens, in Chromium
// (appModelControls.fixture.jsx). The app chooses when the sheet appears and
// where its own button sits, and every control saves on one tap.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('appModelControls.fixture.jsx')
const viewport = { width: 390, height: 720 }
const ASLEEP_MS = 1000
const saves = page => page.evaluate(() => window.saves)
const pause = ms => new Promise(done => setTimeout(done, ms))
const earlier = page => page.getByRole('button', { name: 'Use Example Lab earlier' })
const awake = page => page.waitForFunction(() => document.querySelector('.app-model-controls section') && !document.querySelector('.app-model-controls [inert]'))

async function middle(locator) {
  const box = await locator.boundingBox()
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 }
}

/** A page whose app button sits exactly where the sheet will draw `control`. */
async function buttonUnder(control) {
  const probe = await open({}, { viewport, reducedMotion: 'reduce' })
  await probe.getByText('App button').click()
  await awake(probe)
  const at = await middle(control(probe))
  await probe.close()
  return { page: await open(at, { viewport, reducedMotion: 'reduce' }), at }
}

test('tapping the app\'s button twice, or again and again, never reaches a control under it', { skip }, async () => {
  const { page, at } = await buttonUnder(earlier)
  await page.mouse.dblclick(at.x, at.y)
  await page.getByRole('dialog').waitFor()
  for (let tap = 0; tap < 4; tap += 1) { await pause(400); await page.mouse.click(at.x, at.y) }
  assert.deepEqual(await saves(page), [])
  await page.getByText('Wait a second, then tap again.').waitFor()
  // Left alone for a moment, the same spot answers.
  await awake(page)
  assert.deepEqual(await middle(earlier(page)), at, 'the hint moves no control')
  await page.mouse.click(at.x, at.y)
  await page.waitForFunction(() => window.saves.length === 1)
  assert.deepEqual((await saves(page))[0].background_agents.providers.map(({ provider }) => provider).slice(0, 3), ['app-52', 'claude', 'codex'])
})

test('a press begun before the controls wake does nothing, however long it is held', { skip }, async () => {
  const { page, at } = await buttonUnder(earlier)
  await page.mouse.click(at.x, at.y)
  await page.getByRole('dialog').waitFor()
  await page.mouse.down()
  await awake(page)
  await page.mouse.up()
  await pause(100)
  assert.deepEqual(await saves(page), [])
})

test('controls that load late wait from when they appear', { skip }, async () => {
  const page = await open({ slow: 1 }, { viewport, reducedMotion: 'reduce' })
  await page.getByText('App button').click()
  await page.getByText('Loading…').waitFor()
  await pause(ASLEEP_MS + 200)
  await page.evaluate(() => window.load())
  await earlier(page).waitFor({ state: 'attached' })
  const at = await middle(page.locator('[aria-label="Use Example Lab earlier"]'))
  await page.mouse.click(at.x, at.y)
  await pause(100)
  assert.deepEqual(await saves(page), [])
})

test('no control moves once awake, however late the saved picker choices load', { skip }, async () => {
  const page = await open({ slow: 'choices' }, { viewport, reducedMotion: 'reduce' })
  await page.getByText('App button').click()
  await page.getByRole('dialog').waitFor()
  await pause(ASLEEP_MS + 200)
  await page.evaluate(() => window.load())
  await page.getByText('Extra 6').waitFor()
  const at = await middle(page.locator('[aria-label="Use Example Lab earlier"]'))
  assert.equal(await page.locator('.app-model-controls [inert]').count(), 1, 'the list that just grew is asleep')
  await awake(page)
  assert.deepEqual(await middle(earlier(page)), at)
})

test('saved picker choices that cannot be read leave the background controls usable', { skip }, async () => {
  const page = await open({ fails: 'choices' }, { viewport, reducedMotion: 'reduce' })
  await page.getByText('App button').click()
  await page.getByText('Could not load which models are shown. Try again later.').waitFor()
  await awake(page)
  await earlier(page).click()
  await page.waitForFunction(() => window.saves.length === 1)
  const reads = await page.evaluate(() => window.reads)
  await pause(500)
  assert.equal(await page.evaluate(() => window.reads), reads, 'it does not keep asking')
})

for (const fails of ['models', 'choices', 'settings']) {
  test(`no control moves once awake when the ${fails} cannot be read at first`, { skip }, async () => {
    const page = await open({ fails, recovers: 1 }, { viewport, reducedMotion: 'reduce' })
    const late = async () => {
      await pause(ASLEEP_MS + 500)
      await page.evaluate(() => window.load())
      await pause(ASLEEP_MS + 500)
      assert.deepEqual(await page.evaluate(() => window.jumps), [])
    }
    await page.getByText('App button').click()
    await awake(page)
    await late()
    // The connection returns while the sheet is open.
    await page.evaluate(() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')) })
    await earlier(page).waitFor()
    await late()
  })

  test(`no control moves once awake when the ${fails} could not be read and the sheet is opened again`, { skip }, async () => {
    const page = await open({ fails, recovers: 1 }, { viewport, reducedMotion: 'reduce' })
    await page.getByText('App button').click()
    await awake(page)
    await page.getByRole('button', { name: 'Close' }).click()
    await page.getByText('App button').click()
    await pause(ASLEEP_MS + 500)
    await page.evaluate(() => window.load())
    await earlier(page).waitFor()
    await pause(ASLEEP_MS + 500)
    assert.deepEqual(await page.evaluate(() => window.jumps), [])
  })
}

test('once awake, several switches flip in a row, and a tap beside the sheet closes it', { skip }, async () => {
  const page = await open({}, { viewport, reducedMotion: 'reduce' })
  await page.getByText('App button').click()
  // A second tap beside the sheet is no reason to close what just opened.
  await page.mouse.click(5, 5)
  assert.equal(await page.getByRole('dialog').count(), 1)
  await awake(page)
  for (const name of ['GLM', 'My tuned model']) await page.getByRole('switch', { name }).click()
  await page.waitForFunction(() => window.saves.length === 2)
  await page.mouse.click(5, 5)
  await page.getByRole('dialog').waitFor({ state: 'detached' })
})
