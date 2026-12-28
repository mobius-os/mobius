// Pure presentation helpers for the notification preview, split out of the JSX
// so `node --test` covers them without a DOM.

import { parseNotificationTarget } from '../../lib/notificationTarget.js'

// The relative-time formatter is shared shell-wide; re-exported here so the
// notification preview's existing imports (and tests) stay put.
export { formatRelativeTime } from '../../lib/relativeTime.js'

// Row icon selection is keyed by source_type — a SERVER-controlled field —
// never by the row's `icon` URL, which an app-scoped sender writes free-form
// and therefore is untrusted (trust pre-flight §1). Unknown slugs get the
// default so a new producer degrades gracefully.
export const SOURCE_TYPE_ICONS = Object.freeze({
  system: 'system',
  agent: 'agent',
  chat: 'chat',
  app: 'app',
  platform_conflict: 'system',
})

export function iconKindForSource(sourceType) {
  return SOURCE_TYPE_ICONS[sourceType] ?? 'default'
}

// The buttons a push shows on a device (sw-push.js), offered in the bell too.
// Titles are app-authored text and targets pass the same fail-closed parser as
// the row's own; an Undo has no target and keeps its own control.
export function notificationButtons(notification) {
  if (!Array.isArray(notification?.actions)) return []
  return notification.actions.flatMap((item) => {
    const nav = parseNotificationTarget(item?.target)
    return nav && typeof item.title === 'string' && item.title.trim()
      ? [{ action: String(item.action), title: item.title, nav }] : []
  }).slice(0, 2)
}

export function notificationProgress(notification) {
  const { steps, current } = notification?.progress || {}
  return Array.isArray(steps) && Number.isInteger(current) && steps[current - 1] ? { steps, current } : null
}

export function mergeNotificationRows(history, sessionNotices) {
  return [...sessionNotices, ...history].sort((a, b) => (
    Date.parse(b.sent_at) - Date.parse(a.sent_at)
    || String(b.id).localeCompare(String(a.id))
  ))
}
