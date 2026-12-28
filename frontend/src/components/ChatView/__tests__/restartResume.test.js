// A reply that is streaming when the platform restarts is drawn once after
// the restart: the interrupted reply as saved, then the resumed run as its own
// reply. The real App runs in Chromium over an in-page fake backend
// (restartResume.fixture.jsx) that replays the server's restart: the pause
// marker, both streams dropped, the server down, a new boot, and the resumed
// run, at several timings.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'restartResume.fixture.jsx', 'the mounted restart-resume test')
const { skip } = shell

const timings = [
  { name: 'resumes as the server returns', down: 1500, resumeAfter: 0 },
  { name: 'resumes a while after the server returns', down: 800, resumeAfter: 4000 },
  { name: 'after a long outage', down: 6000, resumeAfter: 500 },
]

// Open the fixture, restart while the reply streams, and let the run resume.
async function throughRestart(page, query) {
  await page.goto(`${shell.origin}/shell/?chat=restart&${query}`)
  await page.waitForSelector('.chat__list .chat__reply', { timeout: 60000 })
  await settled(page)
  await page.evaluate(() => window.streamOld())
  await page.waitForFunction(() => document.body.textContent.includes(window.OLD_MARK), null, { timeout: 30000 })
  await settled(page)
  await page.evaluate(() => window.restart())
  await page.waitForFunction(() => window.resumedStreamOpen, null, { timeout: 60000 })
  await page.evaluate(() => window.streamNew())
  await page.waitForFunction(() => window.copies().resumed, null, { timeout: 60000 })
  await settled(page)
}

for (const { name, down, resumeAfter } of timings) {
  test(`a reply interrupted by a restart is drawn once (${name})`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport: { width: 1280, height: 900 } })
    const errors = []
    // The dev server's own reload socket can close under load; it is not the app's.
    page.on('pageerror', error => { if (!/WebSocket closed without opened/.test(error.message)) errors.push(error.message) })
    try {
      await throughRestart(page, `down=${down}&resumeAfter=${resumeAfter}`)
      const copies = await page.evaluate(() => window.copies())
      assert.deepEqual(copies.marks, [1, 1, 1], `each interrupted paragraph is drawn once: ${JSON.stringify(copies)}`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}

test('a helper the restart interrupted is drawn once, inside the one restart notice', { skip }, async () => {
  const page = await shell.browser.newPage({ viewport: { width: 1280, height: 900 } })
  try {
    await throughRestart(page, 'down=1500&resumeAfter=500&helper=1')
    await page.evaluate(() => window.finishNew())
    await page.waitForSelector('.chat__recovery-events, .chat__marker', { timeout: 30000 })
    await settled(page)
    const notice = page.locator('.chat__marker', { hasText: '1 helper interrupted' })
    assert.equal(await notice.count(), 1)
    assert.equal(await page.locator('.chat__marker').count(), 1, 'the pause has no line of its own')
    assert.equal(await page.getByText('Check the nesting notes').count(), 0, 'the helper waits inside the notice')
    await notice.locator('.chat__marker-header').click()
    assert.equal(await notice.getByText('Check the nesting notes').count(), 1)
    assert.equal(await page.getByText('Check the nesting notes').count(), 1)
  } finally {
    await page.close()
  }
})
