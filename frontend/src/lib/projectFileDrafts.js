// Typing in a project file that has not saved yet, kept in this browser so a
// reload, a closed project, or a phone discarding the tab does not lose it.
// Typing saves itself a moment after each pause (ProjectFinder); what is kept
// here is only the text that has not reached the server: the last moment of
// typing, and drafts whose save failed. A file being co-edited keeps its
// typing on the server instead, so it has nothing to keep here.
//
// Each draft is kept by its file source (`scope`: a project, a member's view
// of one, an app's source) and path, with the text it was typed on
// (`baseline`, `revision`), so reopening it can tell whether the file changed
// meanwhile (`reopenKeptDraft`). It is forgotten once saved or discarded.
//
// Whose browser storage: the owner's keeps it across visits, and the key
// starts with `draft:` so signing out clears it with the owner's other drafts
// (ownerDraftStorage.js). A link guest's session lives in one tab, so their
// text does too, and their end screen clears it (ProjectShare.jsx), so a
// later guest in the same tab never sees it.

import { isEphemeralAuth } from '../api/client.js'
import { mergeText } from './textMerge.js'
import { localStore } from './workspaceStorage.js'

export const KEPT_FILE_DRAFTS_KEY = 'draft:project-files'
// Bounds: the newest drafts win. A file too large to keep is still protected
// while its editor stays open.
export const MAX_KEPT_DRAFTS = 20
export const MAX_KEPT_CHARS = 1_000_000
export const KEPT_DRAFT_MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000

function draftStorage() {
  if (isEphemeralAuth()) {
    try { return globalThis.sessionStorage ?? null } catch { return null }
  }
  return localStore()
}

function readAll(storage) {
  try {
    const parsed = JSON.parse(storage?.getItem(KEPT_FILE_DRAFTS_KEY) || 'null')
    return Array.isArray(parsed?.drafts) ? parsed.drafts : []
  } catch { return [] }
}

const sizeOf = draft => draft.content.length + draft.baseline.length

// Newest first, within the bounds.
function bounded(drafts, now) {
  const kept = []
  let chars = 0
  for (const draft of [...drafts].sort((a, b) => b.at - a.at)) {
    if (now - draft.at > KEPT_DRAFT_MAX_AGE_MS || kept.length >= MAX_KEPT_DRAFTS) continue
    if (chars + sizeOf(draft) > MAX_KEPT_CHARS) continue
    kept.push(draft)
    chars += sizeOf(draft)
  }
  return kept
}

// `drafts` newest first. A full storage drops the oldest until the newer ones
// fit; when none fits, what was kept before stays.
function writeAll(storage, drafts) {
  if (!drafts.length) {
    try { storage.removeItem(KEPT_FILE_DRAFTS_KEY) } catch { /* storage unavailable */ }
    return
  }
  for (let count = drafts.length; count > 0; count -= 1) {
    try {
      storage.setItem(KEPT_FILE_DRAFTS_KEY, JSON.stringify({ drafts: drafts.slice(0, count) }))
      return
    } catch { /* full: try without the oldest */ }
  }
}

const sameFile = (draft, scope, path) => draft.scope === scope && draft.path === path

function update(storage, scope, kept, forgotten, now = Date.now()) {
  if (!storage) return
  const touched = new Set([...Object.keys(kept), ...forgotten])
  const others = readAll(storage).filter(draft => !(draft.scope === scope && touched.has(draft.path)))
  const fresh = Object.entries(kept).map(([path, draft]) => ({
    scope, path, content: draft.content, baseline: draft.baseline, revision: draft.revision ?? null, at: now,
  }))
  writeAll(storage, bounded([...others, ...fresh], now))
}

/** The kept draft of one file, as { content, baseline, revision, at }, or null. */
export function keptFileDraft(scope, path, storage = draftStorage()) {
  const draft = readAll(storage).find(candidate => sameFile(candidate, scope, path))
  return draft ? { content: draft.content, baseline: draft.baseline, revision: draft.revision, at: draft.at } : null
}

export function forgetFileDraft(scope, path, storage = draftStorage()) {
  if (keptFileDraft(scope, path, storage)) update(storage, scope, {}, [path])
}

/**
 * Keeps one file source's unsaved typing in sync with browser storage.
 * `note(unsaved)` hands it the current { [path]: { content, baseline,
 * revision } }; `flush()` writes what changed and forgets each file it kept
 * that is no longer unsaved (saved, or discarded). Drafts it never kept or
 * `adopt`ed (another tab's, a file not reopened yet) are left alone.
 */
export function fileDraftKeeper(scope, { storage = draftStorage } = {}) {
  let noted = {}
  // Per file: the draft last written, or null for one adopted from storage.
  const written = new Map()
  return {
    scope,
    note(unsaved) { noted = unsaved },
    adopt(path) { if (!written.has(path)) written.set(path, null) },
    flush() {
      const forgotten = [...written.keys()].filter(path => !Object.hasOwn(noted, path))
      const kept = Object.fromEntries(Object.entries(noted).filter(([path, draft]) => written.get(path) !== draft))
      if (!forgotten.length && !Object.keys(kept).length) return
      update(storage(), scope, kept, forgotten)
      for (const path of forgotten) written.delete(path)
      for (const [path, draft] of Object.entries(kept)) written.set(path, draft)
    },
  }
}

/**
 * What reopening a file with a kept draft shows, given the file as it is now
 * (`latest`: { content, revision }), or null when there is nothing to offer
 * (the file already holds the draft). On the version it was typed on, the
 * draft comes back as typing, and saves itself like any other. Once the file
 * changed since, it comes back unsaved, beside the newer version
 * (`changedElsewhere`), for a choice: combine them (`combined`, the two
 * combined line by line, offered only where they changed different lines),
 * keep it as a new file, or load the latest. Never combined unasked: a draft
 * whose save reached the file just before the page went may already be in it.
 */
export function reopenKeptDraft(kept, latest) {
  if (kept.content === latest.content) return null
  const draft = { content: kept.content, baseline: kept.baseline, revision: kept.revision }
  if (kept.baseline === latest.content) return draft
  const merged = mergeText(kept.baseline, kept.content, latest.content)
  return {
    ...draft,
    changedElsewhere: {
      content: latest.content, revision: latest.revision, reopened: true,
      combined: merged.clashes.length ? null : merged.text,
    },
  }
}

/** Every kept draft in this tab's storage, as the end screen lists unsaved text. */
export function keptFileTextToCopy(storage = draftStorage()) {
  return readAll(storage).map(draft => ({ path: draft.path, label: 'File', text: draft.content }))
}

export function forgetKeptFileDrafts(storage = draftStorage()) {
  try { storage?.removeItem(KEPT_FILE_DRAFTS_KEY) } catch { /* storage unavailable */ }
}
