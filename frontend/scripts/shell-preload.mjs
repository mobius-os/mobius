// Start the Shell route's first-paint download from the HTML.
//
// The built index.html names only the entry's chunks. The Shell route and the
// chunks it imports statically were requested only once the entry had
// downloaded and run, React had rendered and the persisted query cache had
// restored, so a cold signed-in load waited for that whole sequence before
// fetching most of its first-paint JavaScript. The build now writes that
// closure (the one scripts/check-bundle-budget.mjs budgets) into a small inline
// script. On a signed-in shell route it adds <link rel=modulepreload> for each
// chunk and <link rel=preload as=style> for their CSS, so the download starts
// right behind the entry's instead of after it has run. Execution is
// unchanged: a modulepreload only fetches and parses, and Vite's import helper
// skips links already in the document, so the lazy import in App.jsx evaluates
// exactly the same modules in the same order.
//
// Every other route keeps its old download. The route test mirrors App.jsx,
// where only a signed-in visit outside these routes renders <Shell>.
import { readFileSync } from 'node:fs'
import path from 'node:path'

import { firstPaintChunks, firstPaintClosure, htmlEntryChunks } from './check-bundle-budget.mjs'

export const SHELL_PRELOAD_ATTR = 'data-mobius-shell-preload'
// Routes App.jsx serves with something other than <Shell>, exactly as it
// matches them (BASE is '/'): the chat embed, shared-browser access, project
// and app shares, project copy. Standalone apps (/apps/<slug>) get a
// server-written boot slot that selects StandaloneApp; the slot is not parsed
// yet when this script runs, so their path prefix stands in for it.
export const NON_SHELL_PATHS = Object.freeze([
  '/shell/embed/chat', '/shell/shared', '/shell/shared/',
  '/project-invite', '/project-copy', '/project-copy/', '/app-invite',
])
export const NON_SHELL_PREFIXES = Object.freeze(['/shared/project/', '/shared/app/', '/apps/'])

const SNIPPET = /<script data-mobius-shell-preload>\(function \(\) \{\n {6}var plan = (\{.*\});\n/

/** Shell-closure chunks and CSS the built HTML does not already link. */
export function shellPreloadPlan(html, bundle) {
  const chunks = Object.values(bundle).filter(file => file.type === 'chunk')
  const byName = new Map(chunks.map(chunk => [chunk.fileName, chunk]))
  const closure = firstPaintClosure(html, [...byName.keys()], name => {
    const chunk = byName.get(name)
    if (!chunk) throw new Error(`first-paint closure names a missing chunk: ${name}`)
    return chunk.code
  })
  const linked = new Set([...html.matchAll(/<link[^>]+href="\/(assets\/[^"]+)"/g)].map(([, href]) => href))
  for (const entry of htmlEntryChunks(html)) linked.add(entry)
  const js = [...closure].filter(name => !linked.has(name)).sort()
  const css = new Set()
  for (const name of closure) {
    for (const file of byName.get(name).viteMetadata?.importedCss || []) {
      if (!linked.has(file)) css.add(file)
    }
  }
  return { js, css: [...css].sort() }
}

/** The inline boot script that preloads `plan` on a signed-in shell route. */
export function shellPreloadScript(plan, base = '/') {
  const prefix = base.replace(/\/$/, '')
  const data = {
    js: plan.js.map(name => `${prefix}/${name}`),
    css: plan.css.map(name => `${prefix}/${name}`),
    paths: NON_SHELL_PATHS.map(route => prefix + route),
    prefixes: NON_SHELL_PREFIXES.map(route => prefix + route),
  }
  // ES5 like the other boot scripts. Any storage or URL failure means no
  // preload, which is only the old, slower download.
  return `<script ${SHELL_PRELOAD_ATTR}>(function () {
      var plan = ${JSON.stringify(data).replace(/</g, '\\u003c')};
      try {
        var path = window.location.pathname;
        if (plan.paths.indexOf(path) !== -1) return;
        for (var p = 0; p < plan.prefixes.length; p++) {
          if (path.indexOf(plan.prefixes[p]) === 0) return;
        }
        // A signed-in ?return= visit bounces to another page before Shell.
        if (/[?&]return=/.test(window.location.search)) return;
        if (!window.localStorage.getItem('token')) return;
      } catch (e) { return; }
      function preload(href, rel) {
        var link = document.createElement('link');
        link.rel = rel;
        if (rel === 'preload') link.as = 'style';
        // Vite's import helper requests both kinds in CORS mode; matching it
        // lets the later request reuse this response.
        link.crossOrigin = '';
        link.setAttribute('href', href);
        link.setAttribute('${SHELL_PRELOAD_ATTR}', '');
        document.head.appendChild(link);
      }
      for (var j = 0; j < plan.js.length; j++) preload(plan.js[j], 'modulepreload');
      for (var c = 0; c < plan.css.length; c++) preload(plan.css[c], 'preload');
    })();</script>`
}

/** The preload lists a built index.html carries, or null without the script. */
export function readShellPreload(html) {
  const match = html.match(SNIPPET)
  return match ? JSON.parse(match[1]) : null
}

/**
 * Build gate: the preload in the built HTML names exactly the first-paint
 * closure (scripts/check-bundle-budget.mjs firstPaintChunks) that the HTML
 * does not already link. A missing chunk loses the early download; an extra
 * one downloads code that first paint never runs.
 */
export function checkShellPreload(html, chunks) {
  const plan = readShellPreload(html)
  if (!plan) throw new Error('index.html has no Shell preload script (scripts/shell-preload.mjs)')
  const entryAt = html.search(/<script[^>]+type="module"[^>]+src="\/assets\//)
  if (html.indexOf(`<script ${SHELL_PRELOAD_ATTR}>`) < entryAt) {
    throw new Error('the Shell preload must follow the entry tags so the entry is requested first')
  }
  const linked = new Set([
    ...htmlEntryChunks(html),
    ...[...html.matchAll(/<link[^>]+href="\/(assets\/[^"]+\.js)"/g)].map(([, href]) => href),
  ])
  const expected = [...chunks].filter(chunk => !linked.has(chunk)).map(chunk => `/${chunk}`).sort()
  const actual = [...plan.js].sort()
  if (expected.join('\n') !== actual.join('\n')) {
    throw new Error(`Shell preload differs from the first-paint closure: preloads [${actual.join(', ')}], `
      + `closure needs [${expected.join(', ')}]`)
  }
  return actual.length
}

/**
 * Vite plugin: append the Shell preload script to the built head, after the
 * entry's script, modulepreload and stylesheet tags. Requested earlier (before
 * the blocking font script) the 24 extra chunks took the connections and
 * bandwidth the entry needed and made a Slow 3G load slower overall.
 */
export function shellPreload() {
  let base = '/'
  return {
    name: 'mobius-shell-preload',
    apply: 'build',
    configResolved(config) { base = config.base },
    transformIndexHtml: {
      order: 'post',
      handler(html, { bundle }) {
        if (!bundle) return html
        if (html.split('</head>').length !== 2) throw new Error('index.html needs exactly one </head>')
        const script = shellPreloadScript(shellPreloadPlan(html, bundle), base)
        return html.replace('</head>', () => `  ${script}\n  </head>`)
      },
    },
  }
}

// `node scripts/shell-preload.mjs [dir]` after a build (scripts/safe-build.mjs).
if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(new URL(import.meta.url).pathname)) {
  const buildDir = path.resolve(process.argv[2] || 'dist')
  const html = readFileSync(path.join(buildDir, 'index.html'), 'utf8')
  const count = checkShellPreload(html, firstPaintChunks(buildDir))
  console.log(`Shell preload OK: ${count} first-paint chunks preloaded from the HTML`)
}
