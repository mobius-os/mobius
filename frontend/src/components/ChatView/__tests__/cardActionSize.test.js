// Card action buttons share one size (index.css --card-action-*), the
// question block's Submit: drawn 36px tall, with a tap area that reaches past
// the drawn edge on a touch screen so a thumb still gets 44px. Measured as
// Chromium lays the shell's own stylesheets out, at a fine and a coarse
// pointer, rather than read from the CSS text.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'

const root = resolve(import.meta.dirname, '../../../..')
const STYLES = [
  'index.css',
  'components/ChatView/QuestionCard.css',
  'components/ChatView/OwnerRequestsPanel.css',
  'components/ChatView/SecureInputCard.css',
  'components/ChatView/SideQuestionCard.css',
]
const { skip, launch } = await findChromium('the card action size test')
let browser, css, viteCache

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'card-action-vite-'))
  const vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'),
    server: { middlewareMode: true, hmr: false }, appType: 'custom', logLevel: 'error' })
  try {
    const sheets = await Promise.all(STYLES.map(file => vite.ssrLoadModule(`/src/${file}?inline`)))
    css = sheets.map(sheet => sheet.default).join('\n')
  } finally {
    await vite.close()
  }
  browser = await launch()
})

after(async () => {
  await browser?.close()
  if (viteCache) await rm(viteCache, { recursive: true, force: true })
})

// One card of each kind, each action alone at the end of its row, in a
// 360px column so a stretched button would show, spaced as cards are so one
// card's tap band never reaches into the next.
const CARDS = `
  <div class="qcard" style="width:360px"><button id="qcard-submit" class="qcard__submit">Submit</button></div>
  <div class="qcard owner-requests" style="width:360px">
    <div class="owner-requests__foot"><button id="block-submit" class="qcard__submit">Submit</button></div>
  </div>
  <form class="secure-card" style="width:360px"><div class="secure-card__actions">
    <button id="secure-cancel" class="secure-card__cancel" type="button">Cancel</button>
    <button id="secure-submit" class="secure-card__submit" type="submit">Save</button></div></form>
  <div class="side-question" style="width:360px"><div class="side-question__actions">
    <button id="side-button" class="side-question__button">Close</button></div></div>`

async function open({ coarse }) {
  const context = await browser.newContext({ viewport: { width: 412, height: 900 }, hasTouch: coarse })
  const page = await context.newPage()
  await page.setContent(`<!doctype html><html data-theme="light"><head>
    <style>:root { --font: Arial, sans-serif; --text: #222; --bg: #fff; --surface: #fff; --surface-2: #ececec; --border: #ccc; --muted: #777; }</style><style>${css}</style></head>
    <style>body > * { margin-bottom: 24px; }</style>
    <body style="margin:0;padding:24px">${CARDS}</body></html>`)
  return { page, close: () => context.close() }
}

// The drawn box, and the tap area: how far above and below it (at the
// horizontal centre, in quarter pixels) a tap still lands on the button.
const measure = (page, id) => page.evaluate(id => {
  const button = document.getElementById(id)
  const box = button.getBoundingClientRect()
  const x = box.left + box.width / 2
  const hits = y => button.contains(document.elementFromPoint(x, y))
  let top = box.top, bottom = box.bottom
  while (top > box.top - 12 && hits(top - 0.25)) top -= 0.25
  while (bottom < box.bottom + 12 && hits(bottom + 0.25)) bottom += 0.25
  return {
    height: box.height, width: box.width,
    parentWidth: button.parentElement.getBoundingClientRect().width, tap: bottom - top,
  }
}, id)

// A filled button's ::after band reaches --card-action-touch-reach past it.
const FILLED = ['secure-submit']
// Outlined buttons: their ::after band is placed from the padding box, inside
// the 1px border, so it reaches one border further (index.css
// --card-action-outlined-reach) for a touch to get 44px, not 42px.
const OUTLINED = ['qcard-submit', 'block-submit', 'secure-cancel', 'side-button']

async function checkActions(ids) {
  for (const coarse of [false, true]) {
    const { page, close } = await open({ coarse })
    try {
      for (const id of ids) {
        const m = await measure(page, id)
        // A label line may round the box up by a fraction of a pixel.
        assert.ok(m.height >= 36 && m.height < 36.5, `${id} is drawn at the card action height, not ${m.height}`)
        // A touch gets 44px; a mouse gets the drawn button and nothing more
        // (to the quarter-pixel step the scan resolves).
        if (coarse) assert.ok(m.tap >= 43.5 && m.tap <= 45, `${id} taps over ${m.tap}px on touch`)
        else assert.ok(m.tap <= m.height + 1, `${id} taps over ${m.tap}px with a mouse`)
      }
    } finally { await close() }
  }
}

test('a filled card action is drawn 36px tall and gets a 44px tap area only on touch', { skip }, () => checkActions(FILLED))
test('outlined card actions also get a 44px tap area on touch, not 42px', { skip }, () => checkActions(OUTLINED))

test('the side question buttons sit at the trailing edge on a phone rather than spanning the card', { skip }, async () => {
  const { page, close } = await open({ coarse: true })
  try {
    const m = await measure(page, 'side-button')
    assert.ok(m.width < m.parentWidth / 2, 'the button is sized to its label, not the card')
  } finally { await close() }
})
