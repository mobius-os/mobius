/** The one way a browser test plants the workspace the shell boots from. */
import * as paneModel from '../frontend/src/components/Shell/paneModel.js'

/** Save `workspace` before the shell reads it, on every load of the page.
 *
 * Playwright runs init scripts in child frames too, and a test's mocked app
 * frame is same-origin with the shell (a real one is not). Without the
 * top-frame check, a mocked frame that loads late puts the starting workspace
 * back over whatever the shell saved since. */
export async function seedWorkspace(page, workspace) {
  await page.addInitScript(([key, blob]) => {
    if (window !== window.top) return
    try {
      localStorage.setItem(key, blob)
    } catch { /* private mode */ }
  }, [paneModel.STORAGE_KEY, paneModel.serializeWorkspace(workspace)])
}
