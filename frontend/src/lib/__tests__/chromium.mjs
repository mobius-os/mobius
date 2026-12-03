import { access, constants } from 'node:fs/promises'

/** Chromium for node:test browser checks. CI installs Playwright's Chromium and
 * must run them, so a missing browser fails there. Elsewhere CHROME_BIN or an
 * installed Playwright Chromium is used; without one `launch` is null and the
 * caller skips (not fails), keeping `npm test` usable on a bare machine. */
export async function findChromium(purpose) {
  let chromium
  try { ({ chromium } = await import('@playwright/test')) } catch { chromium = null }
  const executablePath = process.env.CHROME_BIN || chromium?.executablePath()
  let usable = !!chromium
  if (usable) {
    try { await access(executablePath, constants.X_OK) } catch {
      if (process.env.CHROME_BIN) throw Error(`CHROME_BIN is not an executable Chromium path: ${process.env.CHROME_BIN}`)
      usable = false
    }
  }
  if (!usable && process.env.CI) throw Error(`${purpose} requires Playwright Chromium in CI.`)
  return {
    skip: usable ? false : `Chromium not found; set CHROME_BIN to run ${purpose}.`,
    launch: usable
      ? () => chromium.launch({ executablePath, args: ['--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage'] })
      : null,
  }
}
