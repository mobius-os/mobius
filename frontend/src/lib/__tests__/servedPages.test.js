// A page is bundled once and reused, so the one thing that must never happen is
// a test opening an old copy of the app.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdir, mkdtemp, readdir, readFile, rename, rm, stat, symlink, utimes, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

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

// Each import stands for another test file's process.
let runs = 0
const ICONS = '/src/lib/__tests__/projectIcons.fixture.jsx'
const page = async () => (await import(`./servedPages.mjs?run=${runs += 1}`)).packedPage(ICONS)
const PAGES = process.env.MOBIUS_TEST_PAGES

test('a bundle is made once, and later runs with the same source reuse it', async () => {
  const [first, other] = await Promise.all([page(), page()])
  assert.equal(first.folder, other.folder)
  assert.deepEqual(await readdir(PAGES), [first.id], 'two at once make one, and leave nothing else')
  const made = (await stat(join(first.folder, first.script))).mtimeMs
  const later = await page()
  assert.equal((await stat(join(later.folder, later.script))).mtimeMs, made)
  const code = await readFile(join(later.folder, later.script), 'utf8')
  assert.match(code, /react-dom.*development/, 'React reports mistakes, as in the dev server')
})

test('a page taken away while open is made again, past a stopped run, and leftovers go', async () => {
  const { packedPage } = await import(`./servedPages.mjs?run=${runs += 1}`)
  const { id, folder, script } = await packedPage(ICONS)
  await rm(folder, { recursive: true })
  await symlink('999999999', join(PAGES, `${id}.turn`))
  assert.equal((await packedPage(ICONS)).folder, folder)
  await stat(join(folder, script))

  const old = new Date(Date.now() - 2 * 60 * 60 * 1000)
  for (const left of ['making-1', 'unused']) {
    await mkdir(join(PAGES, left))
    await utimes(join(PAGES, left), old, old)
  }
  await page()
  assert.deepEqual(await readdir(PAGES), [id])
})
