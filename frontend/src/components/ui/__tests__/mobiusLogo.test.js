// A page newer than the service worker in charge, while Möbius restarts: the
// exact logo cannot be fetched and only the plain name is saved.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from '../../ChatView/__tests__/mountedShellHarness.js'

const shell = await mountedShell(() => '../../ui/__tests__/mobiusLogo.fixture.jsx', 'the logo test')
const { skip } = shell

async function logo({ exact, saved }) {
  const context = await shell.browser.newContext()
  try {
    const page = await context.newPage()
    await page.route(/\/moebius\.png/, route => (
      (new URL(route.request().url()).search ? exact : saved) ? route.continue() : route.abort('connectionrefused')))
    await page.goto(`${shell.origin}/shell/`)
    await page.waitForFunction(() => {
      const image = document.querySelector('.logo')
      return image?.complete && (image.naturalWidth > 0 || image.style.visibility === 'hidden')
    }, null, { timeout: 30000 })
    return await page.evaluate(() => {
      const image = document.querySelector('.logo')
      const { pathname, search } = new URL(image.src)
      return { asked: pathname + search, drawn: image.naturalWidth > 0, visible: image.style.visibility !== 'hidden', width: image.offsetWidth }
    })
  } finally { await context.close() }
}

test('the logo is the exact version when the server answers', { skip }, async () => {
  assert.deepEqual(await logo({ exact: true, saved: true }), { asked: '/moebius.png?v=new', drawn: true, visible: true, width: 76 })
})

test('with the server away the saved logo is drawn instead of a broken picture', { skip }, async () => {
  assert.deepEqual(await logo({ exact: false, saved: true }), { asked: '/moebius.png', drawn: true, visible: true, width: 76 })
})

test('with no copy at all its space stays empty', { skip }, async () => {
  const shown = await logo({ exact: false, saved: false })
  assert.deepEqual([shown.drawn, shown.visible, shown.width], [false, false, 76])
})
