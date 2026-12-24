// Saving typed text into a project file without overwriting newer work.
//
// A save names the revision it replaces (`expectedRevision`) and the one the
// typing started from (`typedFrom`). When the file changed since (an agent's
// edit, someone else's save), the server refuses the save; the newer text is
// taken in around the typing (`takeInNewerText`) and saved again. A file
// renamed meanwhile is reported as `file_moved` (with `movedTo`) so the
// editor follows it; one removed as `file_removed`.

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

function changedElsewhere(latest) {
  const error = new Error('This file changed elsewhere on the same lines.')
  error.code = 'file_changed'
  error.latest = latest
  return error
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

/**
 * `source`: { writeFile(path, text, expectedRevision, { openedRevision }),
 * readFile(path), keepVersion?(revision, text) }. `typedFrom`: { revision,
 * text } the typing started from, or null for a new file. Resolves to
 * { saved, revision }: the text the file holds now and its revision. Rejects
 * with `file_changed` (and `latest`: { content, revision }) when the typing
 * and a newer edit changed the same lines on a source whose server does not
 * check combined saves. `overtaken()` says a later save of the file began:
 * this one then never goes on top of what it finds there, and rejects with
 * `overtaken`.
 */
export async function saveTypedText(source, { path, text, base, baseRevision, typedFrom, overtaken = () => false }) {
  let mine = text
  let from = base
  let expected = baseRevision
  let opened = typedFrom
  let handedOver = false
  for (let attempt = 0; attempt < ATTEMPTS; attempt += 1) {
    try {
      const saved = await jsonOrThrow(
        await source.writeFile(path, mine, expected, { openedRevision: opened?.revision }),
        'File save failed:',
      )
      // The server combines a save with edits it did not include and
      // answers with the combined text.
      return { saved: typeof saved.content === 'string' ? saved.content : mine, revision: saved.revision || null }
    } catch (cause) {
      // The server does not hold what this typing started from: hand it
      // over once, then save the same text again.
      if (cause?.code === 'opened_revision_unavailable' && !handedOver && opened && source.keepVersion) {
        handedOver = true
        const kept = await source.keepVersion(opened.revision, opened.text)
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
        throw moved
      }
    }
    const latest = await source.readFile(path)
    if (overtaken()) {
      const older = new Error('Newer typing in this file is being saved.')
      older.code = 'overtaken'
      throw older
    }
    if (latest.status === 404) {
      const gone = new Error('This file was removed elsewhere.')
      gone.code = 'file_removed'
      throw gone
    }
    const data = await jsonOrThrow(latest, 'File refresh failed:')
    const combined = takeInNewerText(source, { text: mine, base: from }, data.content)
    if (!combined) throw changedElsewhere({ content: data.content, revision: data.revision || null })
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
  const busy = new Error('The file kept changing while saving. Your text is still here: keep typing or press Done to try again.')
  busy.code = 'kept_changing'
  throw busy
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
