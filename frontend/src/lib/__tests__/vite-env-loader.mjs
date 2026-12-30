// Node ESM loader hook that substitutes Vite's `import.meta.env`
// for modules under test. Without this, api/client.js (and
// anything that transitively imports it) crashes under node:test
// because `import.meta.env` is a Vite-specific construct that
// only exists in the dev/build pipeline.
//
// Used by themeService.toggleTheme.test.js (themeService imports
// themeQueries from hooks/queries.js → api/client.js).
//
// Usage:
//   node --loader=./src/lib/__tests__/vite-env-loader.mjs --test ...

import { readFile } from 'node:fs/promises'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { createRequire } from 'node:module'
import { transformWithOxc } from 'vite'

const REACT_SHIM = new URL(
  '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs',
  import.meta.url,
).href
const REACT_QUERY_SHIM = new URL('./react-query-shim.mjs', import.meta.url).href
const BOUNDED_ASSERT = new URL('./boundedAssert.mjs', import.meta.url).href

// Modules whose `react` import is redirected to the hook shim so a test in
// this suite can drive them with renderHook (and their `@tanstack/react-query`
// import to react-query-shim.mjs, which runs on the same hooks). Opt-in per module rather than
// blanket: most files here are read as source text, and a global alias would
// silently swap React out from under anything that later imports for real.
const REACT_SHIMMED_MODULES = [
  '/components/AppIcon.jsx',
  '/components/Drawer/recentsByDate.js',
  '/components/SettingsView/GithubConnection.jsx',
  '/components/SettingsView/SharedFoldersSummary.jsx',
  '/components/SettingsView/useOtherDeviceFolders.js',
  '/components/SettingsView/useSettingsFocus.js',
  '/components/SettingsView/useWallet.js',
  '/components/SettingsView/useUpdateAgentChoice.jsx',
  '/components/Shell/useAppIntentNavigation.js',
  '/components/Shell/useShellUpdateController.js',
  '/components/Shell/useVisibleAppPresence.js',
  '/hooks/useSystemEventStream.js',
  '/hooks/useAuthedImageUrl.js',
  '/hooks/useSavedRow.js',
  '/hooks/useSharedFolders.js',
  '/hooks/mobiusAccountQueries.js',
  '/components/ChatView/useFileUpload.js',
  '/components/ChatView/usePaginationLifecycle.js',
  '/components/ChatView/hooks/useComposerDraftState.js',
  '/components/ChatView/hooks/useComposerHistory.js',
  '/components/ChatView/useScrollMode.js',
  '/hooks/useNavigation.js',
]

// Component tests render with react-dom, so the whole process keeps the real
// React once a test file imports ssrRenderServer.mjs.
let rendersComponents = false

export async function resolve(specifier, context, nextResolve) {
  if (specifier === 'node:assert/strict' && context.parentURL !== BOUNDED_ASSERT) {
    return { url: BOUNDED_ASSERT, shortCircuit: true, format: 'module' }
  }
  if (specifier.endsWith('/ssrRenderServer.mjs')) rendersComponents = true
  // The SDK's published ESM assumes bundler-style extension resolution. Let
  // rendered component tests use the same real icons as the Vite build.
  if (
    context.parentURL?.includes('/@openai/apps-sdk-ui/')
    && specifier.startsWith('.')
    && !/\.[a-z]+$/i.test(specifier)
  ) {
    // The published build uses both extensionless files and directory indexes.
    // Node's file-only ESM resolver cannot follow either bundler-style form.
    const resolved = createRequire(context.parentURL).resolve(specifier)
    return nextResolve(pathToFileURL(resolved).href, context)
  }

  if (specifier.endsWith('.css')) {
    return { url: 'data:text/javascript,export default {}', shortCircuit: true }
  }
  if (
    !rendersComponents
    && (specifier === 'react' || specifier === '@tanstack/react-query')
    && REACT_SHIMMED_MODULES.some(m => context.parentURL?.endsWith(m))
  ) {
    const url = specifier === 'react' ? REACT_SHIM : REACT_QUERY_SHIM
    return { url, shortCircuit: true, format: 'module' }
  }
  return nextResolve(specifier, context)
}

export async function load(url, context, nextLoad) {
  // Only intercept project sources — leave node_modules alone.
  if (
    url.startsWith('file://')
    && url.includes('/src/')
    && (url.endsWith('.js') || url.endsWith('.jsx'))
  ) {
    const path = fileURLToPath(url)
    const raw = await readFile(path, 'utf8')
    const patched = raw
      .replace(/import\.meta\.env\.BASE_URL/g, "'/'")
      .replace(/import\.meta\.env\.MODE/g, "'test'")
      .replace(/import\.meta\.env\.DEV/g, 'false')
      .replace(/import\.meta\.env\.PROD/g, 'false')
    if (url.endsWith('.jsx')) {
      const transformed = await transformWithOxc(patched, path, {
        lang: 'jsx',
        jsx: { runtime: 'automatic' },
        sourcemap: false,
      })
      return {
        format: 'module',
        source: transformed.code,
        shortCircuit: true,
      }
    }
    return {
      format: 'module',
      source: patched,
      shortCircuit: true,
    }
  }
  return nextLoad(url, context)
}
