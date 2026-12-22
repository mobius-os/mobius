// Typing in a project file that has not saved yet, kept in this browser so a
// reload, a closed project, or a phone discarding the tab does not lose it.
// Typing saves itself a moment after each pause (ProjectFinder); what is kept
// here is only the text that has not reached the server: the last moment of
// typing, and drafts whose save failed. A co-edited file's typing is on the
// server once confirmed, so only what is not confirmed yet is kept here, on
// the confirmed text (which names no `revision`).
//
// Each draft is kept by its file source (`scope`: a project, a member's view
// of one, an app's source) and path, with the text it was typed on
// (`baseline`, `revision`), so reopening it can tell whether the file changed
// meanwhile (`reopenKeptDraft`). A path only says where the file was: the
// file there now may be another one (renamed or moved elsewhere, then
// replaced, even with the same text), and nothing in the browser can tell.
// So a draft reopened from storage never saves itself: it comes back beside
// the file for the person to choose (save it there, keep it as a new file,
// or discard it), and is always theirs to copy. Every editor (a tab, a page load) keeps its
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
// The one change a record takes in place is a rename this editor makes or
// sees (`move`): the path it names, so the draft is offered at the file's new
// name. Every record is written with room for that (`room`, spaces enough
// for a path of `PATH_ROOM`), so a rename rewrites it at the same size, which
// a full storage still accepts; a longer path is written when the storage has
// room for it. A record is never removed for a rename: one that cannot be
// renamed stays under its old path, where it is still only offered.
//
// Whose: each draft belongs to the sign-in it was typed under (`session`).
// An editor stops writing once that sign-in ends or changes, and only that
// sign-in's drafts are offered back. The owner's storage keeps them across
// visits, and the keys start with `draft:` so signing out clears them with
// the owner's other drafts (ownerDraftStorage.js). A link guest's typing
// stays in their tab, marked with the project and membership of their
// access, and their end screen lists only theirs (ProjectShare.jsx).

import { getToken, isEphemeralAuth } from '../api/client.js'
import { isAtOrUnder, movedPath } from './projectFinderNav.js'
import { mergeText } from './textMerge.js'
import { localStore } from './workspaceStorage.js'

export const KEPT_FILE_DRAFT_PREFIX = 'draft:project-file:'
// Bounds: what is kept stays. A new version is kept only if every kept draft
// still fits the bounds beside it (its own file's earlier copy aside); one
// that does not is not kept, and that file's earlier copy stays, as a full
// browser storage does (`put`). Nothing a writer keeps is removed by another
// to make room: tabs have no lock between them, so each choosing what to
// remove from its own view could remove what the other just kept. Two tabs
// writing at the very same moment may each go a little past the bounds
// instead; drafts leave once saved, discarded or past the age bound. A file
// too large to keep is still protected while its editor stays open.
export const MAX_KEPT_DRAFTS = 20
export const MAX_KEPT_CHARS = 1_000_000
export const KEPT_DRAFT_MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000
// The longest path (as stored) a record keeps room for.
export const PATH_ROOM = 1024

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
// record is unreadable (`dropExpired` removes it).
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

// Whether `drafts` (still fresh) fit the bounds together.
function fits(drafts) {
  return drafts.length <= MAX_KEPT_DRAFTS && drafts.reduce((chars, draft) => chars + sizeOf(draft), 0) <= MAX_KEPT_CHARS
}

// Drops records no writer can offer back any more: unreadable, or past the
// age bound. Every tab agrees on these, so removing them takes nothing
// another tab still keeps.
function dropExpired(storage, now) {
  remove(storage, records(storage).filter(record => !record.draft || !fresh(record.draft, now)).map(record => record.key))
}

// Writes one record; whether it was written. A full storage refuses it and
// keeps every record it holds: making room by removing other drafts first
// would open a moment in which another tab can take that room, leaving
// neither the new version nor the one removed (localStorage has no
// transaction to make the two one step).
function put(storage, key, draft) {
  try { storage.setItem(key, JSON.stringify(draft)); return true } catch { return false }
}

// A new record, with room for its path to change (`PATH_ROOM`).
function withRoom(draft) {
  return { ...draft, room: ' '.repeat(Math.max(0, PATH_ROOM - JSON.stringify(draft.path).length)) }
}

// The record at `key`, renamed from `from` to `to`: rewritten at the size it
// has, out of its own room, or else at the size its new path takes, when the
// storage has room for that. Neither: it stays as it is. Another writer's
// record never changes but by a rename, so rewriting it takes nothing that
// writer keeps.
function renameRecord(storage, key, from, to) {
  let text = null
  let kept = null
  try { text = storage.getItem(key); kept = JSON.parse(text) } catch { /* unreadable */ }
  if (!isDraft(kept) || !isAtOrUnder(kept.path, from)) return
  const renamed = { ...kept, path: movedPath(kept.path, from, to), room: '' }
  const spare = text.length - JSON.stringify(renamed).length
  if (spare >= 0 && put(storage, key, { ...renamed, room: ' '.repeat(spare) })) return
  put(storage, key, withRoom(renamed))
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

/**
 * Every file one source's kept drafts are for, newest first, as { path, key,
 * writer }, so the editor can list typing it has not reopened: a draft whose
 * file was moved or removed where this browser never saw it is found there,
 * not only by opening a file at its old path.
 */
export function keptFileDraftPaths(scope, { storage = draftStorage(), session = draftSession() } = {}) {
  if (!session) return []
  return liveDrafts(storage, session).filter(draft => draft.scope === scope)
    .map(draft => ({ path: draft.path, key: draft.key, writer: draft.writer ?? null }))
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
 * `discard(path)` forgets that file's typing at once, before the editor
 * holding it goes, so its last write cannot keep what the owner discarded.
 * `move(from, to)` carries the copies kept of a moved file or folder to its
 * new path at once, before the typing is noted there, this editor's and any
 * kept before (`renameRecord`), and each stays the copy a new version
 * replaces only once written: a rename never leaves the file without one.
 * `writer` names this keeper's records and `adoptedKey(path)` the record it
 * reopened for a file, so the guest's end screen can tell a kept copy of
 * text an open editor holds from another (ProjectShare.jsx).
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
  const keeper = {
    scope,
    writer,
    adoptedKey: path => adopted.get(path) ?? null,
    note(unsaved) { noted = unsaved },
    adopt(path, version) { adopted.set(path, version.key) },
    move(from, to) {
      noted = Object.fromEntries(Object.entries(noted).map(([path, draft]) => [movedPath(path, from, to), draft]))
      // Every record of this source and sign-in kept under the moved file
      // or folder goes along: this editor's, and any kept before (another
      // visit's, not reopened yet). Each keeps its key and size.
      const store = own && session() === own ? storage() : null
      if (store) {
        for (const { key, draft } of records(store)) {
          if (draft?.scope === scope && draft.session === own && isAtOrUnder(draft.path, from)) {
            renameRecord(store, key, from, to)
          }
        }
      }
      const moving = [...new Set([...written.keys(), ...adopted.keys()])].filter(path => isAtOrUnder(path, from))
      for (const path of moving) {
        const next = movedPath(path, from, to)
        const mine = written.get(path)
        const kept = adopted.get(path)
        written.delete(path)
        adopted.delete(path)
        if (mine) written.set(next, mine)
        if (kept) adopted.set(next, kept)
      }
    },
    discard(path) {
      if (!Object.hasOwn(noted, path) && !written.has(path) && !adopted.has(path)) return
      noted = Object.fromEntries(Object.entries(noted).filter(([candidate]) => candidate !== path))
      keeper.flush()
    },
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
      // A file's earlier copy is replaced only once its new version is
      // written, and a new version is written only if it fits the bounds
      // beside everything kept now: one that does not leaves its earlier
      // copy, and every other writer's drafts, as they are.
      let standing = records(store).map(record => record.draft).filter(kept => kept && fresh(kept, now))
      versions.forEach((version, index) => {
        const [path, typing] = changed[index]
        const replaced = new Set(earlier(path))
        const others = standing.filter(kept => !replaced.has(kept.key))
        const { key, ...draft } = version
        if (!fits([...others, version]) || !put(store, key, withRoom(draft))) return
        remove(store, [...replaced])
        standing = [...others, version]
        written.set(path, { draft: typing, key })
        adopted.delete(path)
      })
      dropExpired(store, now)
    },
  }
  return keeper
}

/** The typing combined with the `latest` text line by line, or null where both changed the same lines. */
export function combineWithLatest(typing, latest) {
  const merged = mergeText(typing.baseline, typing.content, latest)
  return merged.clashes.length ? null : merged.text
}

/**
 * What reopening a file with a kept draft shows, given the file as it is now
 * (`latest`: { content, revision }), or null when there is nothing to offer
 * (the file already holds the draft). The draft comes back unsaved, for a
 * choice (`changedElsewhere`, with `reopened`): it is kept by path alone,
 * which the file there now may only share (see the top of this file), so it
 * never saves itself. On the version it was typed on (`restored`): save it
 * here, keep it as a new file, or discard it. Once the file changed since,
 * beside the newer version: combine them (`combined`, the two combined line
 * by line, offered only where they changed different lines; Combine computes
 * it again from the typing then), keep it as a new file, or load the latest.
 * Never combined unasked: a draft whose save reached the file just before
 * the page went may already be in it. While a co-editing session holds
 * typing the file does not have yet (`latest.held`), Combine waits: the draft
 * may sit on that typing, whose absence would combine as its removal. A file
 * that is no longer text (`latest` null) offers only keeping it as a new file
 * or loading the latest (`replaced`); a file that is not there any more
 * (`latest.missing`), keeping it as a new file or closing it (`deleted`).
 */
export function reopenKeptDraft(kept, latest) {
  const draft = { content: kept.content, baseline: kept.baseline, revision: kept.revision }
  if (!latest) return { ...draft, changedElsewhere: { replaced: true } }
  if (latest.missing) return { ...draft, changedElsewhere: { deleted: true, reopened: true } }
  if (kept.content === latest.content) return null
  if (kept.baseline === latest.content) {
    return { ...draft, changedElsewhere: { content: latest.content, revision: latest.revision, reopened: true, restored: true } }
  }
  return {
    ...draft,
    changedElsewhere: {
      content: latest.content, revision: latest.revision, reopened: true,
      ...(latest.held ? { combined: null, held: true } : { combined: combineWithLatest(kept, latest.content) }),
    },
  }
}

// The record's key and writer tell it from text an open editor holds (`fileDraftKeeper`).
const toCopy = draft => ({ path: draft.path, label: 'File', text: draft.content, key: draft.key, writer: draft.writer ?? null })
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
