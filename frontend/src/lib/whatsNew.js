/**
 * "What's new" after an update: each entry is announced once per device in the
 * notification center (the bell's count, a row with a short body and an
 * action). It keeps coming back on each load until the owner has seen it in
 * the bell or used its action, so a reload never swallows it unseen.
 *
 * Add an entry with a new id when a release brings something people should
 * know about; never reuse an id.
 */
export const WHATS_NEW = [
  {
    id: 'customization-2026-12',
    title: 'New in Settings: Customization',
    body: 'Accent, corners, text size, chat width and the sidebar, your way.',
    actionLabel: 'Open Customization',
    settingsPage: 'customization',
  },
]

const STORE_KEY = 'mobius:whats-new-seen:v1'

function ownerStore() {
  try { return globalThis.localStorage || null } catch { return null }
}

function readSeen(store) {
  try {
    const list = JSON.parse(store?.getItem(STORE_KEY) || '[]')
    return Array.isArray(list) ? list : []
  } catch { return [] }
}

export function unseenWhatsNew(store = ownerStore(), entries = WHATS_NEW) {
  const seen = new Set(readSeen(store))
  return entries.filter((entry) => !seen.has(entry.id))
}

export function markWhatsNewSeen(id, store = ownerStore()) {
  const seen = readSeen(store)
  if (seen.includes(id)) return
  try { store?.setItem(STORE_KEY, JSON.stringify([...seen, id])) } catch { /* private mode: shows again next load */ }
}
