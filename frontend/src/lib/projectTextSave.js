// Saving typed text into a project file without overwriting newer work.
//
// A save names the revision it replaces (`expectedRevision`) and the one the
// typing started from (`typedFrom`). When the file changed since (an agent's
// edit, someone else's save), the server refuses the save; the newer text is
// taken in around the typing (`takeInNewerText`) and saved again. A file
// renamed meanwhile is reported as `file_moved` (with `movedTo`) so the
// editor follows it; one removed as `file_removed`.
//
// A save whose answer never came may have landed all the same. Each save has
// a name of its own (`saveId`), kept on the change it makes, so the next one
// first looks for that name in the project's changes since (`savedBefore`).
// Found, typing goes on from what the file holds now; not there, the same
// save is sent again, unless another file has taken this name meanwhile.
// Where the changes cannot say (that stretch of the log
// is gone), only the person typing can: the file's text alone cannot tell a
// save that never landed from one somebody has undone since.

import { jsonOrThrow } from '../api/client.js'
import { isAtOrUnder, movedPath } from './projectFinderNav.js'
import { mergeText } from './textMerge.js'

const ATTEMPTS = 5

/**
 * Whether the server behind `source` checks a combined save against the
 * version its typing started from (`opened_revision`) and records a clash for
 * lines it replaced. A project's files do, and can be handed a version the
 * server lacks (`keepVersion`); an app's source only checks the revision a
 * save replaces.
 */
export function serverChecksCombinedSaves(source) {
  return typeof source?.keepVersion === 'function'
}

/**
 * Takes someone else's newer text (`theirs`) into typing not saved yet,
 * typed on `base`. Resolves to { text, clashed }, or null when the typing
 * must stop for a choice: both sides changed the same lines on a source
 * whose server would not notice the typing replaced the other edit.
 *
 * Edits on different lines combine, and the typing continues from `theirs`.
 * On the same lines the newest typing wins (`clashed`): its save must keep
 * naming the version the typing started from, so the server compares it
 * with the edit it replaced and tells that person. A clean combination must
 * not: measured from the older version, the combined text's change spans the
 * other edit's lines too, and the server would report a clash that did not
 * happen.
 */
export function takeInNewerText(source, { text, base }, theirs) {
  const merged = mergeText(base, text, theirs)
  const clashed = merged.clashes.length > 0
  if (clashed && !serverChecksCombinedSaves(source)) return null
  return { text: merged.text, clashed }
}

/** Only the person typing can go on: `choice` is what the editor's card
 * needs, `{ deleted }`, `{ notText }`, or the file's newer `{ content,
 * revision }` (`unsure`: whether the last save landed is not known;
 * `replaced`: another file may have this name now). */
function needsChoice(choice) {
  const error = new Error(choice.deleted ? 'This file was removed elsewhere.' : 'This file changed elsewhere.')
  error.code = choice.deleted ? 'file_removed' : 'file_changed'
  error.choice = choice
  return error
}

function movedTo(path, unanswered) {
  const error = new Error('This file was renamed.')
  error.code = 'file_moved'
  error.movedTo = path
  // Whether it landed is settled at the file's new name.
  error.unanswered = unanswered
  return error
}

/** The server (this Möbius, or a shared project's host behind it) gave no
 * answer to a request: it may still have done what was asked. */
function gaveNoAnswer(cause) {
  return cause instanceof TypeError || cause?.brokeOff === true || [502, 503, 504].includes(cause?.status)
}

/** Send one save, exactly as it is named. Resolves to { saved, revision }:
 * the text the file holds now and its revision. */
async function send(source, path, save) {
  let response
  let saved
  try {
    response = await source.writeFile(path, save.text, save.expected, { openedRevision: save.opened?.revision, saveId: save.id })
    saved = await jsonOrThrow(response, 'File save failed:')
  } catch (cause) {
    // An answer that broke off on its way here is no answer either.
    if (response?.ok) cause.brokeOff = true
    if (gaveNoAnswer(cause)) cause.unanswered = save
    throw cause
  }
  // It landed before, and the file has since become something else.
  if (saved.not_text) throw needsChoice({ notText: true })
  // The server combines a save with edits it did not include and
  // answers with the combined text.
  return { saved: typeof saved.content === 'string' ? saved.content : save.text, revision: saved.revision || null }
}

/** The file as it is now: { content, revision }. */
async function readText(source, path) {
  const latest = await source.readFile(path)
  if (latest.status === 404) throw needsChoice({ deleted: true })
  if (latest.ok && !(latest.headers.get('content-type') || '').includes('application/json')) throw needsChoice({ notText: true })
  const data = await jsonOrThrow(latest, 'File refresh failed:')
  // A .json file that is not text, from a host that serves it as it is.
  if (typeof data?.content !== 'string') throw needsChoice({ notText: true })
  return { content: data.content, revision: data.revision || null }
}

/**
 * What the project's changes since `save` was first sent say about it.
 * Two answers, neither of which gives the other:
 * `landed`: true, false, or null (they cannot say). A host that does not
 *   recognize a save sent again still names every save in its changes.
 * `at`: where the file the typing is in is now; null once it was deleted, or
 *   when the changes cannot tell which file that is. The save's own change
 *   says which file it landed in. One that never landed has only the name its
 *   file was opened under: if that file moved away or was deleted and another
 *   took the name, the typing may have started in either.
 */
async function savedBefore(source, save) {
  if (!source.changes || save.since == null) return { landed: null, at: save.path }
  let landed = null
  let at = save.path
  let reused = false
  let after = save.since
  for (let page = null; !page || page.truncated;) {
    const next = await jsonOrThrow(await source.changes(after), 'Project refresh failed:')
    const rows = next.changes || []
    // Only the first page can start after a stretch the log no longer keeps
    // (`truncated`, which also says there is more to read).
    if (!page && !next.truncated) landed = false
    for (const { txn_id: name, kind, path, prior_path: prior } of rows) {
      if (name === save.id) {
        landed = true
        at = path
      } else if (!path) continue
      else if (at && kind === 'path_deleted' && isAtOrUnder(at, path)) at = null
      else if (at && kind === 'path_moved' && prior && isAtOrUnder(at, prior)) at = movedPath(at, prior, path)
      else if (at !== save.path && (path === save.path || (kind === 'path_moved' && isAtOrUnder(save.path, path)))) reused = true
    }
    if (!rows.length || !(next.cursor > after)) break
    after = next.cursor
    page = next
  }
  return { landed, at: reused && !landed ? null : at }
}

/** Settle a save no answer came to, without sending it. Resolves to
 * { saved, revision } (what the file holds now) if it landed, or null if it
 * never did. */
async function settle(source, path, save) {
  try {
    const { landed, at } = await savedBefore(source, save)
    if (at && at !== path) throw movedTo(at, save)
    if (landed === false && at) return null
    const now = await readText(source, path)
    // Whatever has this name now is not known to be the file typed in.
    if (!at) throw needsChoice({ ...now, replaced: true })
    // The file holds the save's own text: nothing to choose either way.
    if (!landed && now.content !== save.text) throw needsChoice({ ...now, unsure: true })
    return { saved: now.content, revision: now.revision }
  } catch (cause) {
    if (!cause.choice) cause.unanswered = save  // still to be settled the next time
    throw cause
  }
}

// The save each file's typing began last, on this page.
const latestSaves = new Map()

/** A save of a file's typing begins (or co-editing takes the typing over):
 * says from then on whether something later took its place. */
export function beginSave(source, path) {
  const file = `${source.id}\n${path}`
  const turn = Symbol(file)
  latestSaves.set(file, turn)
  return () => latestSaves.get(file) !== turn
}

const newSaveId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')

/**
 * `source`: { writeFile(path, text, expectedRevision, { openedRevision, saveId }),
 * readFile(path), changes?(after), keepVersion?(revision, text) }.
 * `typedFrom`: { revision, text } the typing started from, or null for a new
 * file. `since`: the newest project change known here (its cursor), or null.
 * `unanswered`: this file's last save when no answer to it came (the
 * rejection's `unanswered`), settled first. Resolves to { saved, revision }:
 * the text the file holds now and its revision. Rejects with a `choice` (see
 * needsChoice) when only the person typing can go on: the file is gone or no
 * longer text, the typing and a newer edit changed the same lines on a source
 * whose server does not check combined saves, or nothing can say whether
 * `unanswered` landed. `overtaken()` says a later save of the file began: this
 * one then never goes on top of what it finds there, nor asks about it, and
 * rejects with `overtaken`.
 */
export async function saveTypedText(source, { path, text, base, baseRevision, typedFrom, since = null, unanswered = null, overtaken = () => false }) {
  const stillLast = () => {
    if (overtaken()) throw Object.assign(new Error('Newer typing in this file is being saved.'), { code: 'overtaken' })
  }
  let mine = text
  let from = base
  let expected = baseRevision
  let opened = typedFrom
  let again = unanswered
  let landed = again && await settle(source, path, again).finally(stillLast)
  let handedOver = false
  for (let attempt = 0; attempt < ATTEMPTS; attempt += 1) {
    // `typed`: the editor's text this save stands for; `text`: that text
    // combined with what the file held at `expected` (`from`). `path` and
    // `since`: where the changes that tell what became of it start.
    const save = again || { id: newSaveId(), path, since, typed: text, text: mine, from, expected, opened }
    if (!landed) {
      try {
        landed = await send(source, path, save)
      } catch (cause) {
        // The server does not hold what this typing started from: hand it
        // over once, then save the same text again.
        if (cause?.code === 'opened_revision_unavailable' && !handedOver && save.opened && source.keepVersion) {
          handedOver = true
          const kept = await source.keepVersion(save.opened.revision, save.opened.text)
          // Refused for room (413) or by a full disk (507): that is what to say.
          if (kept.status === 413 || kept.status === 507) await jsonOrThrow(kept, 'File save failed:')
          if (!kept.ok) throw cause
          continue
        }
        if (cause?.code !== 'file_revision_conflict') throw cause
        if (cause.detail?.current_path) throw movedTo(cause.detail.current_path, again)
        // The first sending may have arrived only now, just before this one.
        if (again) landed = await settle(source, path, again).finally(stillLast)
      }
    }
    if (landed) {
      if (save.typed === text) return landed
      // Typed on since: that typing goes on from what the file holds now.
      stillLast()
      const combined = takeInNewerText(source, { text, base: save.typed }, landed.saved)
      if (!combined) throw needsChoice({ content: landed.saved, revision: landed.revision })
      opened = combined.clashed
        ? { revision: await textRevision(save.text), text: save.text }
        : { revision: landed.revision, text: landed.saved }
      mine = combined.text
      from = landed.saved
      expected = landed.revision
      again = null
      landed = null
      handedOver = false
      continue
    }
    if (again) {
      // It never landed: go on from where it stood.
      mine = mergeText(save.typed, text, save.text).text;
      ({ from, expected, opened } = save)
      again = null
    }
    const latest = await readText(source, path).finally(stillLast)
    const combined = takeInNewerText(source, { text: mine, base: from }, latest.content)
    if (!combined) throw needsChoice(latest)
    // Typing that combined cleanly continues from the newer version, unless
    // it already carries an earlier clash the server has yet to check.
    if (!combined.clashed && opened && opened.revision === expected && latest.revision) {
      opened = { revision: latest.revision, text: latest.content }
      handedOver = false
    }
    mine = combined.text
    from = latest.content
    expected = latest.revision
  }
  throw new Error('The file kept changing while saving. Your text is still here: keep typing or press Done to try again.')
}

// Why a save didn't land, in words for the person typing. One that got no
// answer (offline, or this Möbius or the project's host briefly away) saves
// by itself once the connection is back (`offline`): the browser's "Failed
// to fetch" says nothing to them. A refusal keeps its own reason, and a host
// that is away is named by this Möbius.
export function saveFailure(cause, online = typeof navigator === 'undefined' ? true : navigator.onLine) {
  if (!gaveNoAnswer(cause)) return { message: cause?.message || 'Could not save that file.', offline: false }
  if (online === false) return { message: 'You’re offline, so this isn’t saved yet.', offline: true }
  if (cause.status && cause.detail) return { message: cause.message, offline: true }
  return { message: 'Couldn’t reach Möbius, so this isn’t saved yet.', offline: true }
}

/**
 * What the editor's status says about its text: a refused save (or text the
 * server holds unwritten) is "Not saved" until it lands, never "Typing…".
 */
export function saveStatus({ saving, refused, typing }) {
  if (saving) return 'Saving…'
  if (refused) return 'Not saved'
  return typing ? 'Typing…' : 'Saved'
}

/** The revision the server gives a text: the SHA-256 of its UTF-8 bytes, as hex. */
export async function textRevision(text) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
}

// The editor's change hook (ProjectFinder `onSourceChanged`) for an app's
// source that publishes on change. Typing saves itself on every pause, so it
// never publishes by itself: half-written code would go live as its own
// revision. It waits for Build & update app, which AppSourceWorkspace offers
// while the source has saved changes the running app lacks; a finished
// action (an upload, a move, a new file) still publishes, and with it any
// typing saved before.
export function publishAppSourceChanges(publish) {
  return async (_path, { typing = false } = {}) => { if (!typing) await publish() }
}
