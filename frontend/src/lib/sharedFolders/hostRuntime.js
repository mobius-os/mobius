/* What the shell runs for shared folders, in one deferred chunk (see deferredHost.js). */
export {
  handleSharedFolderCommand, setSharedFolderSubscription, showSharedFolderActivity, startSharedFolderHost,
} from './folderHost.js'
export { applyRemotePause, stopEverywhere } from './folderActions.js'
