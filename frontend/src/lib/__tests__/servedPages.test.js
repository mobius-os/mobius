// A page is bundled once and reused, so the one thing that must never happen is
// a test opening an old copy of the app.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { copyFile, mkdir, mkdtemp, readdir, readFile, realpath, rename, rm, stat, symlink, utimes, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const scratch = await mkdtemp(join(tmpdir(), 'served-pages-'))
process.env.MOBIUS_TEST_PAGES = join(scratch, 'pages')
const { sourceDigest } = await import('./servedPages.mjs')
test.after(() => rm(scratch, { recursive: true, force: true }))

test('any change to what a page is made from changes what it is kept under; a test does not', async () => {
  const app = join(scratch, 'app')
  const write = async (file, text) => {
    await mkdir(join(app, file, '..'), { recursive: true })
    await writeFile(join(app, file), text)
  }
  for (const file of ['node_modules/.package-lock.json', 'index.html', 'package-lock.json', 'package.json', 'vite.config.js', 'scripts/density.mjs',
    'src/App.jsx', 'src/lib/__tests__/one.fixture.jsx']) await write(file, 'first')
  const seen = [await sourceDigest(app)]
  const changes = {
    'an edit of the same length and time': async () => {
      const { atime, mtime } = await stat(join(app, 'src/App.jsx'))
      await write('src/App.jsx', 'other')
      await utimes(join(app, 'src/App.jsx'), atime, mtime)
    },
    'a fixture': () => write('src/lib/__tests__/one.fixture.jsx', 'second'),
    'a build script': () => write('scripts/density.mjs', 'second'),
    'the locked libraries': () => write('package-lock.json', 'second'),
    'the installed libraries': () => write('node_modules/.package-lock.json', 'second'),
    'an environment file': () => write('.env', 'A=1'),
    'the build settings': () => write('vite.config.js', 'second'),
    'a new file': () => write('src/New.jsx', ''),
    'a renamed file': () => rename(join(app, 'src/New.jsx'), join(app, 'src/Newer.jsx')),
    'a deleted file': () => rm(join(app, 'src/Newer.jsx')),
  }
  for (const [what, change] of Object.entries(changes)) {
    await change()
    const now = await sourceDigest(app)
    assert.notEqual(now, seen.at(-1), what)
    seen.push(now)
  }
  await write('src/lib/__tests__/one.test.js', 'a test')
  await write('src/lib/__tests__/one.hooktest.js', 'a test')
  assert.equal(await sourceDigest(app), seen.at(-1))
})

// A small app of its own, with the same page server, so its source can change
// while a page of it is bundled.
const small = join(scratch, 'small')
const PAGE = '/src/page.js'
const write = text => writeFile(join(small, PAGE), `import 'react-dom/client'\nwindow.shown = '${text}'\n`)
await mkdir(join(small, 'src/lib/__tests__'), { recursive: true })
await mkdir(join(small, 'scripts'))
await symlink(await realpath(new URL('../../../node_modules', import.meta.url)), join(small, 'node_modules'))
await writeFile(join(small, 'package.json'), '{"type":"module"}')
await writeFile(join(small, 'vite.config.js'), 'export default { plugins: [] }')
for (const file of ['servedPages.mjs', 'packPage.mjs', 'chromium.mjs']) {
  await copyFile(new URL(file, import.meta.url), join(small, 'src/lib/__tests__', file))
}
await write('first')

// Each import stands for another test file's process.
let runs = 0
const run = () => import(`${pathToFileURL(join(small, 'src/lib/__tests__/servedPages.mjs'))}?run=${runs += 1}`)
const page = async () => (await run()).packedPage(PAGE)
const code = ({ folder, script }) => readFile(join(folder, script), 'utf8')
const PAGES = process.env.MOBIUS_TEST_PAGES

test('a bundle is made once, and later runs with the same source reuse it', async () => {
  const [first, other] = await Promise.all([page(), page()])
  assert.equal(first.folder, other.folder)
  assert.deepEqual(await readdir(PAGES), [first.id], 'two at once make one, and leave nothing else')
  const made = (await stat(join(first.folder, first.script))).mtimeMs
  const later = await page()
  assert.equal((await stat(join(later.folder, later.script))).mtimeMs, made)
  assert.match(await code(later), /react-dom.*development/, 'React reports mistakes, as in the dev server')
})

test('a page taken away while open is made again, past a stopped run, and leftovers go', async () => {
  const { packedPage } = await run()
  const { id, folder, script } = await packedPage(PAGE)
  await rm(folder, { recursive: true })
  await symlink('999999999', join(PAGES, `${id}.turn`))
  assert.equal((await packedPage(PAGE)).folder, folder)
  await stat(join(folder, script))

  const old = new Date(Date.now() - 2 * 60 * 60 * 1000)
  for (const left of ['making-1', 'unused']) {
    await mkdir(join(PAGES, left))
    await utimes(join(PAGES, left), old, old)
  }
  await page()
  assert.deepEqual(await readdir(PAGES), [id])
})

// Bundling has begun once the turn is taken, and has read the source once its
// page is written.
async function until(found) {
  while (!(await readdir(PAGES, { recursive: true })).some(name => found.test(name))) await new Promise(done => setTimeout(done, 2))
}

test('a page edited while it is bundled is never kept as the source before the edit', async () => {
  await write('second')
  const opened = page()
  await until(/\.turn$/)
  await write('edited')
  assert.match(await code(await opened), /shown = "edited"/)
  await write('second')
  assert.match(await code(await page()), /shown = "second"/)
})

test('nor is one whose edit was put back before the bundle was done', async () => {
  await write('third')
  const opened = page()
  await until(/\.turn$/)
  await write('edited meanwhile')
  await until(/^making-.*page\.js$/)
  await write('third')
  assert.match(await code(await opened), /shown = "third"/)
})

test('the shell stylesheet takes nothing from the tests, which its key leaves out', async () => {
  const { packedStyles } = await import('./servedPages.mjs')
  const css = await packedStyles('/src/index.css')
  assert.match(css, /--card-action-/)
  assert.doesNotMatch(css, /1234px/, 'mt-[1234px] is named only here')
})
