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
// Whose: each draft belongs to the sign-in it was typed under (`session`).
// An editor stops writing once that sign-in ends, and only that sign-in's
// drafts are offered back. The owner's storage keeps them across visits, and
// the key starts with `draft:` so signing out clears it with the owner's
// other drafts (ownerDraftStorage.js). A link guest's typing stays in their
// tab, marked with the project and membership of their access, and their end
// screen lists only theirs (ProjectShare.jsx).

import { getToken, isEphemeralAuth } from '../api/client.js'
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

// The sign-in typing is kept for now, or null when signed out. The owner's
// storage, and a shared-browser grant's, already belong to that sign-in alone.
function draftSession() {
  const token = getToken()
  if (!token) return null
  return isEphemeralAuth() ? guestDraftSession(token) : 'signed-in'
}

function readAll(storage) {
  try {
    const parsed = JSON.parse(storage?.getItem(KEPT_FILE_DRAFTS_KEY) || 'null')
    return Array.isArray(parsed?.drafts) ? parsed.drafts : []
  } catch { return [] }
}

const fresh = (draft, now) => now - draft.at <= KEPT_DRAFT_MAX_AGE_MS

// The drafts that may still be offered back: the session's, within the age
// bound, newest first.
function liveDrafts(storage, session, now = Date.now()) {
  return readAll(storage)
    .filter(draft => draft.session === session && fresh(draft, now))
    .sort((a, b) => b.at - a.at)
}

const sizeOf = draft => draft.content.length + draft.baseline.length

// Newest first, within the bounds.
function bounded(drafts, now) {
  const kept = []
  let chars = 0
  for (const draft of [...drafts].sort((a, b) => b.at - a.at)) {
    if (!fresh(draft, now) || kept.length >= MAX_KEPT_DRAFTS) continue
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

// One editor's draft of one file, as written at one moment.
const sameVersion = (draft, version) => !!version
  && draft.path === version.path && draft.writer === version.writer && draft.at === version.at

// Replaces the drafts `replaces` picks with `added`. A new version that does
// not fit the bounds leaves the one it would have replaced.
function update(storage, replaces, added, now) {
  if (!storage) return
  const all = readAll(storage)
  const replaced = all.filter(replaces)
  let next = bounded([...all.filter(draft => !replaces(draft)), ...added], now)
  const refused = new Set(added.filter(draft => !next.includes(draft)).map(draft => draft.path))
  if (refused.size) next = bounded([...next, ...replaced.filter(draft => refused.has(draft.path))], now)
  writeAll(storage, next)
}

let writers = 0
const newWriter = () => `${Math.random().toString(36).slice(2, 10)}-${(writers += 1)}`

/**
 * Offers back the newest kept draft of one file still worth offering, given
 * the file as it is now (`latest`: { content, revision }): { kept, reopened },
 * where `reopened` is what to show (`reopenKeptDraft`) and `kept` the version
 * to `adopt`. Versions the file already holds are forgotten on the way.
 * null when there is nothing to offer.
 */
export function reopenFileDraft(scope, path, latest, { storage = draftStorage(), session = draftSession() } = {}) {
  if (!session) return null
  const now = Date.now()
  for (const kept of liveDrafts(storage, session, now).filter(draft => draft.scope === scope && draft.path === path)) {
    const reopened = reopenKeptDraft(kept, latest)
    if (reopened) return { kept, reopened }
    update(storage, draft => draft.scope === scope && sameVersion(draft, kept), [], now)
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
 * (another tab's, a file not reopened yet) are left alone. Once its sign-in
 * ends it writes nothing more: signing out clears the storage after it.
 */
export function fileDraftKeeper(scope, { storage = draftStorage, session = draftSession } = {}) {
  const writer = newWriter()
  // Cleared for good once the sign-in it was created under ends.
  let own = session()
  let noted = {}
  // Per file: the draft last written, and the stored version reopened here.
  const written = new Map()
  const adopted = new Map()
  const mine = paths => draft => draft.scope === scope && paths.has(draft.path)
    && (draft.writer === writer || sameVersion(draft, adopted.get(draft.path)))
  return {
    scope,
    note(unsaved) { noted = unsaved },
    adopt(path, version) { adopted.set(path, version) },
    flush() {
      if (own && session() !== own) own = null
      if (!own) return
      const forgotten = [...new Set([...written.keys(), ...adopted.keys()])].filter(path => !Object.hasOwn(noted, path))
      const kept = Object.entries(noted).filter(([path, draft]) => written.get(path) !== draft)
      if (!forgotten.length && !kept.length) return
      const now = Date.now()
      update(storage(), mine(new Set([...forgotten, ...kept.map(([path]) => path)])), kept.map(([path, draft]) => ({
        scope, path, content: draft.content, baseline: draft.baseline, revision: draft.revision ?? null, at: now, writer, session: own,
      })), now)
      for (const path of forgotten) { written.delete(path); adopted.delete(path) }
      for (const [path, draft] of kept) written.set(path, draft)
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
 * file just before the page went may already be in it.
 */
export function reopenKeptDraft(kept, latest) {
  if (kept.content === latest.content) return null
  const draft = { content: kept.content, baseline: kept.baseline, revision: kept.revision }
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
const ofGuestsOf = projectId => draft => fresh(draft, Date.now()) && !!draft.session?.startsWith(`guest:${projectId}:`)

/**
 * A link guest's session (its access `token`) ended: the file typing it kept
 * in this tab, to copy. The same project's typing from any other guest
 * session in this tab is forgotten, so a reload of the end screen lists
 * exactly this (`keptFileTextToCopy`).
 */
export function endGuestFileDrafts(token, storage = draftStorage()) {
  const session = guestDraftSession(token)
  const drafts = liveDrafts(storage, session)
  const project = tokenClaims(token)?.project_id
  if (project) {
    const guests = ofGuestsOf(project)
    update(storage, draft => guests(draft) && draft.session !== session, [], Date.now())
  }
  return drafts.map(toCopy)
}

/** The file typing a link guest's ended session left in this tab for `projectId`, as its reloaded end screen lists it. */
export function keptFileTextToCopy(projectId, storage = draftStorage()) {
  return readAll(storage).filter(ofGuestsOf(projectId)).sort((a, b) => b.at - a.at).map(toCopy)
}

/** Done with the end screen: the project's guest typing in this tab goes. */
export function forgetGuestFileDrafts(projectId, storage = draftStorage()) {
  update(storage, ofGuestsOf(projectId), [], Date.now())
}
