/* Overlays opened inside a workspace pane belong to that pane: they centre in
   it and inert only it (components/ui/PaneHost.jsx). This check keeps the two
   ways a component escapes its pane out of the source unless they are
   deliberately window-scoped: a createPortal straight into document.body
   (never allowed; window scope is useOverlayHost('window')), and a CSS rule
   with position: fixed (allowed per selector in pane-overlay-allowlist.json,
   each with its reason). */
import { readFile, readdir } from 'node:fs/promises'
import { dirname, join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'
import { bodyPortalCount, fixedPositionSelectors, paneOverlayFailures } from './pane-overlay-rules.mjs'

const frontendRoot = join(dirname(fileURLToPath(import.meta.url)), '..')
const sourceRoot = join(frontendRoot, 'src')
const allowlistPath = join(frontendRoot, 'pane-overlay-allowlist.json')

async function sourceFiles(directory) {
  const entries = await readdir(directory, { withFileTypes: true })
  const nested = await Promise.all(entries.map(async entry => {
    const path = join(directory, entry.name)
    if (entry.isDirectory()) return entry.name === '__tests__' ? [] : sourceFiles(path)
    return /\.(css|jsx?)$/.test(entry.name) && !/\.(test|hooktest)\.js$/.test(entry.name) ? [path] : []
  }))
  return nested.flat()
}

const fixed = {}
const portals = {}
for (const path of await sourceFiles(sourceRoot)) {
  const file = relative(frontendRoot, path)
  const source = await readFile(path, 'utf8')
  if (path.endsWith('.css')) {
    const selectors = fixedPositionSelectors(source)
    if (selectors.length) fixed[file] = selectors
  } else if (source.includes('createPortal(')) {
    portals[file] = bodyPortalCount(source)
  }
}
const allowlist = JSON.parse(await readFile(allowlistPath, 'utf8'))
const failures = paneOverlayFailures({ fixed, portals }, allowlist)
if (failures.length) {
  console.error('Pane overlay check failed:')
  for (const failure of failures) console.error(`  - ${failure}`)
  process.exitCode = 1
} else {
  const count = Object.values(fixed).reduce((sum, list) => sum + list.length, 0)
  console.log(`Pane overlays: no document.body portals; ${count} window-scoped fixed rules, each allowlisted`)
}
