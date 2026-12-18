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
// meanwhile (`reopenKeptDraft`). Every editor (a tab, a page load) keeps its
// own version, marked with its `writer`: it replaces or forgets only that
// version, and the one it reopened, so two tabs typing in one file never
// erase each other's. A version is forgotten once saved or discarded.
//
// Every version is a storage record of its own, written once under a key no
// other version uses, then removed whole. Tabs share the owner's storage with
// no lock between them, so a read, change and write of one shared value
// could lose another tab's write made in between; a record only its writer
// writes cannot be.
//
// Whose: each draft belongs to the sign-in it was typed under (`session`).
// An editor stops writing once that sign-in ends or changes, and only that
// sign-in's drafts are offered back. The owner's storage keeps them across
// visits, and the keys start with `draft:` so signing out clears them with
// the owner's other drafts (ownerDraftStorage.js). A link guest's typing
// stays in their tab, marked with the project and membership of their
// access, and their end screen lists only theirs (ProjectShare.jsx).

import { getToken, isEphemeralAuth } from '../api/client.js'
import { mergeText } from './textMerge.js'
import { localStore } from './workspaceStorage.js'

export const KEPT_FILE_DRAFT_PREFIX = 'draft:project-file:'
// Bounds: the newest drafts win. A full browser storage instead keeps the
// drafts it holds (`put`). A file too large to keep is still protected while
// its editor stays open.
export const MAX_KEPT_DRAFTS = 20
export const MAX_KEPT_CHARS = 1_000_000
export const KEPT_DRAFT_MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000

function draftStorage() {
  if (isEphemeralAuth()) {
    try { return globalThis.sessionStorage ?? null } catch { return null }
  }
  return localStore()
}

function tokenClaims(token) {
  try {
    const encoded = String(token).split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
    return JSON.parse(atob(encoded.padEnd(Math.ceil(encoded.length / 4) * 4, '=')))
  } catch { return null }
}

/**
 * The sign-in a link guest's `token` is for: its project and membership,
 * which a renewed pass keeps. An unreadable pass is one guest session.
 */
export function guestDraftSession(token) {
  const claims = tokenClaims(token)
  return claims?.project_id && claims.project_member
    ? `guest:${claims.project_id}:${claims.project_member}`
    : 'guest'
}

// Tells one owner credential from another without keeping the credential.
function fingerprint(text) {
  let first = 0x9e3779b9
  let second = 0x85ebca6b
  for (let index = 0; index < text.length; index += 1) {
    const code = text.charCodeAt(index)
    first = Math.imul(first ^ code, 2654435761)
    second = Math.imul(second ^ code, 1597334677)
  }
  first = Math.imul(first ^ (first >>> 16), 2246822507) ^ Math.imul(second ^ (second >>> 13), 3266489909)
  second = Math.imul(second ^ (second >>> 16), 2246822507) ^ Math.imul(first ^ (first >>> 13), 3266489909)
  return `${(second >>> 0).toString(36)}${(first >>> 0).toString(36)}`
}

// The sign-in typing is kept for now, or null when signed out. A shared-browser
// session keeps its identity when its credential is renewed; the owner's
// credential lasts the whole sign-in, so a sign-in in another tab (even one
// this page never saw signed out) is a different one.
function draftSession() {
  const token = getToken()
  if (!token) return null
  if (isEphemeralAuth()) return guestDraftSession(token)
  const claims = tokenClaims(token)
  if (claims?.browser_grant) return `shared:${claims.browser_grant}:${claims.browser_session ?? ''}`
  return `owner:${fingerprint(token)}`
}

const isDraft = value => typeof value?.content === 'string' && typeof value.baseline === 'string'
  && typeof value.path === 'string' && Number.isFinite(value.at)

// Every kept record in `storage`, as { key, draft }; draft is null where the
// record is unreadable (the bounds drop it).
function records(storage) {
  const found = []
  try {
    for (let index = 0; index < storage.length; index += 1) {
      const key = storage.key(index)
      if (!key?.startsWith(KEPT_FILE_DRAFT_PREFIX)) continue
      let draft = null
      try { draft = JSON.parse(storage.getItem(key)) } catch { /* unreadable */ }
      found.push({ key, draft: isDraft(draft) ? { ...draft, key } : null })
    }
  } catch { /* storage unavailable */ }
  return found
}

const fresh = (draft, now) => now - draft.at <= KEPT_DRAFT_MAX_AGE_MS

// The drafts that may still be offered back: the session's, within the age
// bound, newest first.
function liveDrafts(storage, session, now = Date.now()) {
  return records(storage).map(record => record.draft)
    .filter(draft => draft?.session === session && fresh(draft, now))
    .sort((a, b) => b.at - a.at)
}

function remove(storage, keys) {
  for (const key of keys) {
    try { if (key) storage.removeItem(key) } catch { /* storage unavailable */ }
  }
}

const sizeOf = draft => draft.content.length + draft.baseline.length

// The drafts the bounds keep: `first` (a write's new versions) ahead of the
// rest, then the newest.
function bounded(drafts, now, first = []) {
  const kept = []
  let chars = 0
  const rest = drafts.filter(draft => !first.includes(draft)).sort((a, b) => b.at - a.at)
  for (const draft of [...first, ...rest]) {
    if (!fresh(draft, now) || kept.length >= MAX_KEPT_DRAFTS || chars + sizeOf(draft) > MAX_KEPT_CHARS) continue
    kept.push(draft)
    chars += sizeOf(draft)
  }
  return kept
}

// Drops what the bounds no longer keep (and unreadable records), keeping
// first the records named in `first` (keys): a write's new versions and the
// earlier copies it still reserves.
function prune(storage, now, first = []) {
  const all = records(storage)
  const ahead = all.map(record => record.draft).filter(draft => draft && first.includes(draft.key))
  const kept = new Set(bounded(all.map(record => record.draft).filter(Boolean), now, ahead).map(draft => draft.key))
  remove(storage, all.filter(record => !kept.has(record.key)).map(record => record.key))
}

// Writes one record; whether it was written. A full storage refuses it and
// keeps every record it holds: making room by removing other drafts first
// would open a moment in which another tab can take that room, leaving
// neither the new version nor the one removed (localStorage has no
// transaction to make the two one step).
function put(storage, key, draft) {
  try { storage.setItem(key, JSON.stringify(draft)); return true } catch { return false }
}

let writers = 0
const newWriter = () => `${Math.random().toString(36).slice(2, 10)}-${(writers += 1)}`

/**
 * Offers back the newest kept draft of one file still worth offering, given
 * the file as it is now (`latest`: { content, revision }, or null when it is
 * no longer text): { kept, reopened }, where `reopened` is what to show
 * (`reopenKeptDraft`) and `kept` the version to `adopt`. Versions the file
 * already holds are forgotten on the way. null when there is nothing to offer.
 */
export function reopenFileDraft(scope, path, latest, { storage = draftStorage(), session = draftSession() } = {}) {
  if (!session) return null
  for (const kept of liveDrafts(storage, session).filter(draft => draft.scope === scope && draft.path === path)) {
    const reopened = reopenKeptDraft(kept, latest)
    if (reopened) return { kept, reopened }
    remove(storage, [kept.key])
  }
  return null
}

/** The newest kept draft of one file, as { content, baseline, revision, at }, or null. */
export function keptFileDraft(scope, path, { storage = draftStorage(), session = draftSession() } = {}) {
  const draft = session && liveDrafts(storage, session).find(candidate => candidate.scope === scope && candidate.path === path)
  return draft ? { content: draft.content, baseline: draft.baseline, revision: draft.revision, at: draft.at } : null
}

/**
 * Keeps one file source's unsaved typing in sync with browser storage, for
 * the sign-in it was created under. `note(unsaved)` hands it the current
 * { [path]: { content, baseline, revision } }; `flush()` writes what changed
 * and forgets each version it kept, or `adopt`ed (`reopenFileDraft`), of a
 * file that is no longer unsaved (saved, or discarded). Other versions
 * (another tab's, a file not reopened yet) are left alone. A new version
 * replaces the earlier one only once it is written: one the bounds or a full
 * storage refuse leaves the earlier copy kept. Once its sign-in ends or
 * changes it writes nothing more: signing out clears the storage after it.
 */
export function fileDraftKeeper(scope, { storage = draftStorage, session = draftSession } = {}) {
  const writer = newWriter()
  let count = 0
  // Cleared for good once the sign-in it was created under ends.
  let own = session()
  let noted = {}
  // Per file: the typing last written and its record, and the record
  // reopened here.
  const written = new Map()
  const adopted = new Map()
  return {
    scope,
    note(unsaved) { noted = unsaved },
    adopt(path, version) { adopted.set(path, version.key) },
    flush() {
      if (own && session() !== own) own = null
      const store = storage()
      if (!own || !store) return
      const forgotten = [...new Set([...written.keys(), ...adopted.keys()])].filter(path => !Object.hasOwn(noted, path))
      const changed = Object.entries(noted).filter(([path, draft]) => written.get(path)?.draft !== draft)
      if (!forgotten.length && !changed.length) return
      remove(store, forgotten.flatMap(path => [written.get(path)?.key, adopted.get(path)]))
      for (const path of forgotten) { written.delete(path); adopted.delete(path) }

      const now = Date.now()
      const versions = changed.map(([path, draft]) => ({
        scope, path, content: draft.content, baseline: draft.baseline, revision: draft.revision ?? null,
        at: now, writer, session: own, key: `${KEPT_FILE_DRAFT_PREFIX}${writer}:${(count += 1)}`,
      }))
      const earlier = path => [written.get(path)?.key, adopted.get(path)].filter(Boolean)
      // One retention decision for writing and pruning: a file's earlier
      // copy stays reserved until its new version is written, so a new
      // version is written only if it fits the bounds beside every version
      // already written here and every copy still reserved; one that does
      // not fit waits, its own earlier copy reserved in turn. Pruning then
      // keeps the same versions and copies first, so it never removes the
      // only copy of a file whose new version was refused.
      let standing = records(store).map(record => record.draft).filter(Boolean)
      const pending = new Set(changed.map(([path]) => path))
      const reserved = except => [...pending].filter(path => path !== except)
        .flatMap(path => standing.filter(kept => earlier(path).includes(kept.key) && fresh(kept, now)))
      const landed = []
      versions.forEach((version, index) => {
        const [path, typing] = changed[index]
        const replaced = new Set(earlier(path))
        const others = standing.filter(kept => !replaced.has(kept.key))
        const first = [...landed, version, ...reserved(path)]
        const kept = bounded(others, now, first)
        const { key, ...draft } = version
        if (!first.every(wanted => kept.includes(wanted)) || !put(store, key, draft)) return
        remove(store, [...replaced])
        standing = others
        pending.delete(path)
        landed.push(version)
        written.set(path, { draft: typing, key })
        adopted.delete(path)
      })
      prune(store, now, [...landed, ...reserved(null)].map(kept => kept.key))
    },
  }
}

/** The typing combined with the `latest` text line by line, or null where both changed the same lines. */
export function combineWithLatest(typing, latest) {
  const merged = mergeText(typing.baseline, typing.content, latest)
  return merged.clashes.length ? null : merged.text
}

/**
 * What reopening a file with a kept draft shows, given the file as it is now
 * (`latest`: { content, revision }), or null when there is nothing to offer
 * (the file already holds the draft). On the version it was typed on, the
 * draft comes back as typing, and saves itself like any other. Once the file
 * changed since, it comes back unsaved, beside the newer version
 * (`changedElsewhere`), for a choice: combine them (`combined`, the two
 * combined line by line, offered only where they changed different lines;
 * Combine computes it again from the typing then), keep it as a new file, or
 * load the latest. Never combined unasked: a draft whose save reached the
 * file just before the page went may already be in it. A file that is no
 * longer text (`latest` null) offers only keeping it as a new file or loading
 * the latest (`replaced`).
 */
export function reopenKeptDraft(kept, latest) {
  const draft = { content: kept.content, baseline: kept.baseline, revision: kept.revision }
  if (!latest) return { ...draft, changedElsewhere: { replaced: true } }
  if (kept.content === latest.content) return null
  if (kept.baseline === latest.content) return draft
  return {
    ...draft,
    changedElsewhere: {
      content: latest.content, revision: latest.revision, reopened: true,
      combined: combineWithLatest(kept, latest.content),
    },
  }
}

const toCopy = draft => ({ path: draft.path, label: 'File', text: draft.content })
// The sessions of one project's link guests share `guest:<project>:`.
const ofGuestsOf = projectId => draft => !!draft?.session?.startsWith(`guest:${projectId}:`)

/** The file typing one link guest's session (`guestDraftSession`) kept in this tab, newest first, to copy. */
export function guestFileTextToCopy(session, storage = draftStorage()) {
  return liveDrafts(storage, session).map(toCopy)
}

/**
 * A link guest's session of `projectId` ended: the file typing it kept in
 * this tab, to copy. The same project's typing from any other guest session
 * in this tab is forgotten.
 */
export function endGuestFileDrafts(projectId, session, storage = draftStorage()) {
  const others = records(storage).map(record => record.draft).filter(draft => ofGuestsOf(projectId)(draft) && draft.session !== session)
  remove(storage, others.map(draft => draft.key))
  return guestFileTextToCopy(session, storage)
}

/** Done with the end screen: the project's guest typing in this tab goes. */
export function forgetGuestFileDrafts(projectId, storage = draftStorage()) {
  remove(storage, records(storage).map(record => record.draft).filter(ofGuestsOf(projectId)).map(draft => draft.key))
}
