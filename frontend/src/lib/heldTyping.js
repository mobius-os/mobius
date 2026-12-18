// Typing a co-editing session holds but has not written (liveDocument.js's
// `held` handoff: the server refused to write it, for room). That typing is
// the session's: the server writes it once it can. Typing this editor adds
// on top of it is kept apart as an unsaved draft until the held typing is
// in the file. An ordinary save before then would send the combined text,
// and where it meets the file's newer lines the save keeps what it sends:
// the session's typing would land as this person's edit.
//
// Per file: the revision of the text the session holds, and why it holds it.

import { isAtOrUnder, movedPath } from './projectFinderNav.js'

export function heldTyping() {
  let held = new Map()
  return {
    hold(path, revision, message) { held.set(path, { revision, message }) },
    // Co-editing came up again: the session holds nothing unwritten.
    release(path) { held.delete(path) },
    of(path) { return held.get(path) || null },
    // A save of the file's typing goes ahead only while nothing is held.
    check(path) {
      const entry = held.get(path)
      if (!entry) return
      const error = new Error(entry.message || 'Typing shared on this file is not saved yet.')
      error.code = 'held'
      throw error
    },
    // The file was read at `revision`. 'landed': it holds exactly the held
    // text now (released here; typing on top saves the ordinary way).
    // 'changed': it holds another version, which may or may not include the
    // held typing: only the session can say, by being joined again. null: not held.
    fileAt(path, revision) {
      const entry = held.get(path)
      if (!entry) return null
      if (entry.revision !== revision) return 'changed'
      held.delete(path)
      return 'landed'
    },
    // A file or folder moved: what it held moves with it.
    moved(from, to) {
      held = new Map([...held].map(([path, entry]) => [movedPath(path, from, to), entry]))
    },
    removed(path) {
      for (const heldPath of [...held.keys()]) if (isAtOrUnder(heldPath, path)) held.delete(heldPath)
    },
  }
}
