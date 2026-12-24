// Pressing Resume never moves the text the reader is looking at. The accepted
// Resume replaces its recovery card with a shorter notice line; a reader
// holding a position at the tail must not see the browser clamp the text
// down. The real App runs in Chromium over an in-page fake backend
// (resumeReadingPosition.fixture.jsx); every painted frame is sampled.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'resumeReadingPosition.fixture.jsx', 'the mounted Resume reading-position test')

test('Resume keeps the reader\'s paragraph still in every painted frame', { skip: shell.skip }, async () => {
  const page = await shell.browser.newPage({ viewport: { width: 1512, height: 911 } })
  try {
    await page.goto(`${shell.origin}/shell/?chat=resume-reading`)
    const surface = page.locator('[data-chat-surface="painted"]')
    const resume = surface.getByRole('button', { name: 'Resume', exact: true })
    await resume.waitFor({ timeout: 60000 })
    await surface.getByRole('textbox', { name: 'Message Möbius…' }).fill('Unrelated draft for a later question')
    await surface.locator('input[data-attach="composer"]').setInputFiles({ name: 'draft-note.txt', mimeType: 'text/plain', buffer: Buffer.from('draft attachment') })
    await surface.getByRole('button', { name: 'Remove draft-note.txt' }).waitFor()
    await settled(page)

    // Resume in view at the tail, then a small wheel up: a reader's hold.
    await resume.evaluate(element => element.scrollIntoView({ block: 'center', behavior: 'instant' }))
    await surface.locator('.chat__scroll').hover()
    await page.mouse.wheel(0, -8)
    await settled(page)

    await page.evaluate(() => {
      window.paintedFrames = []
      window.sampling = true
      const sample = () => {
        const scroller = document.querySelector('[data-chat-surface="painted"] .chat__scroll')
        const anchor = [...scroller.querySelectorAll('p')].find(p => p.textContent.startsWith('Paragraph 28:'))
        window.paintedFrames.push({ top: scroller.scrollTop, height: scroller.scrollHeight, anchor: anchor?.getBoundingClientRect().top })
        if (window.sampling) requestAnimationFrame(sample)
      }
      requestAnimationFrame(sample)
    })
    await resume.click()
    await page.waitForFunction(() => window.resumeRequested)
    await settled(page)
    await page.evaluate(() => window.acknowledge())
    await page.waitForFunction(() => document.body.textContent.includes('Resumed manually'))
    await settled(page)
    const frames = await page.evaluate(() => { window.sampling = false; return window.paintedFrames })

    const [before] = frames
    assert.ok(Number.isFinite(before.anchor), 'the reader\'s paragraph is on screen')
    const moved = frames.filter(frame => Math.abs(frame.anchor - before.anchor) > 1)
    assert.deepEqual(moved, [], `the reader's paragraph stays at ${before.anchor}`)
  } finally {
    await page.close()
  }
})
