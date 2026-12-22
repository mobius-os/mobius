// Unsaved Knowledge text, held in this tab's memory outside the project's
// screen. When a link guest's session ends (revoked, expired), the page
// replaces the whole project at once, so nothing can be read or written any
// more; this lets its end screen still show the guest the text only they
// typed, to copy. It holds only that text and the file it was for: no project
// data, no credentials, nothing kept past this tab.
const unsaved = new Map()

// One draft store (useKeptDrafts) reports its current unsaved drafts, by
// file, replacing what it reported before; [] forgets them.
export function reportUnsavedKnowledge(owner, entries) {
  for (const key of [...unsaved.keys()]) {
    if (key.startsWith(`${owner}\u0000`)) unsaved.delete(key)
  }
  for (const entry of entries) unsaved.set(`${owner}\u0000${entry.path}`, entry)
}

// Every unsaved draft right now, as { path, label, text }.
export function unsavedKnowledgeSnapshot() {
  return [...unsaved.values()].map(entry => ({ ...entry }))
}
