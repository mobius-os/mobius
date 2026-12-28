/* The shell's way to this tab's shared folders. Nothing on the first screen
   needs them, so the code that reads and writes folders downloads once the
   shell is up instead of with it. */
import { recordClientError } from '../errorLog.js'

export const SHARED_FOLDER_COMMAND_EVENT = 'shared_folder_command'
export const SHARED_FOLDER_ACTIVITY_EVENT = 'shared_folder_activity'
export const SHARED_FOLDER_PAUSE_EVENT = 'shared_folder_pause'

const hostRuntime = () => import('./hostRuntime.js').catch(error => {
  recordClientError({ where: 'shared-folder-host', error })
  return null
})

let loading = null

/**
 * Call `run(host)` once the host code (hostRuntime.js) is here. Every call
 * waits for the one download, so calls run in the order they were made. If it
 * fails, this page shares no folders until it is reloaded, rather than taking
 * commands without its start; the server answers a command no tab took.
 */
export async function withSharedFolderHost(run, load = hostRuntime) {
  loading ??= load()
  const host = await loading
  return host ? run(host) : undefined
}
