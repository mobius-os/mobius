import { test } from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { copyFile, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

/** What findChromium answers in a folder of its own, where only the given
 * package can be found, with only the given settings. */
async function answer(t, { packageInstalled }, env = {}) {
  const dir = await mkdtemp(join(tmpdir(), 'find-chromium-'))
  t.after(() => rm(dir, { recursive: true, force: true }))
  await copyFile(resolve(import.meta.dirname, 'chromium.mjs'), join(dir, 'chromium.mjs'))
  if (packageInstalled) {
    const packageDir = join(dir, 'node_modules/@playwright/test')
    await mkdir(packageDir, { recursive: true })
    await writeFile(join(packageDir, 'package.json'), '{"type":"module","exports":"./index.js"}')
    await writeFile(join(packageDir, 'index.js'), "export const chromium = { executablePath: () => '/nowhere/chromium' }")
  }
  const child = spawnSync(process.execPath, ['--input-type=module', '-e',
    "const { findChromium } = await import('./chromium.mjs')\n"
    + "try { console.log(JSON.stringify(await findChromium('the example test'))) } catch (error) { console.log(JSON.stringify({ error: error.message })) }",
  ], { cwd: dir, env: { PATH: process.env.PATH, ...env }, encoding: 'utf8' })
  return JSON.parse(child.stdout)
}

const CASES = [
  ['the package', { packageInstalled: false }, /run `npm ci` at the repository root/],
  ['Chromium', { packageInstalled: true }, /no Chromium at \/nowhere\/chromium; .*npx playwright install chromium/],
]

for (const [missing, setup, remedy] of CASES) {
  test(`without ${missing} a browser test skips on its own and names the install it needs`, async t => {
    const { skip, launch } = await answer(t, setup)
    assert.match(skip, remedy)
    assert.equal(launch, null)
  })
  for (const setting of ['CI', 'MOBIUS_REQUIRE_BROWSER_TESTS']) {
    test(`without ${missing} a browser test fails under ${setting}`, async t => {
      const { error } = await answer(t, setup, { [setting]: '1' })
      assert.match(error, /^Cannot run the example test: /)
      assert.match(error, remedy)
    })
  }
}
