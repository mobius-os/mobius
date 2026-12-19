// Unsaved text typed in a project (a Knowledge draft, a file's typing), held
// in this tab's memory outside the project's screen. When a link guest's
// session ends (revoked, expired), the page replaces the whole project at
// once, so nothing can be read or written any more; this lets its end screen
// still show the guest the text only they typed, to copy. It holds only that
// text and the file it was for: no project data, no credentials, nothing kept
// past this tab.
const unsaved = new Map()

// One editor (useKeptDrafts, useKeptFileDrafts) reports its current unsaved
// text, by file, replacing what it reported before; [] forgets it.
export function reportUnsavedText(owner, entries) {
  for (const key of [...unsaved.keys()]) {
    if (key.startsWith(`${owner}\u0000`)) unsaved.delete(key)
  }
  for (const entry of entries) unsaved.set(`${owner}\u0000${entry.path}`, entry)
}

// Every unsaved text right now, as { path, label, text }.
export function unsavedTextSnapshot() {
  return [...unsaved.values()].map(entry => ({ ...entry }))
}
