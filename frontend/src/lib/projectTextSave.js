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
// a name of its own (`saveId`), so the next one first sends that very save
// again: the server says it landed, and what the file holds now, or lands
// it. Only then does later typing go on from there. Comparing texts instead
// would take a newer edit of the same lines for an older one and replace it.

import { jsonOrThrow } from '../api/client.js'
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

function changedElsewhere(latest) {
  const error = new Error('This file changed elsewhere on the same lines.')
  error.code = 'file_changed'
  error.latest = latest
  return error
}

/** The server (this Möbius, or a shared project's host behind it) gave no
 * answer to a request: it may still have done what was asked. */
function gaveNoAnswer(cause) {
  return cause instanceof TypeError || [502, 503, 504].includes(cause?.status)
}

/** Send one save, exactly as it is named. Resolves to { saved, revision }:
 * the text the file holds now and its revision. */
async function send(source, path, save) {
  let response
  try {
    response = await source.writeFile(path, save.text, save.expected, { openedRevision: save.opened?.revision, saveId: save.id })
    const saved = await jsonOrThrow(response, 'File save failed:')
    // The server combines a save with edits it did not include and
    // answers with the combined text.
    return { saved: typeof saved.content === 'string' ? saved.content : save.text, revision: saved.revision || null }
  } catch (cause) {
    // An answer that broke off on its way here is no answer either.
    if (response?.ok || gaveNoAnswer(cause)) cause.unanswered = save
    throw cause
  }
}

const newSaveId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')

/**
 * `source`: { writeFile(path, text, expectedRevision, { openedRevision, saveId }),
 * readFile(path), keepVersion?(revision, text) }. `typedFrom`: { revision,
 * text } the typing started from, or null for a new file. `unanswered`: this
 * file's last save when no answer to it came (the rejection's `unanswered`),
 * settled first. Resolves to { saved, revision }: the text the file holds
 * now and its revision. Rejects with `file_changed` (and `latest`:
 * { content, revision }) when the typing and a newer edit changed the same
 * lines on a source whose server does not check combined saves, or cannot say
 * whether `unanswered` landed before that edit.
 */
export async function saveTypedText(source, { path, text, base, baseRevision, typedFrom, unanswered = null }) {
  let mine = text
  let from = base
  let expected = baseRevision
  let opened = typedFrom
  let again = unanswered
  // An unanswered save whose server (an older one) cannot say whether it landed.
  let unsure = null
  let handedOver = false
  for (let attempt = 0; attempt < ATTEMPTS; attempt += 1) {
    // `typed`: the editor's text this save stands for; `text`: that text
    // combined with what the file held at `expected` (`from`).
    const save = again || { id: newSaveId(), typed: text, text: mine, from, expected, opened }
    let landed = null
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
      if (cause.detail?.current_path) {
        const moved = new Error('This file was renamed.')
        moved.code = 'file_moved'
        moved.movedTo = cause.detail.current_path
        // Whether it landed is settled at the file's new name.
        moved.unanswered = again
        throw moved
      }
      // The unanswered save never landed, as far as the server knows: go on
      // from where it stood.
      if (again) {
        if (cause.detail?.landed !== false) unsure = save
        mine = mergeText(save.typed, text, save.text).text;
        ({ from, expected, opened } = save)
        again = null
      }
    }
    if (landed) {
      if (save.typed === text) return landed
      // Typed on since: that typing goes on from what the file holds now.
      const combined = takeInNewerText(source, { text, base: save.typed }, landed.saved)
      if (!combined) throw changedElsewhere({ content: landed.saved, revision: landed.revision })
      opened = combined.clashed
        ? { revision: await textRevision(save.text), text: save.text }
        : { revision: landed.revision, text: landed.saved }
      mine = combined.text
      from = landed.saved
      expected = landed.revision
      again = null
      handedOver = false
      continue
    }
    let data
    try {
      const latest = await source.readFile(path)
      if (latest.status === 404) {
        const gone = new Error('This file was removed elsewhere.')
        gone.code = 'file_removed'
        throw gone
      }
      data = await jsonOrThrow(latest, 'File refresh failed:')
    } catch (cause) {
      if (unsure) cause.unanswered = unsure  // still to be settled the next time
      throw cause
    }
    const combined = takeInNewerText(source, { text: mine, base: from }, data.content)
    // If it did land, a clash is with a newer edit that replaced it, not with
    // an older one: only the person typing can tell which text stays.
    const replaced = unsure && combined?.clashed && data.content !== unsure.text
    if (!combined || replaced) throw changedElsewhere({ content: data.content, revision: data.revision || null })
    unsure = null
    // Typing that combined cleanly continues from the newer version, unless
    // it already carries an earlier clash the server has yet to check.
    if (!combined.clashed && opened && opened.revision === expected && data.revision) {
      opened = { revision: data.revision, text: data.content }
      handedOver = false
    }
    mine = combined.text
    from = data.content
    expected = data.revision || null
  }
  throw new Error('The file kept changing while saving. Your text is still here: keep typing or press Done to try again.')
}

// Why a save didn't land, in words for the person typing. One that got no
// answer (offline, or this Möbius or the project's host briefly away) saves
// by itself once the connection is back (`offline`): the browser's "Failed
// to fetch" says nothing to them. A refusal keeps its own reason, and a host
// that is away is named by this Möbius.
export function saveFailure(cause, online = typeof navigator === 'undefined' ? true : navigator.onLine) {
  if (!gaveNoAnswer(cause) && !cause?.unanswered) return { message: cause?.message || 'Could not save that file.', offline: false }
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
