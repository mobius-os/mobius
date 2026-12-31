// The mounted owner-block and foot panel suites' harness: a mounted shell, and
// screenshots of it for a person to look at.
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'

export { mountedShell, settled } from './mountedShellHarness.js'

export async function shot(page, name) {
  if (!process.env.QA_SHOTS_DIR) return
  await mkdir(process.env.QA_SHOTS_DIR, { recursive: true })
  await page.screenshot({ path: join(process.env.QA_SHOTS_DIR, name) })
}
