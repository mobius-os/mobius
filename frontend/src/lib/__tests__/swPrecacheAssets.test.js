import test from 'node:test'
import assert from 'node:assert/strict'
import { existsSync, readFileSync } from 'node:fs'

import {
  KATEX_ASSET_VERSION,
  KATEX_WOFF2_FILES,
  PDFJS_ASSET_VERSION,
  RETAINED_RUNTIME_ASSETS,
  retainedAssetPrecacheUrl,
  revisionedPrecacheLookup,
} from '../../sw-precache-assets.js'
import { publicFileUrl } from '../publicFile.js'
import { KATEX_STYLESHEET } from '../../components/ChatView/markdown/math.js'

const packageJson = JSON.parse(readFileSync(
  new URL('../../../package.json', import.meta.url),
  'utf8',
))
const dockerfile = readFileSync(
  new URL('../../../../Dockerfile', import.meta.url),
  'utf8',
)
const shellHtml = readFileSync(
  new URL('../../../index.html', import.meta.url), 'utf8',
)
const publicLogo = readFileSync(new URL('../../../public/moebius.png', import.meta.url))
const publicSvgLogo = new URL('../../../public/moebius.svg', import.meta.url)
const bundledSvgLogo = new URL('../../assets/moebius.svg', import.meta.url)
const bundledPngLogo = new URL('../../assets/moebius.png', import.meta.url)

test('retained runtime precache covers the complete PDF and KaTeX URL payload', () => {
  const byUrl = new Map(RETAINED_RUNTIME_ASSETS.map(entry => [entry.url, entry]))

  assert.deepEqual(byUrl.get('/vendor/pdfjs/pdf.worker.mjs'), {
    url: '/vendor/pdfjs/pdf.worker.mjs',
    revision: `pdfjs-${PDFJS_ASSET_VERSION}`,
  })
  assert.equal(KATEX_WOFF2_FILES.length, 20)
  assert.equal(new Set(KATEX_WOFF2_FILES).size, KATEX_WOFF2_FILES.length)

  // Both URL contracts resolve to a precached entry; the stable alias reads
  // the versioned copy rather than installing the same bytes twice.
  const precachedEntry = url => byUrl.get(retainedAssetPrecacheUrl(url) ?? url)
  for (const base of [
    '/vendor/katex',
    `/vendor/katex@${KATEX_ASSET_VERSION}`,
  ]) {
    assert.ok(precachedEntry(`${base}/katex.min.css`), `${base} stylesheet`)
    for (const font of KATEX_WOFF2_FILES) {
      assert.ok(precachedEntry(`${base}/fonts/${font}`), `${base}/${font}`)
    }
  }

  assert.equal(RETAINED_RUNTIME_ASSETS.length, 22)
  assert.equal(RETAINED_RUNTIME_ASSETS.filter(entry => entry.url.startsWith('/vendor/katex/')).length, 0)
})

test('only the KaTeX stable alias is mapped onto its versioned precache entry', () => {
  assert.equal(
    retainedAssetPrecacheUrl('/vendor/katex/fonts/KaTeX_Main-Regular.woff2'),
    `/vendor/katex@${KATEX_ASSET_VERSION}/fonts/KaTeX_Main-Regular.woff2`,
  )
  assert.equal(retainedAssetPrecacheUrl(`/vendor/katex@${KATEX_ASSET_VERSION}/katex.min.css`), null)
  assert.equal(retainedAssetPrecacheUrl('/vendor/katexx/katex.min.css'), null)
  assert.equal(retainedAssetPrecacheUrl('/vendor/pdfjs/pdf.worker.mjs'), null)
})

test('only stable aliases need explicit cache revisions', () => {
  for (const entry of RETAINED_RUNTIME_ASSETS) {
    if (entry.url.includes(`katex@${KATEX_ASSET_VERSION}`)) {
      assert.equal(entry.revision, null, entry.url)
    } else {
      assert.match(entry.revision, /^(pdfjs|katex)-\d/)
    }
  }
})

test('precache versions match the package graph and the shell has one bitmap logo', () => {
  assert.equal(packageJson.dependencies['pdfjs-dist'], PDFJS_ASSET_VERSION)
  assert.equal(packageJson.dependencies.katex, KATEX_ASSET_VERSION)
  assert.match(dockerfile, new RegExp(`pdfjs-dist@${PDFJS_ASSET_VERSION}`))
  assert.match(dockerfile, new RegExp(`pdfjs@${PDFJS_ASSET_VERSION}`))
  assert.match(dockerfile, new RegExp(`katex@${KATEX_ASSET_VERSION}`))
  assert.equal(publicLogo.toString('hex', 0, 8), '89504e470d0a1a0a')
  // The logo is fetched during first boot (favicon, sign-in, empty chat). Keep
  // it sized for its largest 96px use at 3x rather than a source-size export.
  assert.ok(publicLogo.length < 40_000, `logo is ${publicLogo.length} bytes`)
  assert.equal(existsSync(publicSvgLogo), false)
  assert.equal(existsSync(bundledSvgLogo), false)
  assert.equal(existsSync(bundledPngLogo), false)
})

test('the shell loads KaTeX CSS through the stable alias, never a pinned version', () => {
  // The image ships only the current versioned folder plus the alias, so a
  // version literal here would 404 after the next KaTeX bump.
  assert.equal(KATEX_STYLESHEET, '/vendor/katex/katex.min.css')
  assert.doesNotMatch(shellHtml, /vendor\/katex@/)
})

test('KaTeX CSS is not render-blocking in the shell document', () => {
  // Loaded with the KaTeX chunk on the first mathematical content instead.
  assert.doesNotMatch(shellHtml, /<link[^>]+katex/i)
})

test('a page built after the worker gets the current fixed-name file, not the saved one', () => {
  const origin = 'https://mobius.test'
  const address = revision => new URL(publicFileUrl('moebius.png', { 'moebius.png': revision }), origin)
  const outgoingWorker = revisionedPrecacheLookup([{ url: 'moebius.png', revision: 'old' }])

  assert.equal(outgoingWorker(address('old')), '/moebius.png', 'its own page still works offline')
  assert.equal(outgoingWorker(address('new')), null, 'a newer page goes to the network')
  assert.equal(outgoingWorker(new URL('/moebius.png', origin)), null, 'bare names match directly')
  assert.equal(outgoingWorker(new URL('/other.png?v=old', origin)), null)
})

test('a file with no known revision keeps its plain address', () => {
  assert.equal(publicFileUrl('moebius.png', {}), '/moebius.png')
})
