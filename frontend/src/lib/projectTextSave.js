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
// Several saves of a file can be on their way at once (leaving a file saves
// its newest typing without waiting), and their answers come, or fail to, in
// any order. So a file keeps all of them until they are settled (`openSaves`).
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
 * whose server would not notice the typing replaced the other edit. A source
 * of prose says `keepBothAdditions` (textMerge.js).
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
  const merged = mergeText(base, text, theirs, { keepBothAdditions: source.keepBothAdditions })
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

function movedTo(path) {
  const error = new Error('This file was renamed.')
  error.code = 'file_moved'
  error.movedTo = path
  return error
}

/**
 * The saves of one file's typing that the typing has not taken in yet, oldest
 * first. One stays, whatever became of others, until it is refused or a later
 * one is known to have landed. Each is marked `landed`, or `lost` when no
 * answer to it came; neither mark: it is still on its way.
 */
export function openSaves() {
  let saves = []
  return {
    all: () => [...saves],
    /** Whether the next save must first find out what the file holds of these. */
    get unsettled() { return saves.some(save => save.lost || save.landed) },
    sent(save) { if (!saves.includes(save)) saves.push(save) },
    lost(save) { save.lost = true },
    landed(save) {
      Object.assign(save, { landed: true, lost: false })
      if (saves.includes(save)) saves = saves.slice(saves.indexOf(save))
    },
    refused(save) { saves = saves.filter(other => other !== save) },
  }
}

/** The server (this Möbius, or a shared project's host behind it) gave no
 * answer to a request: it may still have done what was asked. */
function gaveNoAnswer(cause) {
  return cause instanceof TypeError || cause?.brokeOff === true || [502, 503, 504].includes(cause?.status)
}

/** Send one save, exactly as it is named. Resolves to { save, saved,
 * revision }: the text the file holds now and its revision. */
async function send(source, path, save) {
  let response
  let saved
  try {
    response = await source.writeFile(path, save.text, save.expected, { openedRevision: save.opened?.revision, saveId: save.id })
    saved = await jsonOrThrow(response, 'File save failed:')
  } catch (cause) {
    // An answer that broke off on its way here is no answer either.
    if (response?.ok) cause.brokeOff = true
    throw cause
  }
  // It landed before, and the file has since become something else.
  if (saved.not_text) throw needsChoice({ notText: true })
  // The server combines a save with edits it did not include and
  // answers with the combined text.
  return { save, saved: typeof saved.content === 'string' ? saved.content : save.text, revision: saved.revision || null }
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
 * What the project's changes since the oldest of `saves` was first sent say
 * about them. Two answers, neither of which gives the other:
 * `landed`: the newest that landed, false (none did), or null (they cannot
 *   say). A host that does not recognize a save sent again still names every
 *   save in its changes.
 * `at`: where the file the typing is in is now; null once it was deleted, or
 *   when the changes cannot tell which file that is. A save's own change says
 *   which file it landed in. Saves that never landed have only the name their
 *   file was opened under: if that file moved away or was deleted and another
 *   took the name, the typing may have started in either.
 */
async function savedBefore(source, path, saves) {
  // Without the changes: one still on its way says nothing against going on,
  // but one that was lost may have landed after any that did.
  const known = () => (saves.some(save => save.lost) ? null : saves.findLast(save => save.landed) || false)
  const [oldest] = saves
  if (!source.changes || oldest.since == null) return { landed: known(), at: path }
  let landed = null
  let complete = false
  let at = oldest.path
  let reused = false
  let after = oldest.since
  for (let page = null; !page || page.truncated;) {
    const next = await jsonOrThrow(await source.changes(after), 'Project refresh failed:')
    const rows = next.changes || []
    // Only the first page can start after a stretch the log no longer keeps
    // (`truncated`, which also says there is more to read).
    if (!page && !next.truncated) complete = true
    for (const { txn_id: name, kind, path: changed, prior_path: prior } of rows) {
      const own = saves.find(save => save.id === name)
      if (own) {
        landed = own
        at = changed
      } else if (!changed) continue
      else if (at && kind === 'path_deleted' && isAtOrUnder(at, changed)) at = null
      else if (at && kind === 'path_moved' && prior && isAtOrUnder(at, prior)) at = movedPath(at, prior, changed)
      else if (at !== oldest.path && (changed === oldest.path || (kind === 'path_moved' && isAtOrUnder(oldest.path, changed)))) reused = true
    }
    if (!rows.length || !(next.cursor > after)) break
    after = next.cursor
    page = next
  }
  landed ||= complete ? false : known()
  return { landed, at: reused && !landed ? null : at }
}

/** Settle earlier saves, without sending any. Resolves to { save, saved,
 * revision } (the newest that landed, and what the file holds now), or null
 * if none did. */
async function settle(source, path, saves) {
  const { landed, at } = await savedBefore(source, path, saves)
  if (at && at !== path) throw movedTo(at)
  if (landed === false && at) return null
  const now = await readText(source, path)
  // Whatever has this name now is not known to be the file typed in.
  if (!at) throw needsChoice({ ...now, replaced: true })
  // The file holds a save's own text: nothing to choose either way.
  const save = landed || saves.findLast(each => each.text === now.content)
  if (!save) throw needsChoice({ ...now, unsure: true })
  return { save, saved: now.content, revision: now.revision }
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
 * `saves`: this file's earlier saves (openSaves), settled first; this one is
 * noted there too, whatever becomes of it. Resolves to { saved, revision }:
 * the text the file holds now and its revision. Rejects with a `choice` (see
 * needsChoice) when only the person typing can go on: the file is gone or no
 * longer text, the typing and a newer edit changed the same lines on a source
 * whose server does not check combined saves, or nothing can say whether an
 * earlier save landed. `overtaken()` says a later save of the file began: this
 * one then never goes on top of what it finds there, nor asks about it, and
 * rejects with `overtaken`.
 */
export async function saveTypedText(source, { path, text, base, baseRevision, typedFrom, since = null, saves = openSaves(), overtaken = () => false }) {
  const stillLast = () => {
    if (overtaken()) throw Object.assign(new Error('Newer typing in this file is being saved.'), { code: 'overtaken' })
  }
  const settleEarlier = async earlier => {
    const found = await settle(source, path, earlier).finally(stillLast)
    if (found) saves.landed(found.save)
    return found
  }
  let mine = text
  let from = base
  let expected = baseRevision
  let opened = typedFrom
  let landed = saves.unsettled ? await settleEarlier(saves.all()) : null
  // None landed: the newest that got no answer is sent again.
  let again = landed ? null : saves.all().findLast(save => save.lost)
  let handedOver = false
  for (let attempt = 0; attempt < ATTEMPTS; attempt += 1) {
    // `typed`: the editor's text this save stands for; `text`: that text
    // combined with what the file held at `expected` (`from`). `path` and
    // `since`: where the changes that tell what became of it start.
    const save = again || { id: newSaveId(), path, since, typed: text, text: mine, from, expected, opened }
    if (!landed) {
      const earlier = saves.all()
      saves.sent(save)
      try {
        landed = await send(source, path, save)
        saves.landed(save)
      } catch (cause) {
        if (gaveNoAnswer(cause)) {
          saves.lost(save)
          throw cause
        }
        const conflict = cause?.code === 'file_revision_conflict'
        const handOver = cause?.code === 'opened_revision_unavailable' && !handedOver && save.opened && source.keepVersion
        // One sent before may have arrived the first time all the same.
        if (!again || !(conflict || handOver)) saves.refused(save)
        // The server does not hold what this typing started from: hand it
        // over once, then save the same text again.
        if (handOver) {
          handedOver = true
          const kept = await source.keepVersion(save.opened.revision, save.opened.text)
          // Refused for room (413) or by a full disk (507): that is what to say.
          if (kept.status === 413 || kept.status === 507) await jsonOrThrow(kept, 'File save failed:')
          if (!kept.ok) throw cause
          continue
        }
        if (!conflict) throw cause
        if (cause.detail?.current_path) throw movedTo(cause.detail.current_path)
        // What it ran into may be an earlier save, or its own first sending,
        // that arrived only now.
        if (earlier.length) landed = await settleEarlier(earlier)
        if (again && !landed) saves.refused(again)
      }
    }
    if (landed) {
      const typed = landed.save.typed
      if (typed === text) return { saved: landed.saved, revision: landed.revision }
      // Typed on since: that typing goes on from what the file holds now.
      stillLast()
      const combined = takeInNewerText(source, { text, base: typed }, landed.saved)
      if (!combined) throw needsChoice({ content: landed.saved, revision: landed.revision })
      // On a clash, what the person was looking at: `typed`. The text that
      // landed can hold others' edits this editor never showed.
      opened = combined.clashed
        ? { revision: await textRevision(typed), text: typed }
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
      // It never landed: go on from where it stood, which can hold others'
      // edits this editor never showed.
      const combined = takeInNewerText(source, { text, base: save.typed }, save.text)
      if (!combined) throw needsChoice(await readText(source, path).finally(stillLast))
      mine = combined.text;
      ({ from, expected, opened } = save)
      if (combined.clashed) {
        opened = { revision: await textRevision(save.typed), text: save.typed }
        handedOver = false
      }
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
  const busy = new Error('The file kept changing while saving. Your text is still here: keep typing or press Done to try again.')
  busy.code = 'kept_changing'
  throw busy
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
