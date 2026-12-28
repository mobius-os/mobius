import { recordClientError } from './errorLog.js'
import { ownerStore } from './workspaceStorage.js'

const BOOT_FAILURE_KEY = 'mobius:boot-failure'

/**
 * Reports the startup failure index.html kept, if there is one.
 *
 * A page that could not load its modules cannot run the error log, so its boot
 * script leaves a record and the next launch that works sends it. The time is
 * part of the message so two failures are never collapsed as duplicates.
 */
export function reportBootFailure() {
  try {
    const store = ownerStore()
    const raw = store?.getItem(BOOT_FAILURE_KEY)
    if (!raw || !store.getItem('token')) return
    store.removeItem(BOOT_FAILURE_KEY)
    const failure = JSON.parse(raw)
    const files = failure.files.map(({ file, state }) => `${file} (${state})`).join(', ')
    recordClientError({
      where: 'boot',
      message: `Möbius failed to load at ${failure.at}: ${failure.reason} after ${failure.afterMs} ms; `
        + `online: ${failure.online}; retried automatically: ${failure.retried}; files: ${files}`,
    })
  } catch {
    /* an unreadable record is not worth disturbing a launch that works */
  }
}
