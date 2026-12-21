/* Browser pinch stays locked; intentional desktop author zoom owns shell density. */
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const indexHtml = readFileSync(new URL('../../../index.html', import.meta.url), 'utf8')
const indexCss = readFileSync(new URL('../../index.css', import.meta.url), 'utf8')
const shellCss = readFileSync(new URL('../../components/Shell/Shell.css', import.meta.url), 'utf8')
const appFrameHtml = readFileSync(new URL('../../../public/app-frame.html', import.meta.url), 'utf8')
const offlineHtml = readFileSync(new URL('../../../public/offline.html', import.meta.url), 'utf8')
const appCanvas = readFileSync(
  new URL('../../components/AppCanvas/AppCanvas.jsx', import.meta.url),
  'utf8',
)
const applyTheme = readFileSync(new URL('../applyTheme.js', import.meta.url), 'utf8')
const standaloneRoute = readFileSync(
  new URL('../../../../backend/app/routes/standalone.py', import.meta.url),
  'utf8',
)
const viewportMetrics = readFileSync(
  new URL('../../../public/gesture-repros/metrics.js', import.meta.url),
  'utf8',
)
const buildingApps = readFileSync(
  new URL('../../../../backend/scripts/seed-skills/building-apps.md', import.meta.url),
  'utf8',
)

function viewportContent(html) {
  return html.match(/<meta name="viewport" content="([^"]+)"/)?.[1] || ''
}

test('desktop density comes from whole-pixel build output, never a document zoom', async () => {
  assert.doesNotMatch(shellCss, /:root\s*\{[^}]*zoom:/)
  assert.doesNotMatch(indexCss, /:root\s*\{[^}]*zoom:/)
  const { scalePx } = await import('../../../scripts/postcss-desktop-density.mjs')
  assert.equal(scalePx('14px'), '13px')
  // rem stays relative to the reader's root size, rounded to whole pixels.
  assert.equal(scalePx('1rem'), 'round(0.9rem, 1px)')
  assert.equal(scalePx('1px solid'), '1px solid')
  assert.equal(scalePx('0.5px 0'), '0.5px 0')
  assert.equal(scalePx('calc(2.5rem + 1px)'), 'calc(round(2.25rem, 1px) + 1px)')
  assert.equal(scalePx('-10px'), '-9px')
  // Custom properties stay valid without round() (Tailwind multiplies --spacing).
  assert.equal(scalePx('0.25rem', 0.9, { custom: true }), '0.225rem')
  // Even box sizes stay even so a centred glyph never lands on a half pixel.
  assert.equal(scalePx('28px', 0.9, { even: true }), '26px')
  assert.equal(scalePx('40px', 0.9, { even: true }), '36px')
  // Text keeps the smallest type-scale step on desktop instead of shrinking to 10px.
  assert.equal(scalePx('11px', 0.9, { floor: 11 }), '11px')
  assert.equal(scalePx('12px', 0.9, { floor: 11 }), '11px')
  assert.equal(scalePx('9.5px', 0.9, { floor: 11 }), '9px')
  assert.equal(scalePx('15px', 0.9, { even: true }), '14px')
})

test('desktop density copies follow their rule, keep later refinements, and stay inside the shell', async () => {
  const { default: postcss } = await import('postcss')
  const { default: desktopDensity } = await import('../../../scripts/postcss-desktop-density.mjs')
  const css = [
    '.a { color: red; padding: 10px } .b { padding: 20px }',
    '.tick::after { border: 1.5px solid red; border-top: 0; border-left: 0 }',
    '.num { font: 12px/1.4 sans-serif; font-variant-numeric: tabular-nums }',
    ':root { --rail: 58px } html.dark .c { margin: 10px }',
    '@media (max-width: 767px) { .phone { margin: 10px } }',
    '@media (max-width: 30rem) { .phone-rem { margin: 10px } }',
    '@media (pointer: coarse) { .touch { margin: 20px } }',
    '@keyframes k { from { left: 10px } }',
  ].join('\n')
  const out = (await postcss([desktopDensity()]).process(css, { from: undefined })).css
  const gate = ':where(html.mobius-desktop-density, html.mobius-desktop-density *)'
  assert.ok(out.includes(`.a${gate} { padding: 9px }`))
  assert.ok(out.indexOf('padding: 18px') < out.indexOf('.tick'), 'each copy sits right after its rule')
  // A later declaration that refines an earlier one is repeated after it.
  assert.ok(out.includes(`.tick${gate}::after { border: 1px solid red; border-top: 0; border-left: 0 }`))
  assert.ok(out.includes(`.num${gate} { font: 11px/1.4 sans-serif; font-variant-numeric: tabular-nums }`))
  // The shell gate keeps specificity and handles root selectors.
  assert.ok(out.includes(`:root${gate} { --rail: 52px }`))
  assert.ok(out.includes(`html.dark${gate} .c { margin: 9px }`))
  assert.doesNotMatch(out, /\.phone \{ margin: 9px/)
  assert.doesNotMatch(out, /\.phone-rem \{ margin: 9px/)
  assert.ok(out.includes(`.touch${gate} { margin: 18px }`), 'a landscape iPad scales touch rules too')
  assert.doesNotMatch(out, /left: 9px/)
})

test('desktop density gates html-anchored selectors, leaves url() alone, and scales container thresholds', async () => {
  const { default: postcss } = await import('postcss')
  const { default: desktopDensity, gateSelector, scalePx } = await import('../../../scripts/postcss-desktop-density.mjs')
  const on = ':where(html.mobius-desktop-density, html.mobius-desktop-density *)'
  const off = ':where(html:not(.mobius-desktop-density), html:not(.mobius-desktop-density) *)'
  // data-theme lives on <html>: the gate joins that compound instead of nesting below it.
  assert.equal(gateSelector('[data-theme=light] .ctx'), `[data-theme=light]${on} .ctx`)
  assert.equal(gateSelector('.b:hover > .c'), `.b:hover${on} > .c`)
  assert.equal(scalePx('url(icon-10px.svg) 10px'), 'url(icon-10px.svg) 9px')
  // Never lengths: custom-property names, quoted text, quoted data URLs.
  assert.equal(scalePx('var(--gap-10px) 10px'), 'var(--gap-10px) 9px')
  assert.equal(scalePx('"10px" 20px'), '"10px" 18px')
  assert.equal(scalePx('url("data:a(1)10px") 10px'), 'url("data:a(1)10px") 9px')
  // An escaped character is part of the class name, not a pseudo-element.
  assert.equal(gateSelector('.md\\:after .x'), `.md\\:after${on} .x`)
  const out = (await postcss([desktopDensity()]).process(
    '@container (max-width: 620px) { .s { gap: 20px } }', { from: undefined },
  )).css
  assert.ok(out.includes('@media not all and (min-width: 1024px)'), 'phones keep the written query')
  assert.ok(out.includes(`@container (max-width: 620px) { .s${off}`), 'non-shell desktop pages keep it too')
  assert.ok(out.includes(`@container (max-width: 558px) { .s${on}`), 'the dense shell meets it at 0.9')
})

test('only the shell window turns desktop density on', async () => {
  const { desktopDensityScale, DESKTOP_DENSITY_CLASS } = await import('../desktopDensity.js')
  const win = (classes, wide) => ({
    document: { documentElement: { classList: { contains: c => classes.includes(c) } } },
    matchMedia: () => ({ matches: wide }),
  })
  assert.equal(desktopDensityScale(win([DESKTOP_DENSITY_CLASS], true)), 0.9)
  assert.equal(desktopDensityScale(win([DESKTOP_DENSITY_CLASS], false)), 1)
  assert.equal(desktopDensityScale(win([], true)), 1, 'login, embeds and standalone pages stay native')
  assert.equal(desktopDensityScale(null), 1)
})

test('browser pinch cannot scale the shell chrome and active app together', () => {
  const viewport = viewportContent(indexHtml)
  assert.match(viewport, /width=device-width/)
  assert.match(viewport, /initial-scale=1(?:\.0)?/)
  assert.match(viewport, /maximum-scale=1/)
  assert.match(viewport, /user-scalable=no/)
  assert.match(viewport, /viewport-fit=cover/)
  assert.match(viewport, /interactive-widget=resizes-content/)

  const rootTouchRule = indexCss.match(
    /html,\s*body\s*\{\s*touch-action:[^}]+\}/,
  )?.[0] || ''
  assert.match(rootTouchRule, /touch-action:\s*pan-x pan-y/)
  assert.doesNotMatch(rootTouchRule, /pinch-zoom|manipulation/)
})

test('the app frame adds no second viewport lock and leaves local zoom to the app', () => {
  const viewport = viewportContent(appFrameHtml)
  assert.match(viewport, /width=device-width/)
  assert.match(viewport, /initial-scale=1(?:\.0)?/)
  // The shared app frame must NOT globally forbid zoom — that choice belongs to
  // each app's own surface (touch-action:none + transform on its own content).
  assert.doesNotMatch(viewport, /user-scalable=no/)
  assert.doesNotMatch(viewport, /maximum-scale=1/)

  const frameRootTouchRule = appFrameHtml.match(/html,\s*body\s*\{\s*touch-action:[^}]+\}/)?.[0] || ''
  assert.doesNotMatch(frameRootTouchRule, /touch-action:\s*pan-x pan-y/)
})

test('app authors are told to zoom content locally, with an accessible control path', () => {
  assert.match(buildingApps, /## Local zoom surfaces/)
  assert.match(buildingApps, /touch-action: none/)
  assert.match(buildingApps, /transform only the\s+content/)
  assert.match(buildingApps, /zoom-in, zoom-out, and reset controls/)
  assert.match(buildingApps, /Do not add `user-scalable=no`/)
})

test('installed shell and offline fallback share the chosen opaque iOS status mode', () => {
  const statusStyle = html => html.match(/apple-mobile-web-app-status-bar-style" content="([^"]+)"/)?.[1]
  assert.equal(statusStyle(indexHtml), 'default')
  assert.match(
    indexCss,
    /@media \(display-mode: standalone\)[\s\S]*html,[\s\S]*body\s*\{\s*height:\s*100vh/,
  )
  assert.match(indexCss, /#root\s*\{\s*height:\s*100%/)
  assert.doesNotMatch(indexCss + shellCss, /--ios-standalone-height|100dvh\s*\+/)
  assert.match(buildingApps, /Every installed iPhone app[\s\S]*opaque status-bar policy/)
  assert.doesNotMatch(
    applyTheme,
    /querySelector\(['"]meta\[name=["']apple-mobile-web-app-status-bar-style/,
  )
  assert.equal(statusStyle(offlineHtml), statusStyle(indexHtml))
  assert.match(
    offlineHtml,
    /@media \(display-mode:standalone\)[\s\S]*height:100vh/,
  )
})

test('immersive insets follow resume geometry and fullscreen stays a request', () => {
  for (const signal of [
    "window.addEventListener('pageshow'",
    "document.addEventListener('visibilitychange'",
    "viewport?.addEventListener('resize'",
    "viewport?.addEventListener('scroll'",
  ]) {
    assert.ok(appCanvas.includes(signal), `missing geometry signal: ${signal}`)
  }
  assert.match(buildingApps, /iOS accepts the display mode but can retain its OS status bar/)
  assert.match(buildingApps, /opaque app frame, where direct `env\(\)` values may be zero/)
  assert.match(standaloneRoute, /iOS may still\s+retain its OS status bar/)
  assert.doesNotMatch(
    standaloneRoute,
    /"fullscreen" additionally drops the OS status bar/,
  )
})

test('viewport lab records resume, VisualViewport, root rects, and insets', () => {
  for (const signal of [
    'visualViewport.resize',
    'visualViewport.scroll',
    'pageshow',
    'visibilitychange',
    'html rect',
    'root rect',
    'safe insets T/R/B/L',
  ]) {
    assert.ok(viewportMetrics.includes(signal), `missing viewport metric: ${signal}`)
  }
})
