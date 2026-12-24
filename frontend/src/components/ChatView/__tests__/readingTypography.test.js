// Desktop reading and drawer typography, as Chromium computes it. The shell's
// stylesheets go through the app's own Vite config (Tailwind and the desktop
// density step), so the sizes asserted here are the ones a desktop reader sees.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { createServer as createViteServer } from 'vite'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'
import { DESKTOP_DENSITY_CLASS } from '../../../lib/desktopDensity.js'

const root = resolve(import.meta.dirname, '../../../..')
const STYLES = [
  'index.css',
  'components/ChatView/ChatView.css',
  'components/ChatView/markdown.css',
  'components/ChatView/MarkdownComposer.css',
  'components/ui/IconStrip.css',
  'components/navigationIcons.css',
  'components/Drawer/Drawer.css',
]
const { skip, launch } = await findChromium('the reading typography test')
let browser, page, css, viteCache

before(async () => {
  if (skip) return
  viteCache = await mkdtemp(join(tmpdir(), 'reading-typography-vite-'))
  const vite = await createViteServer({ root, cacheDir: viteCache, configFile: resolve(root, 'vite.config.js'),
    server: { middlewareMode: true, hmr: false }, appType: 'custom', logLevel: 'error' })
  try {
    const sheets = await Promise.all(STYLES.map(file => vite.ssrLoadModule(`/src/${file}?inline`)))
    css = sheets.map(sheet => sheet.default).join('\n')
  } finally {
    await vite.close()
  }
  browser = await launch()
  page = await browser.newPage()
})

after(async () => {
  await browser?.close()
  if (viteCache) await rm(viteCache, { recursive: true, force: true })
})

const close = (actual, expected, label) =>
  assert.ok(Math.abs(actual - expected) < 0.005, `${label}: ${actual} is not ${expected}`)

const conversation = `
  <ul class="chat__list">
    <li class="chat__text chat__text--assistant"><p class="md-paragraph">A reply long enough to wrap across the reading column at desktop width.</p>
      <ul class="md-list"><li class="md-list-item">A list item</li></ul></li>
    <li class="chat__text chat__text--user">A message</li>
  </ul>
  <div class="chat__input chat__markdown-input"><div class="cm-editor"><div class="cm-scroller"><div class="cm-content">A draft</div></div></div></div>`

async function open({ width, theme = 'light' }) {
  await page.setViewportSize({ width, height: 900 })
  await page.setContent(`<!doctype html><html class="${DESKTOP_DENSITY_CLASS}" data-theme="${theme}"><head>
    <style>:root { --font: Arial, sans-serif; --text: #222; --bg: #fff; }</style><style>${css}</style></head><body>
    <div class="chat" id="shell">${conversation}</div>
    <div class="chat-embed"><div class="chat" id="embed">${conversation}</div></div>
    <nav class="drawer"><div class="drawer__row"><button class="drawer__item"><span class="drawer__item-text">Inbox</span></button></div>
      <div class="drawer__row drawer__row--active"><button class="drawer__item drawer__item--active"><span class="drawer__item-text">Inbox</span></button></div>
      <button class="drawer__item drawer__item--settings drawer__item--active"><span class="drawer__item-text">Settings</span></button></nav>
  </body></html>`)
}

const reading = chat => page.evaluate(id => {
  const scope = document.getElementById(id)
  const type = selector => {
    const style = getComputedStyle(scope.querySelector(selector))
    const size = parseFloat(style.fontSize)
    return { size, weight: style.fontWeight, leading: parseFloat(style.lineHeight) / size }
  }
  const list = scope.querySelector('.chat__list')
  return {
    assistant: type('.chat__text--assistant'),
    paragraph: type('.md-paragraph'),
    item: type('.md-list-item'),
    user: type('.chat__text--user'),
    composer: type('.chat__input'),
    scroller: type('.cm-scroller'),
    list: list.getBoundingClientRect().width,
    listMax: parseFloat(getComputedStyle(list).maxWidth),
  }
}, chat)

test('desktop shell chat reads and drafts at one regular size without widening the transcript', { skip }, async () => {
  await open({ width: 1440 })
  const shell = await reading('shell')
  // 16px source text renders at the dense desktop 14px on every reading surface.
  for (const surface of ['assistant', 'paragraph', 'item', 'user', 'composer', 'scroller']) {
    assert.equal(shell[surface].size, 14, surface)
    assert.equal(shell[surface].weight, '400', surface)
  }
  close(shell.paragraph.leading, 1.625, 'paragraph')
  close(shell.item.leading, 1.625, 'list item')
  close(shell.user.leading, 20 / 14, 'user')
  close(shell.scroller.leading, 24 / 14, 'composer')
  // The transcript keeps its 768px column, at desktop density, on a wide window.
  assert.equal(shell.listMax, 691)
  assert.equal(shell.list, shell.listMax)

  // An embedded chat keeps its own metrics even on a desktop-wide page.
  const embed = await reading('embed')
  close(embed.paragraph.leading, 1.7, 'embedded paragraph')
  close(embed.scroller.leading, 1.45, 'embedded composer')
  assert.ok(Math.abs(embed.user.leading - 20 / 14) >= 0.005, 'embedded user leading is unchanged')
})

test('phone chat keeps its existing reading metrics', { skip }, async () => {
  await open({ width: 390 })
  const phone = await reading('shell')
  close(phone.paragraph.leading, 1.7, 'paragraph')
  close(phone.item.leading, 1.7, 'list item')
  close(phone.scroller.leading, 1.45, 'composer')
  assert.notEqual(phone.user.size, 14)
})

test('dark desktop text uses native smoothing while phone and light keep grayscale', { skip }, async () => {
  const smoothing = () => page.evaluate(() => getComputedStyle(document.body).webkitFontSmoothing)
  await open({ width: 1440, theme: 'dark' })
  assert.equal(await smoothing(), 'auto')
  await open({ width: 1440, theme: 'light' })
  assert.equal(await smoothing(), 'antialiased')
  await open({ width: 390, theme: 'dark' })
  assert.equal(await smoothing(), 'antialiased')
})

test('drawer selection adds ink without moving glyphs or rows', { skip }, async () => {
  const drawer = () => page.evaluate(() => [...document.querySelectorAll('.drawer__item')].map(item => {
    const text = item.querySelector('.drawer__item-text')
    const style = getComputedStyle(text)
    return {
      weight: style.fontWeight,
      stroke: style.webkitTextStrokeWidth,
      textWidth: text.getBoundingClientRect().width,
      rowHeight: item.getBoundingClientRect().height,
    }
  }))
  await open({ width: 1440 })
  const [plain, active, settings] = await drawer()
  assert.equal(active.weight, '400')
  assert.equal(active.stroke, '0.6px')
  assert.equal(plain.stroke, '0px')
  // Every menu item marks selection the same way, on top of its own weight.
  assert.equal(settings.stroke, '0.6px')
  assert.equal(active.textWidth, plain.textWidth)
  assert.equal(active.rowHeight, plain.rowHeight)

  // Phone selection reads as bold the same way, so the title keeps its width.
  await open({ width: 390 })
  const [phonePlain, phoneActive, phoneSettings] = await drawer()
  assert.equal(phoneActive.weight, '400')
  assert.equal(phoneActive.stroke, '0.6px')
  assert.equal(phonePlain.stroke, '0px')
  assert.equal(phoneSettings.stroke, '0.6px')
  assert.equal(phoneActive.textWidth, phonePlain.textWidth)
})

test('drawer rows and section headings start their labels on one line', { skip }, async () => {
  const icon = (size, className = '') => `<svg class="${className}" width="${size}" height="${size}" viewBox="0 0 24 24"><path d="M2 2h20v20H2z"/></svg>`
  for (const width of [390, 1440]) {
    await open({ width })
    const starts = await page.evaluate(html => {
      document.querySelector('.drawer').innerHTML = html
      return [...document.querySelectorAll('[data-label]')].map(label => Math.round(label.getBoundingClientRect().left))
    }, `
      <button class="drawer__item drawer__item--new"><span class="drawer__item-icon">${icon(18, 'navigation-action-icon')}</span><span class="drawer__item-text" data-label>New chat</span></button>
      <section class="drawer__apps-card"><div class="icon-strip__header"><h2 class="icon-strip__title"><button class="drawer__apps-card-open">${icon(16, 'drawer__section-icon')}<span class="drawer__apps-card-name" data-label>Apps</span></button></h2></div></section>
      <div class="drawer__label drawer__label--section">${icon(16, 'drawer__section-icon')}<span data-label>Pinned</span></div>
      <div class="drawer__label drawer__tabs"><button class="drawer__tab">${icon(16, 'drawer__section-icon')}<span class="drawer__tab-name" data-label>Recents</span></button></div>`)
    assert.equal(new Set(starts).size, 1, `${width}px: ${starts}`)
  }
})

test('outline glyphs keep their own line under the drawer\'s icon weight, and thicken with their row', { skip }, async () => {
  await open({ width: 1440 })
  const [filled, outline, selected] = await page.evaluate(html => {
    document.querySelector('.drawer').innerHTML = html
    return [...document.querySelectorAll('circle')].map(shape => parseFloat(getComputedStyle(shape).strokeWidth))
  }, [['', ''], ['lucide', ''], ['lucide', ' drawer__item--active']].map(([family, active]) => `
    <button class="drawer__item${active}"><span class="drawer__item-icon"><svg class="${family} navigation-action-icon" stroke-width="2" viewBox="0 0 24 24"><circle cx="12" cy="12" r="8"/></svg></span></button>`).join(''))
  assert.ok(filled < 0.5, `a hairline around a filled glyph: ${filled}`)
  assert.ok(outline > 1.3, `an outline glyph's whole line: ${outline}`)
  assert.ok(selected > outline)
})
