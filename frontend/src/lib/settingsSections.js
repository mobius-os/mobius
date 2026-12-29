// The stable ids of the Settings sections the shell can focus.
//
// One vocabulary for every way to reach a section: a mini-app's
// `moebius:open-settings` request, the agent's `open_item` with kind
// `settings`, and the `/shell/?settings=<id>` notification/deep-link target.
// The ids name what the owner sees, not the layout, so they survive Settings
// being reorganized; SettingsView maps each one to its current anchor.
// backend/app/routes/notify.py keeps the same closed set for its 422 check
// (pinned by backend/tests/test_notify_open_item.py), so add an id in both.
export const SETTINGS_SECTIONS = Object.freeze([
  'ai-providers',
  'background-agents',
  // Colors and layout, and "Let the agent change Möbius itself".
  'customization',
  // Whole sub-pages: Agents and apps › Devices (paired computers, and other
  // Möbius that can control this one), and Accounts › Shared Möbius.
  'devices',
  'github',
  // Accounts › Google: Gmail, Calendar and Drive (connection_managers).
  'google',
  // A whole sub-page too: Settings › Keys.
  'keys',
  'models',
  // Whole sub-pages: Accounts › Möbius, and AI providers › Möbius (credit,
  // trial and Möbius models).
  'mobius-account',
  'mobius-models',
  'shared-mobius',
  // Möbius's own updates. Apps ask `runtimeFeatures.settingsUpdates` first.
  'updates',
])

/** The sub-page a section id opens, or null for a section on the overview. */
export function settingsSectionPage(section) {
  if (section === 'mobius-account') return 'mobius-account'
  if (section === 'mobius-models') return 'mobius'
  if (section === 'keys') return 'keys'
  if (section === 'devices') return 'devices'
  if (section === 'shared-mobius') return 'shared-mobius'
  return null
}

const KNOWN = new Set(SETTINGS_SECTIONS)

/**
 * The request Settings navigates to: a section to focus, or a whole page such
 * as one provider's (`{ page }`). Null opens Settings without a target. The
 * nonce makes a repeat of the same request navigate again.
 */
export function settingsFocusRequest(section, { page = null } = {}, nonce = Date.now()) {
  return section || page ? { section: section || null, page, nonce } : null
}

/** A known section id, or null for Settings without a focused section. */
export function settingsSectionOrNull(value) {
  return typeof value === 'string' && KNOWN.has(value) ? value : null
}

/**
 * The section a mini-app's `moebius:open-settings` request focuses: the one it
 * names when known, otherwise AI providers.
 */
export function requestedSettingsSection(value) {
  return settingsSectionOrNull(value) ?? 'ai-providers'
}

/**
 * The `/shell/?settings=<id>` link that answers the same request from a host
 * that hands navigation to the workspace (a standalone app page, a chat
 * transcript), focusing the same section.
 */
export function settingsDeepLink(value) {
  return `/shell/?${new URLSearchParams({ settings: requestedSettingsSection(value) })}`
}
