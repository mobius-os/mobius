// The text the project file editor holds: the file it shows, and the files
// left with typing not saved yet. One state, changed only by the steps below,
// so typing belongs to exactly one file at every moment. A file selected is
// not yet a file loaded: until the next one's text arrives, `shown` still says
// whose text the editor has, and what is unsaved is read from that, never
// from the selection. Leaving a file moves its typing from `shown` to
// `parked` in one step, so the copy kept in this browser
// (hooks/useKeptFileDrafts.js), which follows `unsavedText`, never sees it
// gone in between.
//
// shown: {
//   path      whose text it is; null once left (the text may stay on screen
//             until the next file loads, but is nobody's)
//   content, baseline, revision   the text, and the version it was typed on
//   editing   the text is open for typing
//   card      what the changed-elsewhere card says of the file, or null
//   waits     the typing saves only once a choice is made on the card. Apart
//             from `card`: reading the file again changes what the card
//             offers, and only a choice ends the wait.
//   unconfirmed  while co-edited: the text the server has confirmed, when it
//             has not confirmed all of `content` yet, or null. The session
//             sends that typing, so no save does (`baseline` follows
//             `content`), but until it is confirmed it is unsaved like any.
//   copied    { content, waiting }: Keep as a new file saved exactly this
//             text elsewhere, so nothing writes this file any more; typing
//             added since stays unsaved, and waits for the choice it had
// }
// parked: { [path]: { content, baseline, revision, waiting, settling } },
// `waiting` being the card its choice is on, or null. `settling`: a co-editing
// session is still sending this typing, for the file it names (the path it had
// then), and says how that ended (ProjectFinder `liveEnded`); nothing else
// saves it. Its revision is null: `baseline` is the session's text.

import { isAtOrUnder, movedPath } from './projectFinderNav.js'

const NOBODYS = { path: null, editing: false, card: null, waits: false, unconfirmed: null, copied: null }
const BLANK = { ...NOBODYS, content: '', baseline: '', revision: null }

export const noBuffers = sourceId => ({ sourceId, shown: BLANK, parked: {} })

/** Whether the shown text is typing its file does not have. */
export const isUnsaved = shown => shown.path !== null && shown.editing && shown.content !== shown.baseline

// Text a copy holds is the copy's; only typing added since is this file's.
const isKept = shown => isUnsaved(shown) && shown.content !== shown.copied?.content

// The shown file's typing that is not saved yet, or null.
function shownDraft(shown) {
  const { path, content, baseline, revision, unconfirmed } = shown
  if (path !== null && unconfirmed !== null && unconfirmed !== content) {
    return { content, baseline: unconfirmed, revision: null, settling: path }
  }
  return isKept(shown) ? { content, baseline, revision } : null
}

/** Everything not saved yet, by file: { [path]: { content, baseline, revision, settling } }. */
export function unsavedText({ shown, parked }) {
  const draft = shownDraft(shown)
  return draft ? { ...parked, [shown.path]: draft } : parked
}

/** Where the typing the session of `path` is still sending is parked now, or null. */
export const settlingAt = ({ parked }, path) => Object.keys(parked).find(at => parked[at].settling === path) ?? null

/** Changes what the shown file's buffer says; whose it is stays. */
export const patchShown = (state, fields) => ({ ...state, shown: { ...state.shown, ...fields } })

/** Leaves the shown file; its unsaved typing is parked, unless `keep` is false (its tab closed). */
export function leaveShown(state, { keep = true } = {}) {
  const { shown } = state
  // Nobody's text has nothing to park; a card said of an image, say, still goes.
  if (shown.path === null) return shown.card ? patchShown(state, NOBODYS) : state
  const draft = keep ? shownDraft(shown) : null
  const waiting = (shown.waits ? shown.card : null) || shown.copied?.waiting || null
  return {
    ...state,
    shown: { ...shown, ...NOBODYS },
    parked: draft ? { ...state.parked, [shown.path]: { ...draft, waiting } } : state.parked,
  }
}

/** Shows a file's text, replacing only that file's own: another's typing is parked first. */
export function show(state, buffer) {
  const left = state.shown.path === buffer.path ? state : leaveShown(state)
  return { ...left, shown: { ...BLANK, ...buffer } }
}

/** Shows a parked file again, its typing and its choice as they were. */
export function unpark(state, path) {
  const { content, baseline, revision, waiting } = state.parked[path]
  const left = leaveShown(state)
  return {
    ...dropParked(left, candidate => candidate === path),
    shown: { ...BLANK, path, content, baseline, revision, editing: true, card: waiting || null, waits: !!waiting },
  }
}

export const park = (state, path, draft) => ({ ...state, parked: { ...state.parked, [path]: draft } })

export function dropParked(state, matches) {
  if (!Object.keys(state.parked).some(matches)) return state
  return { ...state, parked: Object.fromEntries(Object.entries(state.parked).filter(([path]) => !matches(path))) }
}

/** The typing of these files goes, shown or parked: discarded, or its file deleted. */
export function forget(state, matches) {
  const kept = dropParked(state, matches)
  return kept.shown.path !== null && matches(kept.shown.path) ? leaveShown(kept, { keep: false }) : kept
}

/** A file or folder moved: typing goes along. A shown file without any is read again at its new name. */
export function moveBuffers(state, from, to) {
  const moves = state.shown.path !== null && isAtOrUnder(state.shown.path, from)
  const left = moves && !isUnsaved(state.shown) ? leaveShown(state) : state
  const moved = {
    ...left,
    parked: Object.fromEntries(Object.entries(left.parked).map(([path, draft]) => [movedPath(path, from, to), draft])),
  }
  return moves && moved.shown.path !== null ? patchShown(moved, { path: movedPath(moved.shown.path, from, to) }) : moved
}

/**
 * Keep as a new file saved `content` of `path` as a copy: from now on the
 * copy owns that text, wherever the file it was copied from is by now, and no
 * other file is touched. `waiting`: the card its choice was on.
 */
export function settleCopy(state, path, content, waiting) {
  if (state.shown.path === path) return patchShown(state, { copied: { content, waiting } })
  const draft = state.parked[path]
  if (!draft) return state
  if (draft.content === content) return dropParked(state, candidate => candidate === path)
  return draft.waiting || !waiting ? state : park(state, path, { ...draft, waiting })
}
