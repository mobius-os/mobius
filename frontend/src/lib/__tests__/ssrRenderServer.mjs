// Loads real .jsx for component tests that render it with react-dom/server.
//
// Without plugins the components are imported straight through the suite's
// --loader (vite-env-loader.mjs), which gives them the real React once a test
// imports this file. A Vite server is only started for a test that replaces
// modules or bundles a package: it transforms every library module again for
// each test file, which cost seconds per file. Create every such server here so
// they all share one memory-bounded configuration: a test server renders once
// and exits, so it skips the background work a dev server does for a browser.
const FRONTEND = new URL('../../../', import.meta.url)

const directLoader = {
  ssrLoadModule: id => import(id.startsWith('/src/') ? new URL(`.${id}`, FRONTEND).href : id),
  close: async () => {},
}

export async function createSsrRenderServer({
  noExternal = [],
  plugins = [],
  configFile,
} = {}) {
  if (!plugins.length && !noExternal.length) return directLoader
  const { createServer } = await import('vite')
  return createServer({
    configFile,
    // The default loader bundles vite.config.js to a temporary file in the
    // nearest node_modules, which may be a read-only borrowed tree. The
    // runner evaluates it in memory, as the production build already does.
    configLoader: 'runner',
    appType: 'custom',
    logLevel: 'error',
    server: {
      middlewareMode: true,
      hmr: false,
      ws: false,
      // Watch nothing. The watcher follows symlinks under the project root,
      // so a linked dependency tree (as scripts/wt-npm.sh lends a worktree)
      // made each server crawl all of it. `watch: null` cannot express this:
      // Vite drops null values when merging inline config over vite.config.js.
      watch: { ignored: () => true },
    },
    // The SDK UI package uses extensionless internal ESM imports that native
    // Node resolution cannot load, so server rendering bundles it.
    ssr: { noExternal: ['@openai/apps-sdk-ui', ...noExternal] },
    plugins: [...plugins, withoutDepOptimizer],
  })
}

// Server rendering never uses the browser dependency pre-bundle. Left on,
// every server wrote it into the one cache directory that parallel test files
// share, rebuilt it whenever the previous test's configuration differed, and
// two files committing at once crashed one with ENOTEMPTY on the rename into
// `deps`. Vite turns the optimizer off only for `noDiscovery` with an empty
// `include`, and @vitejs/plugin-react adds its runtimes to `include` from its
// own config hook. Inline config cannot empty a list (Vite concatenates
// arrays when merging), so this hook runs after the others and replaces it.
const withoutDepOptimizer = {
  name: 'ssr-test-without-dep-optimizer',
  enforce: 'post',
  config(config) {
    config.optimizeDeps = { ...config.optimizeDeps, noDiscovery: true, include: [] }
  },
}
