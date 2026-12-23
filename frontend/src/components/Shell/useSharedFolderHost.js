/* Run this tab's shared-folder host for the shell's lifetime, bound to its system stream. */
import { useEffect } from 'react'
import { withSharedFolderHost } from '../../lib/sharedFolders/deferredHost.js'

export default function useSharedFolderHost(subscriptionId) {
  useEffect(() => {
    void withSharedFolderHost(host => host.startSharedFolderHost())
  }, [])
  useEffect(() => {
    void withSharedFolderHost(host => host.setSharedFolderSubscription(subscriptionId))
  }, [subscriptionId])
}
