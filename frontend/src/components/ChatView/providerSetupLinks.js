/* The setup link a model row's provider logo offers (ui/ModelOption `setup`). */
import { providerSetupTarget } from './providerRegistry.jsx'

/**
 * The setup link a provider's logo offers in the model picker, or null when
 * this host cannot open it (an embedded chat passes neither handler). A
 * built-in opens its Settings page; an app provider opens its app, where it
 * is connected.
 */
export function providerSetupLink(providerId, label, { onOpenProviderSettings, onOpenProviderApp } = {}) {
  const target = providerSetupTarget(providerId)
  if (target?.kind === 'settings' && onOpenProviderSettings) {
    return { label: `Open ${label} setup in Settings`, open: () => onOpenProviderSettings(target.page) }
  }
  if (target?.kind === 'app' && onOpenProviderApp) {
    return { label: `Open the ${label} app`, open: () => onOpenProviderApp(target.appId) }
  }
  return null
}

/**
 * The picker's link handlers for a host. An embedded chat cannot leave its
 * host, so it gets none and its logos stay plain. Otherwise each link closes
 * the picker first, then navigates.
 */
export function providerSetupHandlers({ embedded = false, onOpenProviderSettings, onOpenApp, close }) {
  if (embedded) return { onOpenProviderSettings: undefined, onOpenProviderApp: undefined }
  const closingFirst = open => open && (target => { close(); open(target) })
  return {
    onOpenProviderSettings: closingFirst(onOpenProviderSettings),
    onOpenProviderApp: closingFirst(onOpenApp),
  }
}
