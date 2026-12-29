// The Vite server every test that loads the app into Chromium starts: the real
// vite.config.js, serving /src to one page through the test's own HTTP server.
// Create it here so they all share one memory-bounded configuration.
import { createServer } from 'vite'
import { fileURLToPath } from 'node:url'

const FRONTEND = fileURLToPath(new URL('../../../', import.meta.url))

/** `cacheDir` is a directory of the test's own, which it removes afterwards:
 * two servers sharing one dependency cache overwrite each other's. */
export function createPageTestServer(cacheDir) {
  return createServer({
    root: FRONTEND,
    cacheDir,
    configFile: `${FRONTEND}vite.config.js`,
    // Evaluated in memory: the default loader writes a temporary file into
    // node_modules, which may be a read-only borrowed tree.
    configLoader: 'runner',
    appType: 'custom',
    logLevel: 'error',
    server: {
      middlewareMode: true,
      hmr: false,
      // Watch nothing: the page loads once. The watcher follows the linked
      // dependency tree scripts/wt-npm.sh lends a worktree, which added about
      // 300 MB and doubled the start-up time of every mounted test.
      // (`watch: null` is dropped when Vite merges it over vite.config.js.)
      watch: { ignored: () => true },
    },
  })
}
