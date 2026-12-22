/** The built HTML's Shell preload: what it lists, where it goes, and when it runs. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import vm from 'node:vm'

import {
  NON_SHELL_PATHS, NON_SHELL_PREFIXES, SHELL_PRELOAD_ATTR,
  checkShellPreload, readShellPreload, shellPreload, shellPreloadPlan, shellPreloadScript,
} from '../../../scripts/shell-preload.mjs'
import { firstPaintClosure } from '../../../scripts/check-bundle-budget.mjs'
import { sharedBrowserRoutePath } from '../sharedBrowserWorkspace.js'

const HTML = '<html><head><title>x</title>\n'
  + '<script type="module" crossorigin src="/assets/index-a1.js"></script>\n'
  + '<link rel="modulepreload" crossorigin href="/assets/runtime-b2.js">\n'
  + '<link rel="stylesheet" crossorigin href="/assets/index-c3.css">\n'
  + '</head><body></body></html>'

const chunk = (fileName, code, importedCss = []) => ({
  type: 'chunk', fileName, code, viteMetadata: { importedCss: new Set(importedCss) },
})
const BUNDLE = Object.fromEntries([
  chunk('assets/index-a1.js', 'import{a}from"./runtime-b2.js";const S=()=>import("./Shell-d4.js");', ['assets/index-c3.css']),
  chunk('assets/runtime-b2.js', ''),
  chunk('assets/Shell-d4.js', 'import{a}from"./runtime-b2.js";import"./ChatView-e5.js";const l=()=>import("./Settings-f6.js");', ['assets/Shell-d4.css']),
  chunk('assets/ChatView-e5.js', 'export{x}from"./markdown-g7.js";', ['assets/ChatView-e5.css', 'assets/index-c3.css']),
  chunk('assets/markdown-g7.js', ''),
  chunk('assets/Settings-f6.js', '', ['assets/Settings-f6.css']),
  { type: 'asset', fileName: 'assets/index-c3.css', source: '' },
].map(file => [file.fileName, file]))

function buildHtml() {
  return shellPreload().transformIndexHtml.handler(HTML, { bundle: BUNDLE })
}

test('the plan is the first-paint closure the HTML does not already link, with its CSS', () => {
  assert.deepEqual(shellPreloadPlan(HTML, BUNDLE), {
    js: ['assets/ChatView-e5.js', 'assets/Shell-d4.js', 'assets/markdown-g7.js'],
    css: ['assets/ChatView-e5.css', 'assets/Shell-d4.css'],
  })
})

test('the plugin appends the script after the entry tags and the build gate accepts it', () => {
  const html = buildHtml()
  assert.ok(html.indexOf(`<script ${SHELL_PRELOAD_ATTR}>`) > html.indexOf('/assets/index-c3.css'))
  assert.ok(html.indexOf(`<script ${SHELL_PRELOAD_ATTR}>`) < html.indexOf('</head>'))
  const closure = firstPaintClosure(HTML, Object.keys(BUNDLE), name => BUNDLE[name].code)
  assert.equal(checkShellPreload(html, closure), 3)
  assert.deepEqual(readShellPreload(html).css, ['/assets/ChatView-e5.css', '/assets/Shell-d4.css'])
})

test('the build gate rejects a preload that drifts from the closure or precedes the entry', () => {
  const html = buildHtml()
  const closure = firstPaintClosure(HTML, Object.keys(BUNDLE), name => BUNDLE[name].code)
  assert.throws(() => checkShellPreload(html, new Set([...closure, 'assets/extra-h8.js'])), /differs/)
  closure.delete('assets/markdown-g7.js')
  assert.throws(() => checkShellPreload(html, closure), /differs/)
  assert.throws(() => checkShellPreload(HTML, closure), /no Shell preload script/)
  const script = html.match(/<script data-mobius-shell-preload>[\s\S]*?<\/script>/)[0]
  const early = html.replace(script, '').replace('<title>x</title>', `<title>x</title>${script}`)
  const full = firstPaintClosure(HTML, Object.keys(BUNDLE), name => BUNDLE[name].code)
  assert.throws(() => checkShellPreload(early, full), /must follow the entry/)
})

// Run the generated script against a minimal document.
function runScript({ pathname, search = '', token = 'x.y.z', storageThrows = false }) {
  const appended = []
  const element = () => {
    const attrs = {}
    return { attrs, setAttribute(name, value) { attrs[name] = value } }
  }
  const window = {
    location: { pathname, search },
    get localStorage() {
      if (storageThrows) throw new Error('SecurityError')
      return { getItem: key => (key === 'token' ? token : null) }
    },
  }
  const source = shellPreloadScript({ js: ['assets/Shell-d4.js', 'assets/ChatView-e5.js'], css: ['assets/Shell-d4.css'] })
  vm.runInNewContext(source.replace(/^<script[^>]*>|<\/script>$/g, ''), {
    window,
    document: { createElement: element, head: { appendChild: node => appended.push(node) } },
  })
  return appended.map(link => ({ rel: link.rel, as: link.as, crossOrigin: link.crossOrigin, ...link.attrs }))
}

test('a signed-in shell load preloads every chunk and stylesheet in CORS mode', () => {
  for (const pathname of ['/', '/shell/', '/shell', '/shell/chat/abc']) {
    assert.deepEqual(runScript({ pathname }), [
      { rel: 'modulepreload', as: undefined, crossOrigin: '', href: '/assets/Shell-d4.js', [SHELL_PRELOAD_ATTR]: '' },
      { rel: 'modulepreload', as: undefined, crossOrigin: '', href: '/assets/ChatView-e5.js', [SHELL_PRELOAD_ATTR]: '' },
      { rel: 'preload', as: 'style', crossOrigin: '', href: '/assets/Shell-d4.css', [SHELL_PRELOAD_ATTR]: '' },
    ], pathname)
  }
})

test('routes that never render Shell, signed-out loads and return bounces preload nothing', () => {
  const cases = [
    ...NON_SHELL_PATHS.map(pathname => ({ pathname })),
    { pathname: '/shared/project/abc' }, { pathname: '/shared/app/abc' },
    { pathname: '/apps/notes/' }, { pathname: '/apps/notes' },
    { pathname: '/shell/', token: null },
    { pathname: '/shell/', token: '' },
    { pathname: '/shell/', storageThrows: true },
    { pathname: '/shell/', search: '?return=%2Fapps%2Fnotes%2F' },
  ]
  for (const options of cases) assert.deepEqual(runScript(options), [], JSON.stringify(options))
})

test('the shared-browser route stays excluded wherever its helper puts it', () => {
  const route = sharedBrowserRoutePath()
  for (const pathname of [route, `${route}/`]) {
    assert.ok(NON_SHELL_PATHS.includes(pathname), pathname)
    assert.deepEqual(runScript({ pathname }), [])
  }
})
