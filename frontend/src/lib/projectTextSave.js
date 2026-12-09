// Saving typed text into a project file without overwriting newer work.
//
// A save names the revision it replaces (`expectedRevision`) and the one the
// typing started from (`typedFrom`, older when the editor took others' edits
// in). When the file changed since (an agent's edit, someone else's save),
// the server refuses the save; the newer text is read, combined with the
// typing line by line (textMerge.js), and saved again. The server checks
// the combination against what the typing started from, so where both
// changed the same lines it records a clash and tells the person whose
// lines were replaced. A file renamed meanwhile is reported as `file_moved`
// (with `movedTo`) so the editor follows it; one removed as `file_removed`.

import { jsonOrThrow } from '../api/client.js'
import { mergeText } from './textMerge.js'

const ATTEMPTS = 5

/**
 * `source`: { writeFile(path, text, expectedRevision, { openedRevision }),
 * readFile(path), keepVersion?(revision, text) }. `typedFrom`: { revision,
 * text } the typing started from, or null for a new file. Resolves to
 * { saved, revision }: the text the file holds now and its revision.
 */
export async function saveTypedText(source, { path, text, base, baseRevision, typedFrom }) {
  let mine = text
  let from = base
  let expected = baseRevision
  let sentTypedFrom = false
  for (let attempt = 0; attempt < ATTEMPTS; attempt += 1) {
    try {
      const saved = await jsonOrThrow(
        await source.writeFile(path, mine, expected, { openedRevision: typedFrom?.revision }),
        'File save failed:',
      )
      // The server combines a save with edits it did not include and
      // answers with the combined text.
      return { saved: typeof saved.content === 'string' ? saved.content : mine, revision: saved.revision || null }
    } catch (cause) {
      // The server does not hold what this typing started from: hand it
      // over once, then save the same text again.
      if (cause?.code === 'opened_revision_unavailable' && !sentTypedFrom && typedFrom && source.keepVersion) {
        sentTypedFrom = true
        const kept = await source.keepVersion(typedFrom.revision, typedFrom.text)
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
    if (latest.status === 404) {
      const gone = new Error('This file was removed elsewhere.')
      gone.code = 'file_removed'
      throw gone
    }
    const data = await jsonOrThrow(latest, 'File refresh failed:')
    mine = mergeText(from, mine, data.content).text
    from = data.content
    expected = data.revision || null
  }
  throw new Error('The file kept changing while saving. Your text is still here and will save again.')
}

/** The revision the server gives a text: the SHA-256 of its UTF-8 bytes, as hex. */
export async function textRevision(text) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
}
