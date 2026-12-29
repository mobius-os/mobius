import { access, constants } from 'node:fs/promises'

/** Chromium for node:test browser checks: CHROME_BIN, or Playwright's own.
 * Without one, `launch` is null and the caller skips, keeping `npm test` usable
 * on a bare machine. In CI, and under scripts/wt-npm.sh, which sets
 * MOBIUS_REQUIRE_BROWSER_TESTS, a missing browser throws instead, so a run
 * cannot pass without its browser tests. */
export async function findChromium(purpose) {
  let chromium
  try { ({ chromium } = await import('@playwright/test')) } catch { chromium = null }
  const executablePath = process.env.CHROME_BIN || chromium?.executablePath()
  let missing = chromium ? null : '@playwright/test is not installed; run `npm ci` at the repository root'
  if (chromium) {
    try { await access(executablePath, constants.X_OK) } catch {
      if (process.env.CHROME_BIN) throw Error(`CHROME_BIN is not an executable Chromium path: ${process.env.CHROME_BIN}`)
      missing = `no Chromium at ${executablePath}; set CHROME_BIN, or run \`npx playwright install chromium\` at the repository root`
    }
  }
  if (missing && (process.env.CI || process.env.MOBIUS_REQUIRE_BROWSER_TESTS)) throw Error(`Cannot run ${purpose}: ${missing}.`)
  return {
    skip: missing ? `Skipped ${purpose}: ${missing}.` : false,
    launch: missing
      ? null
      : () => chromium.launch({ executablePath, args: ['--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage'] }),
  }
}
