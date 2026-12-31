// The pages every browser test opens: a fixture module (*.fixture.jsx) mounted
// in #root, served over HTTP and opened in Chromium.
//
// Serving the source file by file, as the dev server does, cost each test file
// about 350 MB and seven seconds of processor time before its first page, and
// each page 667 requests. So a page is bundled once (packPage.mjs) and kept on
// disk, where every test file and checkout with the same source reuses it.
import { after, before } from 'node:test'
import { execFile } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'
import { createServer } from 'node:http'
import { createRequire } from 'node:module'
import { lstat, lutimes, mkdir, readdir, readFile, readlink, rename, rm, symlink, utimes } from 'node:fs/promises'
import { extname, join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import { findChromium } from './chromium.mjs'

const FRONTEND = fileURLToPath(new URL('../../../', import.meta.url))
const PACKER = fileURLToPath(new URL('./packPage.mjs', import.meta.url))
// Not $TMPDIR: scripts/wt-npm.sh gives each command its own, deleted with it.
const PACKS = process.env.MOBIUS_TEST_PAGES ?? `/tmp/mobius-test-pages-${process.getuid?.() ?? 'user'}`
const HOUR = 60 * 60 * 1000
const IN_USE = 10 * 60 * 1000
// A bundle of the whole app is about 16 MB, and small servers have about 1 GB.
const KEPT_BYTES = 300 * 1024 * 1024

const TYPES = {
  '.css': 'text/css', '.html': 'text/html', '.js': 'text/javascript', '.jsx': 'text/javascript',
  '.json': 'application/json', '.mjs': 'text/javascript', '.png': 'image/png', '.svg': 'image/svg+xml',
  '.wasm': 'application/wasm', '.woff2': 'font/woff2',
}

const gone = error => { if (error.code !== 'ENOENT') throw error }

/** Everything a bundle is made from: the source except the tests, which no page
 * loads and index.css keeps Tailwind from reading, the build settings and the
 * installed libraries. */
async function sourceFiles(root) {
  const files = ['node_modules/.package-lock.json']
  for (const entry of await readdir(root, { withFileTypes: true })) if (entry.isFile()) files.push(entry.name)
  for (const folder of ['scripts', 'src']) {
    for (const entry of await readdir(join(root, folder), { recursive: true, withFileTypes: true })) {
      if (!entry.isDirectory() && !/\.(hook)?test\.js$/.test(entry.name)) files.push(relative(root, join(entry.parentPath, entry.name)))
    }
  }
  return files.sort()
}

/** What the source is now. Read whole every time, so an edit to any of it always
 * reaches the next run. */
export async function sourceDigest(root = FRONTEND) {
  const hash = createHash('sha256').update(process.version)
  const files = await sourceFiles(root)
  for (const [index, bytes = ''] of (await Promise.all(files.map(file => readFile(join(root, file)).catch(gone)))).entries()) {
    hash.update(`\0${files[index]}\0${bytes.length}\0`).update(bytes)
  }
  return hash.digest('hex')
}

/** When each source file was last written. The same twice means nobody wrote to
 * any in between, not even to put an edit back. */
async function lastWrites() {
  const files = await sourceFiles(FRONTEND)
  return JSON.stringify(await Promise.all(files.map(async file => [file, (await lstat(join(FRONTEND, file)).catch(gone))?.ctimeMs])))
}

/** Take a folder away in one step, so nobody ever finds half of one. */
async function drop(folder) {
  const dropping = join(PACKS, `dropping-${randomUUID()}`)
  if (await rename(folder, dropping).then(() => true, () => false)) await rm(dropping, { recursive: true, force: true })
}

/** Bundles nobody used for an hour go, then the least recently used beyond
 * KEPT_BYTES; one used in the last few minutes may be open in a browser. */
async function tidy() {
  const kept = []
  for (const name of await readdir(PACKS).catch(() => [])) {
    const folder = join(PACKS, name)
    const age = Date.now() - ((await lstat(folder).catch(() => null))?.mtimeMs ?? Date.now())
    const { bytes } = JSON.parse(await readFile(join(folder, 'page.json'), 'utf8').catch(() => '{}'))
    if (age > HOUR) await drop(folder)
    else if (bytes) kept.push({ folder, age, bytes })
  }
  let total = 0
  for (const { folder, age, bytes } of kept.sort((one, other) => one.age - other.age)) {
    total += bytes
    if (total > KEPT_BYTES && age > IN_USE) await drop(folder)
  }
}

let tidied
const packs = new Map()

const used = (folder, now = new Date()) => utimes(folder, now, now)

/** The bundle of `module` ('/src/…'): `{ id, folder, script, styles }`. One that
 * another run's tidying took is made again. */
export async function packedPage(module) {
  if (!packs.has(module)) packs.set(module, pack(module))
  const packed = await packs.get(module)
  if (await used(packed.folder).then(() => true, gone)) return packed
  packs.delete(module)
  return packedPage(module)
}

async function pack(module) {
  await (tidied ??= tidy())
  await mkdir(PACKS, { recursive: true, mode: 0o700 })
  // Each round starts from the source as it is now.
  for (;;) {
    const writes = await lastWrites()
    const id = createHash('sha256').update(`${await sourceDigest()}\0${module}`).digest('hex').slice(0, 32)
    const folder = join(PACKS, id)
    try {
      await used(folder)
      return { id, folder, ...JSON.parse(await readFile(join(folder, 'page.json'), 'utf8')) }
    } catch (error) { gone(error) }
    // One process bundles a page while the others that need it wait: together,
    // several bundlers of the whole app would take gigabytes. `turn` is a link
    // naming that process, so it exists and says whose it is in one step.
    const turn = join(PACKS, `${id}.turn`)
    try {
      await symlink(`${process.pid}`, turn)
    } catch (error) {
      if (error.code !== 'EEXIST') throw error
      while (await running(turn)) await new Promise(done => setTimeout(done, 100))
      await rm(turn, { force: true })
      continue
    }
    const made = join(PACKS, `making-${randomUUID()}`)
    const atIt = setInterval(() => { lutimes(turn, new Date(), new Date()).catch(() => {}) }, IN_USE / 10)
    try {
      await promisify(execFile)(process.execPath, [PACKER, module, made, id], { maxBuffer: 1 << 26 })
      // Written to meanwhile, the source may not be what this was made from.
      if (await lastWrites() !== writes) continue
      // Two processes can both take over from a stopped one; either bundle is good.
      await rename(made, folder).catch(error => { if (!/ENOTEMPTY|EEXIST/.test(error.code)) throw error })
    } finally {
      clearInterval(atIt)
      await rm(made, { recursive: true, force: true })
      if (await readlink(turn).catch(() => null) === `${process.pid}`) await rm(turn, { force: true })
    }
  }
}

/** Whether the process that took `turn` is still at it. One that is renews the
 * link; ten minutes without that, its number may be another process's. */
async function running(turn) {
  try {
    const { mtimeMs } = await lstat(turn)
    return Date.now() - mtimeMs < IN_USE && process.kill(Number(await readlink(turn)), 0)
  } catch { return false }
}

/** The stylesheets `module` imports, in order, as the app builds them. */
export async function packedStyles(module) {
  const { folder, styles } = await packedPage(module)
  return (await Promise.all(styles.map(file => readFile(join(folder, file), 'utf8')))).join('\n')
}

const LIBRARY_FILES = {
  // The image build copies PDF.js's worker there (Dockerfile).
  '/vendor/pdfjs/pdf.worker.mjs': 'pdfjs-dist/build/pdf.worker.mjs',
}

/** The file behind a request, or null: a bundle's own, a stylesheet asked for
 * as '/src/….css', a library file, or one of public/. */
async function fileBehind(pathname) {
  const [, id, inPack] = /^\/@page\/([^/]+)\/(.+)$/.exec(pathname) ?? []
  if (id) {
    await used(join(PACKS, id)).catch(gone)
    return join(PACKS, id, inPack)
  }
  if (/^\/src\/.+\.css$/.test(pathname)) {
    const { folder, styles } = await packedPage(pathname)
    return join(folder, styles[0])
  }
  if (LIBRARY_FILES[pathname]) return createRequire(import.meta.url).resolve(LIBRARY_FILES[pathname])
  return join(FRONTEND, 'public', pathname)
}

/** Serve `at` and every path below it as a page showing the fixture module
 * `fixtureFor(url)` names. `styles` are the stylesheets a test adds to the page
 * itself ('/src/….css'). Returns `{ origin, close }`. */
export async function servePages(fixtureFor, { at = '/shell/', bodyStyle = '', styles = [] } = {}) {
  const page = async url => {
    const { id, script, styles: imported } = await packedPage(fixtureFor(url))
    return '<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">'
      + imported.map(file => `<link rel="stylesheet" href="/@page/${id}/${file}">`).join('')
      + `</head><body style="${bodyStyle}"><div id="root"></div><script type="module" src="/@page/${id}/${script}"></script></body></html>`
  }
  // Bundled before the first test asks, outside any page's own time limits.
  await Promise.all([page(at), ...styles.map(packedPage)])
  const server = createServer(async (request, response) => {
    // An embedded chat's sandboxed frame has no origin of its own.
    if (request.headers.origin === 'null') response.setHeader('Access-Control-Allow-Origin', '*')
    try {
      const { pathname } = new URL(request.url, 'http://page')
      if (pathname.startsWith(at)) {
        response.writeHead(200, { 'Content-Type': 'text/html' }).end(await page(request.url))
        return
      }
      const file = await fileBehind(decodeURIComponent(pathname))
      const bytes = await readFile(file).catch(() => null)
      if (!bytes) response.writeHead(404).end()
      else response.writeHead(200, { 'Content-Type': TYPES[extname(file)] ?? 'application/octet-stream' }).end(bytes)
    } catch (error) {
      process.stderr.write(`Page server: ${error.stderr || error.stack}\n`)
      response.writeHead(500).end()
    }
  })
  await new Promise(done => server.listen(0, '127.0.0.1', done))
  return {
    origin: `http://127.0.0.1:${server.address().port}`,
    async close() {
      server.closeAllConnections()
      await new Promise(done => server.close(done))
    },
  }
}

/** `servePages` and a browser for one test file's tests. The returned object's
 * `origin` and `browser` are set once `before` has run; `skip` is a test option. */
export async function servedPages(fixtureFor, purpose, options) {
  const { skip, launch } = await findChromium(purpose)
  const served = { skip, origin: null, browser: null }
  let pages
  before(async () => {
    if (skip) return
    pages = await servePages(fixtureFor, options)
    served.origin = pages.origin
    served.browser = await launch()
  })
  after(async () => {
    await served.browser?.close()
    await pages?.close()
  })
  return served
}
