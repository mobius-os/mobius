// node packPage.mjs MODULE OUT_DIR ID: bundle one test page (a fixture module or
// a stylesheet, as '/src/…') into OUT_DIR. servedPages.mjs runs it as its own
// process, so the test that asked keeps none of the bundler's memory.
import { writeFile } from 'node:fs/promises'
import { join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'

const FRONTEND = fileURLToPath(new URL('../../../', import.meta.url))
const [module, outDir, id] = process.argv.slice(2)

// The app as its dev server builds it: React's development build, and
// import.meta.env.DEV true.
process.env.NODE_ENV = 'development'
const { build, loadConfigFromFile } = await import('vite')
const { config } = await loadConfigFromFile(
  { command: 'serve', mode: 'development' }, join(FRONTEND, 'vite.config.js'), FRONTEND, 'error', undefined, 'runner',
)
const plugins = (await Promise.all(config.plugins.flat(Infinity)))
  .flat(Infinity)
  // What only a release needs: the service worker, and stamps in index.html.
  .filter(plugin => plugin && !/^(vite-plugin-pwa|mobius-)/.test(plugin.name))

/** A part with a file of its own keeps that file's path, so a test can hold or
 * fail it by name. One shared between parts is named after its last file (the
 * one it is for, after what that file needs) with `~shared`: the two would
 * otherwise want the same name. A part is code whatever file it came from. */
function partName({ facadeModuleId, moduleIds }) {
  const path = (facadeModuleId ?? moduleIds.findLast(id => !/\.css(\?|$)/.test(id)))?.split('?')[0]
  if (!path?.startsWith('/')) return 'shared/[name]-[hash].js'
  const library = path.lastIndexOf('/node_modules/')
  const name = library < 0 ? relative(FRONTEND, path) : path.slice(library + 1)
  const [, stem, ending] = /^(.+?)(\.(?:m?js|jsx))?$/.exec(name)
  return `${stem}${facadeModuleId ? '' : '~shared'}${ending ?? '.js'}`
}

const { output } = await build({
  root: FRONTEND,
  mode: 'development',
  configFile: false,
  logLevel: 'error',
  publicDir: false,
  css: config.css,
  plugins,
  // The page keeps the app's own base ('/'); only its built files sit under one
  // address per page, since two pages split the app differently.
  experimental: { renderBuiltUrl: (file, { type }) => (type === 'public' ? undefined : `/@page/${id}/${file}`) },
  build: {
    outDir,
    emptyOutDir: true,
    minify: false,
    cssMinify: false,
    // One request per part, when the app asks for it: a test may count or fail it.
    modulePreload: false,
    reportCompressedSize: false,
    rolldownOptions: {
      input: { page: join(FRONTEND, module) },
      output: { entryFileNames: 'page.js', chunkFileNames: partName },
    },
  },
})
const bytes = output.reduce((sum, file) => sum + Buffer.byteLength(file.code ?? file.source), 0)
const entry = output.find(file => file.type === 'chunk' && file.isEntry)
await writeFile(join(outDir, 'page.json'), JSON.stringify({
  bytes,
  script: entry?.fileName ?? null,
  styles: module.endsWith('.css')
    ? output.filter(file => file.fileName.endsWith('.css')).map(file => file.fileName)
    : [...entry.viteMetadata.importedCss],
}))
