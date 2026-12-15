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

for (const { name, down, resumeAfter } of timings) {
  test(`a reply interrupted by a restart is drawn once (${name})`, { skip }, async () => {
    const page = await shell.browser.newPage({ viewport: { width: 1280, height: 900 } })
    const errors = []
    // The dev server's own reload socket can close under load; it is not the app's.
    page.on('pageerror', error => { if (!/WebSocket closed without opened/.test(error.message)) errors.push(error.message) })
    try {
      await page.goto(`${shell.origin}/shell/?chat=restart&down=${down}&resumeAfter=${resumeAfter}`)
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
      const copies = await page.evaluate(() => window.copies())
      assert.deepEqual(copies.marks, [1, 1, 1], `each interrupted paragraph is drawn once: ${JSON.stringify(copies)}`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}
