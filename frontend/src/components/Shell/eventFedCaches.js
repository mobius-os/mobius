import {
  appSourceQueries,
  authQueries,
  chatAppArtifactQueries,
  modelQueries,
  notificationQueries,
  platformAutoUpdateQueries,
  settingsQueries,
  themeQueries,
} from '../../hooks/queries.js'
import { invalidateAllChatActivity } from '../ChatView/chatActivityQueries.js'

/** Reconcile event-owned state after a gap in the system stream. */
export function invalidateEventFedCachesAfterReconnect(queryClient) {
  return [
    themeQueries.invalidate(queryClient),
    modelQueries.registry.invalidate(queryClient),
    authQueries.provider.statuses.invalidate(queryClient),
    // A missed model_providers_changed would leave Settings' background draft
    // holding a turned-off provider's placeholder row.
    queryClient.invalidateQueries({ queryKey: settingsQueries.owner.key, exact: true }),
    platformAutoUpdateQueries.current.refresh(queryClient),
    appSourceQueries.invalidate(queryClient),
    chatAppArtifactQueries.invalidateAll(queryClient),
    notificationQueries.approvals.invalidate(queryClient),
    invalidateAllChatActivity(queryClient),
    queryClient.invalidateQueries({ queryKey: ['projects', 'files'] }),
    queryClient.invalidateQueries({ queryKey: ['projects', 'git'] }),
  ]
}
