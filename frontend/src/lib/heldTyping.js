// Typing a co-editing session holds but has not written (liveDocument.js's
// `held` handoff: the server refused to write it, for room). That typing is
// the session's: the server writes it once it can. Typing this editor adds
// on top of it is kept apart as an unsaved draft until the held typing is
// in the file. An ordinary save before then would send the combined text,
// and where it meets the file's newer lines the save keeps what it sends:
// the session's typing would land as this person's edit.
//
// Per file: why the session holds it. Only the session says when that ends
// (its `held` in each read of the file, or co-editing coming up again),
// never a guess from this editor's own text: the text an editor merges
// with is kept apart from this. While a file is held, its editor reads it
// again on every check for changes, so a hold that ends with no new
// revision (its typing already in the file) is still seen to end.
//
// Each hold is one entry from the moment the session says it holds until
// it says it no longer does. A read that started before the hold began
// cannot release it; a read only refreshing its message keeps the same
// hold, so a read started meanwhile still can. A read that started during
// a hold another answer has since ended is out of date: answers can arrive
// out of order, and its older file would read as typing removed.

import { isAtOrUnder, movedPath } from './projectFinderNav.js'

export function heldTyping() {
  let held = new Map()
  return {
    // The session says it holds typing: a new hold, which no read already
    // under way can release.
    hold(path, message) { held.set(path, { message }) },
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
    // What a read of the file starting now settles against (see settle).
    readStarts(path) { return held.get(path) || null },
    // For an answer that says nothing of the session (the file is gone, or no
    // longer text): whether the hold the read started under (`started`, from
    // readStarts) has ended since. It is then as out of date as a text answer
    // settle calls 'outdated': read the file again.
    endedSince(path, started) { return !!started && held.get(path) !== started },
    // A read of the file said what its session holds now (`heldNow`: its
    // `held` message, or null). 'released': nothing any more, so typing on
    // top saves the ordinary way. 'held': still (its message refreshed in
    // place: the same hold), or held anew since the read started (`started`,
    // from readStarts), which its answer cannot speak for. 'outdated': the
    // hold it started under has ended since, so its file may be the one from
    // before: read it again. null: nothing is held here.
    settle(path, heldNow, started) {
      const entry = held.get(path)
      if (!entry) return started ? 'outdated' : null
      if (entry !== started) return 'held'
      if (heldNow) {
        if (heldNow.message) entry.message = heldNow.message
        return 'held'
      }
      held.delete(path)
      return 'released'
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
