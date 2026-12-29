// Build-output gate for the shell's first download. Run after `npm run build`
// from the frontend/ directory: `node scripts/check-bundle-budget.mjs [dir]`.
//
// Before the shell can paint, the browser fetches the HTML entry's scripts and
// then the Shell route chunk, each with every chunk they import statically.
// That closure is what a phone downloads, parses and compiles on every cold
// start, so it has a budget. Features that are not needed for the first paint
// belong behind a dynamic import (the Markdown composer's editor is one: see
// ComposerEditor.jsx). Raise a budget only deliberately, with the reason in the
// commit, never to make a build pass.
import { readFileSync, readdirSync } from 'node:fs'
import { gzipSync } from 'node:zlib'
import path from 'node:path'

// Gzip bytes of JavaScript in the first-paint closure: about 8% above the
// 536 KiB measured when the budget was introduced (703 KiB before the
// composer's editor moved behind a dynamic import). Raised by 1 KiB for the
// pane host every workspace pane provides (components/ui/PaneHost.jsx), and
// by 1 KiB for its one-viewer-per-pane turn and link-label images (about
// 0.3 KiB measured), which left the shell 45 bytes under the old line, and
// by 1 KiB for paging a chat window opened at a saved reading spot toward the
// latest message (ChatView's newer-history pages and detached-window state;
// about 1.5 KiB measured over main's 581.38 KiB, 582.86 KiB in all), and
// by 6 KiB for shared chats (who wrote each message, the sidebar's Shared
// list and the guest's view of a chat; 5.9 KiB measured over main's
// 582.92 KiB, 588.78 KiB in all).
export const FIRST_PAINT_JS_GZIP_BUDGET = 589 * 1024
// Chunks that must never be part of that closure.
export const DEFERRED_CHUNK_NAMES = Object.freeze([
  'codemirror', 'MarkdownComposer', 'katex', 'ChatSettingsPanel', 'SideQuestionCard', 'SharedFolderUploadPrompt',
  'hostRuntime', 'ImageLightboxViewer', 'AppsDirectory', 'InstallSheet', 'ShareAppSheet',
  'GlobalSearch', 'KeyboardShortcutsDialog', 'NotificationsView',
  'KeyQuestionCard', 'KeyRequest', 'ToolEditPreview', 'DiffView', 'HelperPreview', 'LiveFrame', 'screenControlPage',
])

const STATIC_IMPORT = /(?:^|[;\s}])(?:import|export)\s*(?:[\w$*{}\s,]*?from\s*)?["'](\.\/[^"']+\.js)["']/g

/** Every chunk reachable through static imports from `starts`. */
export function staticClosure(starts, readChunk) {
  const seen = new Set()
  const pending = [...starts]
  while (pending.length) {
    const chunk = pending.pop()
    if (seen.has(chunk)) continue
    seen.add(chunk)
    for (const [, spec] of readChunk(chunk).matchAll(STATIC_IMPORT)) {
      pending.push(path.posix.join(path.posix.dirname(chunk), spec))
    }
  }
  return seen
}

/** Module chunks the built HTML entry loads by `<script type="module">`. */
export function htmlEntryChunks(html) {
  const entries = [...html.matchAll(/<script[^>]+type="module"[^>]+src="\/(assets\/[^"]+\.js)"/g)]
    .map(([, src]) => src)
  if (!entries.length) throw new Error('no module entry script in index.html')
  return entries
}

/**
 * The first-paint closure from the built HTML, the emitted chunk names
 * (`assets/<name>.js`), and a reader for each chunk's code. Shared by this
 * gate, which reads dist/, and the build's Shell preload
 * (scripts/shell-preload.mjs), which reads the bundle before it is written.
 */
export function firstPaintClosure(html, chunkNames, readChunk) {
  const shell = chunkNames.filter(name => /^assets\/Shell-[\w-]+\.js$/.test(name))
  if (shell.length !== 1) throw new Error(`expected one Shell route chunk, found ${shell.length}`)
  return staticClosure([...htmlEntryChunks(html), ...shell], readChunk)
}

export function firstPaintChunks(buildDir) {
  const html = readFileSync(path.join(buildDir, 'index.html'), 'utf8')
  const names = readdirSync(path.join(buildDir, 'assets')).map(name => `assets/${name}`)
  return firstPaintClosure(html, names, chunk => readFileSync(path.join(buildDir, chunk), 'utf8'))
}

function main() {
  const buildDir = path.resolve(process.argv[2] || 'dist')
  const chunks = firstPaintChunks(buildDir)
  let raw = 0
  let gzip = 0
  for (const chunk of chunks) {
    const bytes = readFileSync(path.join(buildDir, chunk))
    raw += bytes.length
    gzip += gzipSync(bytes, { level: 9 }).length
  }
  const deferred = [...chunks].filter(chunk => DEFERRED_CHUNK_NAMES
    .some(name => path.posix.basename(chunk).startsWith(`${name}-`)))
  if (deferred.length) {
    throw new Error(`first-paint closure statically imports deferred chunks: ${deferred.join(', ')}`)
  }
  // KaTeX's stylesheet loads with the first math from /vendor/katex/. A copy
  // compiled into the shell CSS (the Apps SDK bundles one; see index.css)
  // would be render-blocking dead weight with third-party font URLs.
  const bundledKatex = readdirSync(path.join(buildDir, 'assets'))
    .filter(name => name.endsWith('.css'))
    .filter(name => /font-family:\s*"?KaTeX_/.test(readFileSync(path.join(buildDir, 'assets', name), 'utf8')))
  if (bundledKatex.length) {
    throw new Error(`shell CSS bundles KaTeX font faces: ${bundledKatex.join(', ')}`)
  }
  const kib = bytes => `${(bytes / 1024).toFixed(0)} KiB`
  if (gzip > FIRST_PAINT_JS_GZIP_BUDGET) {
    throw new Error(
      `first-paint JavaScript is ${kib(gzip)} gzip, over its ${kib(FIRST_PAINT_JS_GZIP_BUDGET)} budget `
      + '(see scripts/check-bundle-budget.mjs)',
    )
  }
  console.log(`first-paint JS OK: ${chunks.size} chunks, ${kib(raw)} raw, ${kib(gzip)} gzip `
    + `(budget ${kib(FIRST_PAINT_JS_GZIP_BUDGET)})`)
}

if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(new URL(import.meta.url).pathname)) main()
