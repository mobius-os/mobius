/* The shell's way to this tab's shared folders. Nothing on the first screen
   needs them, so the code that reads and writes folders downloads once the
   shell is up instead of with it. */

export const SHARED_FOLDER_COMMAND_EVENT = 'shared_folder_command'
export const SHARED_FOLDER_ACTIVITY_EVENT = 'shared_folder_activity'
export const SHARED_FOLDER_PAUSE_EVENT = 'shared_folder_pause'

let loading = null

/**
 * Call `run(host)` once the host code (hostRuntime.js) is here. Calls made
 * while it downloads wait for the same download, so they run in the order they
 * were made. After a failed download nothing runs and the next call tries
 * again; the server answers a command no tab took.
 */
export async function withSharedFolderHost(run, load = () => import('./hostRuntime.js')) {
  let host
  try {
    loading ??= load()
    host = await loading
  } catch {
    loading = null
    return undefined
  }
  return run(host)
}
