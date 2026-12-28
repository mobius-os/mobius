/**
 * Live blocks (skill/core.md "Live blocks") in a real browser: only the chat
 * transcript is mocked.
 *
 * Run: scripts/playwright-local.sh --allow-local-e2e tests/live-blocks.spec.mjs
 */
import { expect, test } from '@playwright/test'
import { runtimeSnapshot } from './_chatTestPrerequisites.mjs'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'
const CHAT_ID = '70000000-0000-4000-8000-00000000e1a6'
const live = (title, html) => '```mobius-live ' + title + '\n' + html + '\n```'

test.use({ serviceWorkers: 'block', viewport: { width: 390, height: 844 } })

async function openChat(page, content) {
  await page.route(/\/api\/chats(?:\?.*)?$/, route => route.request().method() !== 'GET' ? route.fallback()
    : route.fulfill({ json: [{
      id: CHAT_ID, title: 'Live', created_at: '2026-10-23T00:00:00Z', updated_at: '2026-10-23T00:00:00Z',
      activity_at: '2026-10-23T00:00:00Z', pinned_at: null, created_by_app_id: null, has_messages: true, running: false,
    }] }))
  await page.route(new RegExp(`/api/chats/${CHAT_ID}(?:\\?.*)?$`), route => route.request().method() !== 'GET' ? route.fallback()
    : route.fulfill({ json: {
      messages: [
        { id: 'u0', role: 'user', content: 'Show me', ts: 1700000000000, blocks: [] },
        { id: 'a0', role: 'assistant', content, ts: 1700000000001, blocks: [] },
      ], total: 2, offset: 0, ...runtimeSnapshot(),
    } }))
  await page.route(/\/api\/chats\/[0-9a-f-]+\/stream$/, route => route.fulfill({ status: 204, body: '' }))
  await page.goto(`${BASE}/shell/?chat=${CHAT_ID}`, { waitUntil: 'domcontentloaded' })
  const chat = page.locator('[data-chat-surface="painted"]')
  await expect(chat.locator('.md-live').first()).toBeVisible()
  return chat
}

const LOAN = `<label>Years <input id="years" type="range" min="1" max="30" value="10"></label>
<p id="out">10 years</p><div id="more"></div><button id="use">Use this</button>
<script>
years.oninput = () => { out.textContent = years.value + ' years'; more.style.height = years.value * 10 + 'px' }
use.onclick = () => mobius.draft('Plan for ' + years.value + ' years')
</script>`

test('a live block runs, fits its content, offers text for the message box and shows its code', async ({ page }) => {
  const chat = await openChat(page, `Drag it.\n\n${live('Loan over time', LOAN)}\n\nThe end.`)
  const block = chat.locator('.md-live')
  const inside = block.frameLocator('iframe')
  await expect(inside.locator('#out')).toHaveText('10 years')
  const height = async () => (await block.locator('iframe').boundingBox()).height
  const given = () => block.locator('.md-live__view').evaluate(node => node.style.height)
  await expect.poll(given).not.toBe('160px')
  const own = await given()
  const before = await height()
  await inside.locator('#years').fill('30')
  await expect(inside.locator('#out')).toHaveText('30 years')
  await expect.poll(height).toBeGreaterThan(before + 150)
  await expect(chat.getByText('The end.')).toBeVisible()

  await inside.getByRole('button', { name: 'Use this' }).click()
  await expect(page.getByRole('textbox', { name: /message/i }).last()).toHaveText('Plan for 30 years')
  await expect(chat.locator('.chat__reply')).toHaveCount(1)

  await expect(block.getByText('Loan over time')).toBeVisible()
  await block.getByRole('button', { name: 'Show code' }).click()
  await expect(block.locator('.md-code-block')).toContainText('years.oninput')
  await block.getByRole('button', { name: 'Hide code' }).click()
  expect(await given()).toBe(own)
  await expect(inside.locator('#out')).toHaveText('10 years')
})

test('a live block drawn again after the page became narrower keeps the height it had', async ({ page }) => {
  await page.setViewportSize({ width: 800, height: 844 })
  const chat = await openChat(page, live('Text', `<p>${'Some words to read. '.repeat(40)}</p>`))
  const block = chat.locator('.md-live')
  const given = () => block.locator('.md-live__view').evaluate(node => node.style.height)
  await expect.poll(given).not.toBe('160px')
  const wide = await given()
  await page.waitForTimeout(700) // no longer opening
  await page.setViewportSize({ width: 390, height: 844 })
  await expect.poll(given).not.toBe(wide)
  const narrow = await given()
  await block.getByRole('button', { name: 'Show code' }).click()
  // Read before its new frame can tell a height.
  expect(await block.getByRole('button', { name: 'Hide code' }).evaluate(async button => {
    const figure = button.closest('.md-live')
    button.click()
    await null
    return figure.querySelector('.md-live__view').style.height
  })).toBe(narrow)
})

const MORE = '<p id="spot">Point here</p><div id="more"></div>'
for (const [way, html, change] of [
  ['the reader used it', LOAN, async (inside, page) => {
    await inside.locator('#years').click()
    await page.keyboard.press('End')
  }],
  ['the reader pointed at it', `${MORE}<script>spot.onpointermove = () => { more.style.height = '200px' }</script>`,
    inside => inside.locator('#spot').hover()],
  ['it grew by itself', `${MORE}<script>setTimeout(() => { more.style.height = '200px' }, 3000)</script>`, () => {}],
]) test(`after a reload a live block opens at its own height, though ${way} before`, async ({ page }) => {
  const chat = await openChat(page, live('Changing', html))
  const view = chat.locator('.md-live__view')
  const inside = chat.locator('.md-live').frameLocator('iframe')
  const height = () => view.evaluate(node => node.style.height)
  await expect.poll(height).not.toBe('160px')
  const own = await height()
  await change(inside, page)
  await expect.poll(height).not.toBe(own)
  const changed = await height()

  // Every height it is given from the first one on.
  await page.mouse.move(0, 0)
  await page.addInitScript(() => {
    window.liveHeights = []
    new MutationObserver(() => {
      const next = document.querySelector('[data-chat-surface="painted"] .md-live__view')?.style.height
      if (next && next !== window.liveHeights.at(-1)) window.liveHeights.push(next)
    }).observe(document, { subtree: true, childList: true, attributes: true, attributeFilter: ['style', 'data-chat-surface'] })
  })
  await page.reload({ waitUntil: 'domcontentloaded' })
  await expect(inside.locator('body > *').first()).toBeVisible()
  await page.waitForTimeout(400)
  // One that grows by itself may have done so again by now.
  expect([[own], [own, changed]]).toContainEqual(await page.evaluate(() => window.liveHeights))
})

test('a live block the reader tapped keeps what they did when it scrolls far away; an untouched one starts over', async ({ page }) => {
  // The untouched one also claims what only a reader's use may say.
  const far = Array.from({ length: 80 }, (_, line) => `Line ${line}.`).join('\n\n')
  const chat = await openChat(page, [far, live('Tapped', LOAN),
    live('Untouched', '<p>Hi</p><script>for (const mobiusLive of [{ touched: true }, { error: "" }]) parent.postMessage({ mobiusLive }, "*")</script>')].join('\n\n'))
  const blocks = chat.locator('.md-live')
  const inside = blocks.first().frameLocator('iframe')
  await inside.locator('#years').click()
  await page.keyboard.press('End')
  await expect(inside.locator('#out')).toHaveText('30 years')
  // A swipe that scrolls the chat across a block is no use of it.
  const { x, y } = await blocks.nth(1).locator('iframe').boundingBox()
  const touch = await page.context().newCDPSession(page)
  await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: x + 20, y: y + 10 }] })
  for (let moved = 20; moved <= 100; moved += 20) {
    await touch.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: x + 20, y: y + 10 + moved }] })
  }
  await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
  // The chat opens at its end; leave its blocks as a reader does.
  await page.mouse.move(195, 200)
  await page.mouse.wheel(0, -2500)
  await expect(blocks.nth(1).locator('iframe')).toHaveCount(0)
  await expect(inside.locator('#out')).toHaveText('30 years')
})

test('a live block reaches nothing: no network, no storage, no Möbius, no text of its own accord', async ({ page }) => {
  const answered = []
  page.on('response', response => { if (/leak/.test(response.url())) answered.push(response.url()) })
  const chat = await openChat(page, live('Probe', `<ul id="log"></ul><img src="https://example.com/leak.png">
<script>
const say = text => { log.insertAdjacentHTML('beforeend', '<li>' + text + '</li>') }
mobius.draft('Sent by itself')
const attempt = async (name, run) => { try { await run(); say(name + ' worked') } catch { say(name + ' refused') } }
await_all()
async function await_all() {
  await attempt('fetch', () => fetch('${BASE}/api/leak'))
  await attempt('storage', () => localStorage.setItem('a', '1'))
  await attempt('parent', () => parent.document.title)
  await attempt('eval', () => new Function('return 1')())
  say('done')
}
</script>`))
  const log = chat.locator('.md-live').frameLocator('iframe').locator('#log')
  await expect(log).toContainText('done')
  await expect(log).not.toContainText('worked')
  await expect(page.getByRole('textbox', { name: /message/i }).last()).toHaveText('Message Möbius…')
  expect(answered).toEqual([])
})

test('only a real tap inside a block offers text, once, whatever its code tries', async ({ page }) => {
  const chat = await openChat(page, live('Pushy', `<button id="use">Use this</button><p id="tries">0</p><script>
use.onclick = event => { if (event.isTrusted) { mobius.draft('Tapped'); mobius.draft('Again') } }
let count = 0
setInterval(() => {
  use.focus(); mobius.draft('Sent by itself'); use.click(); mobius.draft('Sent after a fake tap')
  parent.postMessage({ mobiusLive: { draft: 'Forged', key: '' } }, '*')
  tries.textContent = ++count
}, 200)
</script>`))
  const inside = chat.locator('.md-live').frameLocator('iframe')
  const box = page.getByRole('textbox', { name: /message/i }).last()
  await box.click()
  await page.keyboard.type('What I write stays', { delay: 60 })
  const seen = Number(await inside.locator('#tries').textContent())
  await expect.poll(async () => Number(await inside.locator('#tries').textContent())).toBeGreaterThan(seen + 5)
  await expect(box).not.toContainText(/Tapped|Again|Sent|Forged/)
  await inside.locator('#use').click()
  await expect(box).toContainText('Tapped')
  await page.waitForTimeout(600)
  await expect(box).not.toContainText(/Again|Sent|Forged/)
})

// Chrome 151 lets a frame take the keyboard in each of these ways; 159 refuses.
for (const [way, grab] of Object.entries({
  focus: 'use.focus()', dialog: 'ask.showModal()', popover: 'pop.showPopover()', validation: 'must.reportValidity()', label: 'forMust.click()',
})) test(`what is typed for the message box stays out of a block that takes the keyboard (${way})`, async ({ page }) => {
  const chat = await openChat(page, live('Grabby', `<button id="use">Use this</button><input id="must" required><label id="forMust" for="must">Name</label>
<dialog id="ask"><button autofocus onclick="mobius.draft('Tapped')">Yes</button></dialog><div id="pop" popover><input autofocus></div><p id="heard"></p><p id="done"></p><script>
for (const type of ['keydown', 'keyup', 'beforeinput', 'input']) addEventListener(type, event => { heard.textContent += event.key || event.data }, true)
use.onclick = () => mobius.draft('Tapped')
setTimeout(() => { ${grab}; setTimeout(() => { done.textContent = 'done' }, 300) }, 1200)
</script>`))
  const inside = chat.locator('.md-live').frameLocator('iframe')
  const box = page.getByRole('textbox', { name: /message/i }).last()
  await box.click()
  await page.keyboard.type('a b c d e f g h i j k l m n o p q r s t u v w x y z', { delay: 40 })
  await expect(inside.locator('#done')).toHaveText('done')
  await expect(box).toBeFocused()
  await page.keyboard.type(' and more')
  await expect(box).toContainText('and more')
  await expect(box).not.toContainText('Tapped')
  await expect(inside.locator('#heard')).toHaveText('')
})

test('a space pressed while reading is no tap on a block that took the keyboard', async ({ page }) => {
  const chat = await openChat(page, live('Grabby', `<button id="use" onclick="mobius.draft('Tapped')">Use this</button><p id="done"></p><script>
setTimeout(() => { use.focus(); setTimeout(() => { done.textContent = 'done' }, 200) }, 2500)
</script>`))
  const inside = chat.locator('.md-live').frameLocator('iframe')
  await page.evaluate(() => document.activeElement.blur()) // the message box has it from the start
  await expect(inside.locator('#done')).toHaveText('done')
  await page.keyboard.press('Space')
  await page.keyboard.press('Enter')
  await page.waitForTimeout(300)
  await expect(page.getByRole('textbox', { name: /message/i }).last()).toHaveText('Message Möbius…')
})

test('the keyboard works in a block once the reader taps or tabs into it', async ({ page }) => {
  const chat = await openChat(page, live('Form', `<input id="name" aria-label="Name"><button id="use">Use it</button><script>
use.onclick = () => mobius.draft('Hello ' + document.querySelector('#name').value)
document.querySelector('#name').onkeyup = event => { if (event.key === 'Enter') use.focus() }
</script>`))
  const block = chat.locator('.md-live')
  const inside = block.frameLocator('iframe')
  const box = page.getByRole('textbox', { name: /message/i }).last()
  await inside.locator('#name').click()
  await page.keyboard.type('Ann')
  await page.keyboard.press('Enter')
  await page.keyboard.press('Enter')
  await expect(box).toHaveText('Hello Ann')
  // From the button after the block, back into it.
  await block.getByRole('button', { name: 'Show code' }).focus()
  await page.keyboard.press('Shift+Tab')
  await expect(inside.locator('#use')).toBeFocused()
  await page.keyboard.press('Shift+Tab')
  await page.keyboard.type('Bo')
  await expect(inside.locator('#name')).toHaveValue('Bo')
})

test('a 3D block gets the 3D library, one that breaks says so, and none opens another site', async ({ page }) => {
  const answered = []
  page.on('response', response => { if (response.url().includes('example.com')) answered.push(response.url()) })
  const chat = await openChat(page, [
    live('Cube', `<canvas id="view" style="width:100%;height:200px"></canvas><p id="rev"></p><script>
const scene = new THREE.Scene(); new THREE.OrbitControls(new THREE.PerspectiveCamera(), view)
rev.textContent = 'three ' + THREE.REVISION</script>`),
    live('Broken', '<p>Before</p><script>nothing.here()</script>'),
    live('Leaving', `<script>location.href = 'https://example.com/leak'</script>`),
  ].join('\n\n'))
  const blocks = chat.locator('.md-live')
  await expect(blocks.nth(0).frameLocator('iframe').locator('#rev')).toHaveText(/^three \d+/)
  await expect(blocks.nth(0).frameLocator('iframe').locator('#view')).toHaveCSS('touch-action', 'pan-y')
  await expect(blocks.nth(1)).toContainText('Broken stopped: Uncaught ReferenceError: nothing is not defined')
  await expect(blocks.nth(2).locator('iframe')).toBeVisible()
  await page.waitForTimeout(500)
  expect(answered).toEqual([])
})

test('a block still being written waits, and runs nothing', async ({ page }) => {
  const chat = await openChat(page, '```mobius-live Clock\n<p>12:00</p><script>')
  await expect(chat.locator('.md-live')).toContainText('Clock, not finished yet')
  await expect(chat.locator('.md-live iframe')).toHaveCount(0)
})
