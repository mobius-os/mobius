// Opt in only these component modules (and the hooks the Updates view and its
// review run) to the existing hook harness. The ordinary Vite test
// loader still compiles their real JSX and dependencies.
const shim = new URL('../../components/ChatView/hooks/__tests__/react-hook-shim.mjs', import.meta.url).href
const boundaries = new URL('./confirmationBoundaries.mjs', import.meta.url).href
const notifications = '/components/NotificationsView/NotificationsView.jsx'
const updates = '/components/SettingsView/PlatformUpdates.jsx'
const updateRepair = ['/components/SettingsView/UpdateRepairAction.jsx', '/hooks/useAgentRepair.js']
const review = ['/components/SettingsView/UpdateReviewModal.jsx', '/hooks/useDialogFocus.js', '/hooks/useElapsedWhile.js']
// PlatformUpdates reads its pane host; outside any provider that is null.
const paneHost = '/components/ui/PaneHost.jsx'

export function resolve(specifier, context, nextResolve) {
  const parent = context.parentURL || ''
  if (specifier === 'react' && [notifications, updates, paneHost, ...updateRepair, ...review].some(path => parent.endsWith(path))) {
    return { url: shim, shortCircuit: true }
  }
  if (parent.endsWith(notifications) && (
    specifier === '@tanstack/react-query' || specifier === '../../hooks/queries.js'
  )) {
    return { url: boundaries, shortCircuit: true }
  }
  return nextResolve(specifier, context)
}
