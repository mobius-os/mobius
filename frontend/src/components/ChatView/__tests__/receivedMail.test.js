// A message from another agent shows in the reply that received it and never
// moves what is on screen: an idle chat draws nothing until the next turn, a
// reply shows it at its start and keeps it there as it ends, and one that comes
// mid-paragraph shows after that paragraph.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const shell = await mountedShell(() => 'ownerBlockRestart.fixture.jsx', 'received messages')
const WORDS = 'More words about the notes and what changed in them. '.repeat(4)

/** Drive one chat with an open question on a phone, the reader at its end. */
async function withChat(drive) {
  const context = await shell.browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })
  try {
    const page = await context.newPage()
    await page.goto(`${shell.origin}/shell/?chat=restart&items=1`)
    await page.waitForSelector('[data-request-id]', { timeout: 60000 })
    await settled(page)
    await page.evaluate(() => {
      window.scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility())
      window.scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: 9999, bubbles: true }))
      window.scroller.scrollTop = window.scroller.scrollHeight
    })
    await settled(page)
    await drive({
      async turn(name, value) {
        await page.evaluate(([step, arg]) => window.turn[step](arg), [name, value])
        await settled(page)
      },
      // Where everything drawn is, and the last reply's parts in order.
      look: () => page.evaluate(() => ({
        places: [...window.scroller.querySelectorAll('.chat__list > li')].map(row => Math.round(row.getBoundingClientRect().top)),
        mail: window.scroller.querySelectorAll('.chat__peer-tool, .chat__activity').length,
        reply: [...[...window.scroller.querySelectorAll('.chat__reply-rows')].at(-1).querySelectorAll('.chat__peer-tool, .chat__activity, .chat__text p, .chat__text .md-paragraph')]
          .map(part => (part.matches('.chat__peer-tool, .chat__activity') ? 'mail' : 'text')).filter((part, at, all) => part !== all[at - 1]),
      })),
    })
  } finally {
    await context.close()
  }
}
const mounted = (name, drive) => test(name, { skip: shell.skip, timeout: 120000 }, () => withChat(drive))

mounted('messages for an idle chat move nothing, and show in the reply that receives them', async ({ turn, look }) => {
  const before = await look()
  await turn('mail', 'one')
  await turn('mail', 'two')
  assert.deepEqual(await look(), before)
  await turn('start', 'run-1')
  await turn('text', WORDS)
  assert.deepEqual((await look()).reply, ['mail', 'text'])
  await turn('end')
  assert.deepEqual((await look()).reply, ['mail', 'text'], 'it stays where it was as the reply ends')
})

mounted('a message as a turn starts keeps its place through that reply', async ({ turn, look }) => {
  await turn('start', 'run-1')
  await turn('mail', 'one')
  await turn('text', WORDS)
  assert.deepEqual((await look()).reply, ['mail', 'text'])
  await turn('end')
  assert.deepEqual((await look()).reply, ['mail', 'text'])
})

mounted('a message mid-paragraph shows after it, never above words already read', async ({ turn, look }) => {
  await turn('start', 'run-1')
  await turn('text', WORDS)
  const before = await look()
  await turn('mail', 'one')
  assert.deepEqual(await look(), before, 'nothing moves while the paragraph is still being written')
  await turn('text', `${WORDS}\n\nThe next paragraph.`)
  assert.deepEqual((await look()).reply, ['text', 'mail', 'text'])
})
