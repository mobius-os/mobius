// Opening a chat shows its finished replies as they stay: the real App runs in
// Chromium over an in-page fake backend (quietReply.fixture.jsx) whose reply
// got another agent's message and a helper's result. The chat's activity read
// places both.
// - read with the chat, it is there when the chat appears, so nothing moves;
// - answered late, it still changes nothing on the block's line.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'quietReply.fixture.jsx', 'the mounted chat-opening test')
const { skip } = shell

// Every frame from the first the chat is visible in: each row's place, and the block's words.
const record = () => {
  window.frames = []
  const frame = () => {
    const list = [...document.querySelectorAll('.chat__list')].find(node => node.querySelector('.chat__reply-fold')
      && node.checkVisibility({ visibilityProperty: true, opacityProperty: true }))
    if (list) window.frames.push({
      line: list.querySelector('.chat__reply-fold .chat__activity-label-text').textContent,
      rows: [...list.children].filter(row => row.offsetHeight).map(row => Math.round(row.getBoundingClientRect().top)).join(),
    })
    requestAnimationFrame(frame)
  }
  requestAnimationFrame(frame)
}

for (const viewport of [{ width: 1280, height: 900 }, { width: 426, height: 860 }]) {
  const open = async query => {
    const page = await shell.browser.newPage({ viewport })
    await page.addInitScript(record)
    await page.goto(`${shell.origin}/shell/?chat=quiet&state=done&cut=6&by=agent${query}`)
    await page.locator('.chat__reply-fold:visible').first().waitFor({ timeout: 60000 })
    await page.getByText('Checking the header').first().waitFor({ state: 'attached', timeout: 30000 })
    await settled(page)
    const frames = await page.evaluate(() => window.frames)
    await page.close()
    return frames
  }

  test(`what the activity read places is there when the chat appears (${viewport.width}px)`, { skip }, async () => {
    const frames = await open('')
    assert.deepEqual([...new Set(frames.map(frame => frame.rows))], [frames.at(-1).rows], 'no row moves')
  })

  test(`a late activity read leaves the block's line as it was (${viewport.width}px)`, { skip }, async () => {
    const frames = await open('&activity=1500')
    assert.deepEqual([...new Set(frames.map(frame => frame.line))], ['Worked for 2 min · 11 steps'])
  })
}
