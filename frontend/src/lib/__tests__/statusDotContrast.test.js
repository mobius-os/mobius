// Status dots that carry a status on their own keep 3:1 between the dot and
// its soft ring on a light page (Review Bot, PR #2721). Measured in Chromium
// with the real stylesheets: the --m-dot-* marker roles from index.css and
// each component's own rule, on the light surfaces a dot sits on (the page,
// --surface, --surface-2 and a 5% ink hover). The ring is composited over the
// surface the way it paints, so a pale fill next to its own halo fails.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { findChromium } from './chromium.mjs'

const { skip, launch } = await findChromium('the status dot contrast test')
const src = resolve(import.meta.dirname, '../..')
let browser

// The stock light palette (backend app/theme.py, _shipped_palette('light')).
const STOCK_LIGHT = `:root[data-theme="light"] {
  --bg: #ffffff; --surface: #f6f5f3; --surface-2: #e8e6e2; --text: #1c1b1a;
  --muted: #6b6864; --border: #d4d1cc; --accent: #8b6cf7; --green: #059669;
  --danger: #ef4444; --warning-fill: #d8922f; --warning: #8f5a00;
}`

// The token block of index.css (`@layer mobius-defaults { ... --m-dot-* ... }`),
// taken whole by brace matching so the test reads what ships.
async function markerTokens() {
  const css = await readFile(resolve(src, 'index.css'), 'utf8')
  const start = css.indexOf('@layer mobius-defaults {', css.indexOf('--m-dot-ring:') - 400)
  assert.ok(start >= 0, 'index.css has the marker token block')
  let depth = 0
  for (let i = css.indexOf('{', start); i < css.length; i += 1) {
    if (css[i] === '{') depth += 1
    if (css[i] === '}' && --depth === 0) return css.slice(start, i + 1)
  }
  throw Error('unbalanced marker token block')
}

const SHEETS = [
  'components/ui/IconStrip.css',
  'components/ChatView/ChatWork.css',
  'components/ChatView/SubagentChips.css',
  'components/AppCanvas/AppConsentPanel.css',
  'components/SettingsView/PlatformUpdates.css',
]

// Each dot as its component renders it; `pseudo` when the dot is an ::after.
const DOTS = [
  { name: 'Brain unseen update', html: '<span class="composer-plus__activity-dot"></span>' },
  { name: 'artifact tile', html: '<span class="icon-strip__dot composer-popover__artifact-tile-dot"></span>', pseudo: '::after' },
  { name: 'artifact row', html: '<span class="composer-popover__artifact-update-dot"></span>' },
  { name: 'helper done', html: '<span class="chat__subagent-dot chat__subagent-dot--done"></span>' },
  { name: 'helper failed', html: '<span class="chat__subagent-dot chat__subagent-dot--failed"></span>' },
  { name: 'critical permission', html: '<ul><li class="app-consent__row"><div><strong>t</strong><span>x</span></div><span class="app-consent__dot"></span></li></ul>', dot: '.app-consent__dot' },
  { name: 'update waiting', html: '<span class="settings-item__icon settings-item__icon--dot"></span>', pseudo: '::after' },
  { name: 'updates on', html: '<span class="settings-item__icon settings-item__icon--dot settings-item__icon--dot-on"></span>', pseudo: '::after' },
  { name: 'updates off', html: '<span class="settings-item__icon settings-item__icon--dot settings-item__icon--dot-off"></span>', pseudo: '::after' },
  { name: 'automatic update needs you', html: '<span class="settings-item__icon settings-item__icon--dot settings-item__icon--dot-waiting"></span>', pseudo: '::after' },
]
const SURFACES = ['var(--bg)', 'var(--surface)', 'var(--surface-2)', 'color-mix(in srgb, var(--text) 5%, var(--surface))']

before(async () => { if (!skip) browser = await launch() })
after(async () => { await browser?.close() })

test('status dots keep 3:1 against their own ring on a light page', { skip }, async () => {
  const sheets = await Promise.all(SHEETS.map((path) => readFile(resolve(src, path), 'utf8')))
  // ChatView.css is large; only the Brain dot's own rule is needed.
  const chatView = await readFile(resolve(src, 'components/ChatView/ChatView.css'), 'utf8')
  const brainRule = chatView.match(/\.composer-plus__activity-dot\s*\{[^}]*\}/)?.[0]
  assert.ok(brainRule, 'ChatView.css has the Brain dot rule')
  const page = await browser.newPage()
  try {
    await page.setContent(`<!doctype html><html data-theme="light"><head><style>${STOCK_LIGHT}\n${await markerTokens()}\n${sheets.join('\n')}\n${brainRule}</style></head><body></body></html>`)
    const results = await page.evaluate(({ dots, surfaces }) => {
      const canvas = document.createElement('canvas')
      canvas.width = canvas.height = 1
      const ctx = canvas.getContext('2d', { willReadFrequently: true })
      const paint = (...layers) => {
        ctx.clearRect(0, 0, 1, 1)
        for (const fill of layers) { ctx.fillStyle = fill; ctx.fillRect(0, 0, 1, 1) }
        return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3)
      }
      const lum = (rgb) => {
        const [r, g, b] = rgb.map((c) => { const s = c / 255; return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4 })
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
      }
      const contrast = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((m, n) => n - m); return (x + 0.05) / (y + 0.05) }
      const out = []
      for (const dot of dots) {
        for (const surface of surfaces) {
          const host = document.createElement('div')
          host.style.background = surface
          host.style.position = 'relative'
          host.style.padding = '12px'
          host.innerHTML = dot.html
          document.body.append(host)
          const el = host.querySelector(dot.dot || 'span')
          const style = getComputedStyle(el, dot.pseudo || null)
          const under = getComputedStyle(host).backgroundColor
          const ringColor = style.boxShadow.match(/^(.*?\))\s+0px\s+0px\s+0px/)?.[1]
          const fill = paint(under, style.backgroundColor)
          const ring = paint(under, ringColor || 'transparent')
          out.push({ dot: dot.name, surface, ratio: Math.round(contrast(fill, ring) * 100) / 100, hasRing: Boolean(ringColor) })
          host.remove()
        }
      }
      return out
    }, { dots: DOTS, surfaces: SURFACES })
    for (const { dot, hasRing } of results) assert.ok(hasRing, `${dot} draws its ring`)
    const failing = results.filter(({ ratio }) => ratio < 3)
    assert.deepEqual(failing, [], `dots under 3:1 against their ring: ${JSON.stringify(failing)}`)
  } finally { await page.close() }
})
