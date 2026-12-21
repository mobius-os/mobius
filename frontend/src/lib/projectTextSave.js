// Saving typed text into a project file without overwriting newer work.
//
// A save names the revision it replaces (`expectedRevision`) and the one the
// typing started from (`typedFrom`). When the file changed since (an agent's
// edit, someone else's save), the server refuses the save; the newer text is
// taken in around the typing (`takeInNewerText`) and saved again. A file
// renamed meanwhile is reported as `file_moved` (with `movedTo`) so the
// editor follows it; one removed as `file_removed`.
//
// Each file has one save owner (`saveAsFileOwner`): the newest save. An older
// save still running stops before its next write (`save_superseded`), so it
// can never take in the newer save's text and write its older typing back
// over it. Typing a closed editor left is older than any save of its file an
// editor started after it was left: it combines beneath that save's text,
// and where both changed the same lines it waits for a choice instead of
// replacing it (`keepTypingUntilSaved`).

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

function superseded() {
  const error = new Error('A newer save of this file took over.')
  error.code = 'save_superseded'
  return error
}

function changedElsewhere(latest) {
  const error = new Error('This file changed elsewhere on the same lines.')
  error.code = 'file_changed'
  error.latest = latest
  return error
}

/**
 * `source`: { writeFile(path, text, expectedRevision, { openedRevision }),
 * readFile(path), keepVersion?(revision, text) }. `typedFrom`: { revision,
 * text } the typing started from, or null for a new file. Resolves to
 * { saved, revision }: the text the file holds now and its revision. Rejects
 * with `file_changed` (and `latest`: { content, revision }) when the typing
 * and a newer edit changed the same lines on a source whose server does not
 * check combined saves, and with `save_superseded`, before writing again,
 * once `signal` (from `saveAsFileOwner`) says a newer save owns the file.
 * `yieldOnClash`: the typing is older than the newer text, so a clash rejects
 * with `file_changed` on any source, rather than the typing winning.
 */
export async function saveTypedText(source, { path, text, base, baseRevision, typedFrom, signal = null, yieldOnClash = false }) {
  let mine = text
  let from = base
  let expected = baseRevision
  let opened = typedFrom
  let handedOver = false
  for (let attempt = 0; attempt < ATTEMPTS; attempt += 1) {
    if (signal?.aborted) throw superseded()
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
    if (latest.status === 404) {
      const gone = new Error('This file was removed elsewhere.')
      gone.code = 'file_removed'
      throw gone
    }
    const data = await jsonOrThrow(latest, 'File refresh failed:')
    const combined = takeInNewerText(source, { text: mine, base: from }, data.content)
    if (!combined || (combined.clashed && yieldOnClash)) throw changedElsewhere({ content: data.content, revision: data.revision || null })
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

/**
 * What the editor's status says about its text: a refused save (or text the
 * server holds unwritten) is "Not saved" until it lands, never "Typing…".
 */
export function saveStatus({ saving, refused, typing }) {
  if (saving) return 'Saving…'
  if (refused) return 'Not saved'
  return typing ? 'Typing…' : 'Saved'
}

/**
 * The typing an editor still holds when it closes altogether (its project
 * left, the screen it was on replaced), as [path, { content, baseline,
 * revision, latest }] pairs to keep until saved (`keepTypingUntilSaved`): the
 * shown file's unsaved text and every file's kept draft. `shown` is the
 * editor's last state ({ selected, dirty, content, baseline, revision,
 * latest }); a file being co-edited (`coEditedPath`) is held by the server
 * instead. Typing waiting for a choice beside a newer version keeps that
 * version (`latest`), so it is kept for the choice rather than saved.
 */
export function typingLeftUnsaved({ shown, drafts, coEditedPath = null }) {
  const left = Object.entries(drafts || {})
  if (shown?.dirty && shown.selected && shown.selected !== coEditedPath) {
    const typing = { content: shown.content, baseline: shown.baseline, revision: shown.revision }
    left.push([shown.selected, shown.latest ? { ...typing, latest: shown.latest } : typing])
  }
  return left
}

// Typing an editor closed on before it saved, per file (`sourceId` and path),
// kept here until a save lands. A closed editor can neither show a failed
// save nor keep the text, so the typing must outlive it: a failure that looks
// temporary (an unreachable or busy server) is retried after each of
// `KEPT_TYPING_RETRY_MS`, then every `KEPT_TYPING_RETRY_EVERY_MS` while the
// page stays open, and showing the file again hands the typing back to an
// editor (`takeKeptTyping`), whose autosave and errors own it from then on.
// It lives only in this page, so while any is kept, closing or reloading the
// page asks first (`beforeunload`).
const keptTyping = new Map()
const KEPT_TYPING_RETRY_MS = [2000, 10000, 30000]
const KEPT_TYPING_RETRY_EVERY_MS = 60000
const fileKey = (sourceId, path) => `${sourceId}\n${path}`

// The save that owns each file now (`sourceId` and path), as its AbortController.
const fileSaveOwners = new Map()
// When an editor last started a save of each file, and when each kept typing
// was left, on one clock: what orders kept typing against editors' saves.
let moments = 0
const nextMoment = () => (moments += 1)
const editorSaveStarted = new Map()

function endFileSaveOwner(key) {
  fileSaveOwners.get(key)?.abort()
  fileSaveOwners.delete(key)
}

/**
 * Runs `save(signal)` as the only save of the file that may still write: an
 * earlier save of it stops before its next write, and this one does in turn
 * once a newer save starts or an editor takes the file's kept typing back
 * (`takeKeptTyping`). Pass `signal` on to `saveTypedText`. `keptTyping`: the
 * save is of typing a closed editor left (`keepTypingUntilSaved`), not an
 * editor's.
 */
export async function saveAsFileOwner(sourceId, path, save, { keptTyping: fromKept = false } = {}) {
  const key = fileKey(sourceId, path)
  if (!fromKept) editorSaveStarted.set(key, nextMoment())
  endFileSaveOwner(key)
  const owner = new AbortController()
  fileSaveOwners.set(key, owner)
  try {
    return await save(owner.signal)
  } finally {
    if (fileSaveOwners.get(key) === owner) fileSaveOwners.delete(key)
  }
}

function askBeforeUnload(event) {
  event.preventDefault()
  event.returnValue = ''
}

// Co-edited typing still being handed over, by handover, with its file's
// key: its session keeps sending what the server has not confirmed, and
// hands back whatever it cannot for an ordinary save, which the store then
// keeps. Until that settles it counts as kept typing for the leave question,
// and the file waits to open (`typingHandedOver`) (`handOverClosedTyping`).
const handingOver = new Map()
// Files waiting to open until their handovers settle: [key, resolve] pairs.
let handoverWaiters = []

const holdsTyping = () => keptTyping.size + handingOver.size > 0

// The leave question is registered exactly while the store holds typing,
// or typing is still being handed over to it.
function updateKeptTyping(change) {
  const wasHolding = holdsTyping()
  change(keptTyping)
  const holding = holdsTyping()
  const page = globalThis.window
  if (!page?.addEventListener || holding === wasHolding) return
  if (holding) page.addEventListener('beforeunload', askBeforeUnload)
  else page.removeEventListener('beforeunload', askBeforeUnload)
}

function saveMayWorkLater(cause) {
  return !cause?.code && !(cause?.status < 500)
}

/**
 * Keeps `typing` ({ content, baseline, revision, typedFrom, latest }) until
 * `save(typing)` resolves, retrying a failure that looks temporary for as
 * long as the page is open. `save(typing, path, { yieldOnClash })` must save
 * as the file's owner (`saveAsFileOwner`, with `keptTyping`), so a retry
 * still running when an editor takes the typing back writes nothing more,
 * and pass `yieldOnClash` on to `saveTypedText`: it is set once an editor
 * started a save of the file after the typing was left (`since`, a moment
 * from `handOverClosedTyping`, or now), as after a rename or a late
 * handover. The older typing then combines beneath that save, and where
 * both changed the same lines it waits for a choice, with that newer
 * version (`latest`), instead of replacing it. Typing left while already
 * waiting for that choice (it carries `latest`) is only kept: it saves only
 * through the choice, in the editor that takes it back. Resolves to 'saved', 'taken'
 * (an editor took the typing back, or newer typing for the file replaced it)
 * or 'kept' (a refusal retrying cannot fix, such as a clash: still here for
 * the file's next editor).
 */
export async function keepTypingUntilSaved({
  sourceId, path, typing, save, since = nextMoment(),
  retryDelays = KEPT_TYPING_RETRY_MS,
  retryEvery = KEPT_TYPING_RETRY_EVERY_MS,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
}) {
  let at = path
  let key = fileKey(sourceId, at)
  updateKeptTyping(kept => kept.set(key, typing))
  if (typing.latest) return 'kept'
  for (let attempt = 0; ; attempt += 1) {
    if (keptTyping.get(key) !== typing) return 'taken'
    try {
      await save(typing, at, { yieldOnClash: (editorSaveStarted.get(key) ?? 0) > since })
      if (keptTyping.get(key) === typing) updateKeptTyping(kept => kept.delete(key))
      return 'saved'
    } catch (cause) {
      if (keptTyping.get(key) !== typing) return 'taken'
      // Renamed meanwhile: the typing follows the file, and is offered back
      // when it opens under its new name, unless typing is kept there already.
      const movedKey = cause?.code === 'file_moved' && cause.movedTo && cause.movedTo !== at
        ? fileKey(sourceId, cause.movedTo) : null
      if (movedKey && !keptTyping.has(movedKey)) {
        const from = key
        updateKeptTyping(kept => { kept.delete(from); kept.set(movedKey, typing) })
        at = cause.movedTo
        key = movedKey
        continue
      }
      if (cause?.code === 'file_changed' && cause.latest) {
        const waiting = { ...typing, latest: cause.latest }
        updateKeptTyping(kept => kept.set(key, waiting))
        return 'kept'
      }
      if (!saveMayWorkLater(cause)) return 'kept'
    }
    await sleep(attempt < retryDelays.length ? retryDelays[attempt] : retryEvery)
  }
}

/**
 * Co-edited typing is being handed over (see `handingOver`): from now on the
 * store owns it, closing or reloading the page asks first, and the file
 * waits to open (`typingHandedOver`). Call it the moment the handover
 * starts, before anything is awaited. Returns `end(typing)`, called once the
 * handover ended with what the session handed back unconfirmed for the
 * store to keep (null when the server confirmed it all, or an open editor
 * took it): that is kept until it saves (`keepTypingUntilSaved`, with
 * `save` and any of its retry options), ordered from when the handover
 * started, and the promise it returns settles as that does. The question
 * stays registered throughout.
 */
export function handOverClosedTyping({ sourceId, path, save, ...retry }) {
  const handover = Symbol('handover')
  const key = fileKey(sourceId, path)
  const since = nextMoment()
  updateKeptTyping(() => handingOver.set(handover, key))
  let ended = false
  return typing => {
    if (ended) return Promise.resolve(null)
    ended = true
    // Kept (synchronously) before the handover is let go of.
    const kept = typing ? keepTypingUntilSaved({ sourceId, path, typing, save, since, ...retry }) : Promise.resolve(null)
    updateKeptTyping(() => handingOver.delete(handover))
    const open = new Set(handingOver.values())
    const ready = handoverWaiters.filter(([waiting]) => !open.has(waiting))
    handoverWaiters = handoverWaiters.filter(([waiting]) => open.has(waiting))
    for (const [, resolve] of ready) resolve()
    return kept
  }
}

/**
 * While typing for `path` is still being handed over, a promise that
 * resolves once it settles (then `takeKeptTyping` has it, if any was left
 * unsaved); otherwise null. The file opens only then: typing in it before
 * would be newer work made without the older typing, which coming back late
 * would then have to replace or be lost to.
 */
export function typingHandedOver(sourceId, path) {
  const key = fileKey(sourceId, path)
  if (![...handingOver.values()].includes(key)) return null
  return new Promise(resolve => { handoverWaiters.push([key, resolve]) })
}

/**
 * Hands an editor showing `path` the typing a closed editor left there
 * unsaved, once; or null. The editor owns the file's saves from then on: a
 * retry of that typing still running writes nothing more. Typing that
 * waits for a choice beside a newer version carries it (`latest`).
 */
export function takeKeptTyping(sourceId, path) {
  const key = fileKey(sourceId, path)
  const typing = keptTyping.get(key) || null
  if (!typing) return null
  endFileSaveOwner(key)
  updateKeptTyping(kept => kept.delete(key))
  return typing
}

/**
 * Lets go of files whose typing may still be saving (closing a file's tab,
 * leaving the project): waits up to `patienceMs` for their saves, then asks
 * (`confirm(paths)`) about any still unsaved. Resolves true to go ahead. A
 * request another navigation has overtaken (`stillWanted()` turned false)
 * is dropped: it neither asks nor goes ahead.
 */
export async function lettingGoOfTyping({
  paths, unsaved, confirm, stillWanted = () => true, patienceMs = 3000, stepMs = 150,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
}) {
  const left = () => paths.filter(path => unsaved().has(path))
  for (let waited = 0; waited < patienceMs && left().length && stillWanted(); waited += stepMs) {
    await sleep(stepMs)
  }
  if (!stillWanted()) return false
  const remaining = left()
  if (!remaining.length) return true
  return (await confirm(remaining)) && stillWanted()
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
