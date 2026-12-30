// Download in the full-size viewer, in Chromium: only a real browser applies
// the page's request rule, which refuses to fetch a blob: or data: address.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { mountedShell } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'imageDownload.fixture.jsx', 'the mounted picture download test')
// Bytes past 2 MB, the longest address Chromium passes around as an address.
const large = Buffer.alloc(3 * 1024 * 1024, 'picture')

test('a picture saves under its own name, wherever its address was made', { skip: shell.skip }, async () => {
  const context = await shell.browser.newContext({ acceptDownloads: true })
  try {
    const page = await context.newPage()
    await page.route('**/api/chats/c1/media/served.png*', route => route.fulfill({ contentType: 'image/png', body: large }))
    await page.goto(`${shell.origin}/shell/`)
    await page.waitForFunction(() => document.querySelector('meta[http-equiv]'))
    const data = `data:image/png;base64,${large.toString('base64')}`
    const blob = await page.evaluate(size => URL.createObjectURL(new Blob(['picture'.repeat(size).slice(0, size)], { type: 'image/png' })), large.length)
    for (const [picture, name] of [
      [{ src: data, alt: 'Before', reference: { kind: 'file', src: '/data/my work/posted.png' } }, 'posted.png'],
      [{ src: blob, alt: 'attached.png' }, 'attached.png'],
      [{ src: '/api/chats/c1/media/served.png?token=T', alt: 'Served' }, 'served.png'],
    ]) {
      await page.evaluate(opened => window.open(opened), picture)
      const [download] = await Promise.all([
        page.waitForEvent('download', { timeout: 10000 }),
        page.getByRole('button', { name: 'Save image' }).click(),
      ])
      assert.equal(download.suggestedFilename(), name)
      assert.ok((await readFile(await download.path())).equals(large), name)
    }
  } finally { await context.close() }
})
