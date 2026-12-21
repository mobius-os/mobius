import { localStore, sessionStore } from '../../lib/workspaceStorage.js'

const QUESTION_DRAFT_PREFIX = 'qa-draft:'


function browserDraftStorages() {
  // A question choice is unfinished user input, not disposable view state.
  // Android may recreate a standalone PWA after a long offline/background
  // spell, which drops sessionStorage even though the chat itself comes back.
  // Keep the draft in durable storage; fall back to tab storage for
  // restricted/private contexts where durable storage is unavailable. A guest
  // has one grant store, which both accessors return.
  const stores = []
  for (const store of [localStore(), sessionStore()]) {
    if (store && !stores.includes(store)) stores.push(store)
  }
  return stores
}


function parsedDraft(storage, key) {
  try {
    const parsed = JSON.parse(storage.getItem(key) || 'null')
    if (!parsed) return null
    return {
      answers: parsed.answers && typeof parsed.answers === 'object'
        ? parsed.answers
        : {},
      otherTexts: parsed.otherTexts && typeof parsed.otherTexts === 'object'
        ? parsed.otherTexts
        : {},
      files: Array.isArray(parsed.files) ? parsed.files : [],
    }
  } catch {
    return null
  }
}


function questionFingerprint(questions) {
  const source = JSON.stringify((questions || []).map(q => ({
    header: q?.header || '',
    question: q?.question || '',
    multiSelect: !!q?.multiSelect,
    options: (q?.options || []).map(option => option?.label || ''),
  })))
  let hash = 2166136261
  for (let i = 0; i < source.length; i++) {
    hash ^= source.charCodeAt(i)
    hash = Math.imul(hash, 16777619)
  }
  return `legacy-${(hash >>> 0).toString(36)}`
}


export function questionDraftKey(chatId, questionId, questions) {
  if (chatId == null || chatId === '') return null
  const identity = questionId || questionFingerprint(questions)
  return `${QUESTION_DRAFT_PREFIX}${encodeURIComponent(String(chatId))}:${encodeURIComponent(String(identity))}`
}


export function readQuestionDraft(key, storage) {
  if (!key) return { answers: {}, otherTexts: {}, files: [] }
  const targets = storage ? [storage] : browserDraftStorages()
  for (let index = 0; index < targets.length; index++) {
    const draft = parsedDraft(targets[index], key)
    if (!draft) continue

    // sessionStorage was the original home for question drafts. Migrate a
    // surviving legacy value into durable storage on first read, then remove
    // the fallback copy only after the durable write succeeds. Keeping two
    // writable copies lets a cleared local draft resurrect an old choice.
    if (!storage && index > 0 && targets[0]) {
      try {
        targets[0].setItem(key, JSON.stringify({ version: 1, ...draft }))
        targets[index].removeItem(key)
      } catch { /* durable storage unavailable; keep the working fallback */ }
    }
    return draft
  }
  return { answers: {}, otherTexts: {}, files: [] }
}


export function writeQuestionDraft(key, { answers, otherTexts, files = [] }, storage) {
  if (!key) return
  const targets = storage ? [storage] : browserDraftStorages()
  const hasAnswers = Object.keys(answers || {}).length > 0
  const hasText = Object.values(otherTexts || {}).some(value => String(value || '').length > 0)
  const savedFiles = files.filter(file => file.status === 'done').map(({ name, size, mime_type, group }) => ({ name, size, mime_type, group, status: 'done' }))

  // Clearing is authoritative across every fallback. Returning after the
  // first successful remove leaves older session data available to resurrect.
  if (!hasAnswers && !hasText && savedFiles.length === 0) {
    for (const target of targets) {
      try { target.removeItem(key) } catch { /* blocked store */ }
    }
    return
  }

  const serialized = JSON.stringify({ version: 1, answers, otherTexts, files: savedFiles })
  for (const target of targets) {
    try {
      target.setItem(key, serialized)
      // Exactly one store owns the current value. Once a preferred write
      // succeeds, remove any legacy fallback so future reads are unambiguous.
      for (const fallback of targets) {
        if (fallback === target) continue
        try { fallback.removeItem(key) } catch { /* blocked fallback */ }
      }
      return
    } catch {
      // A storage object can exist but reject writes (notably some private
      // browsing modes). Try the next origin store before giving up.
    }
  }
}


export function clearQuestionDraft(key, storage) {
  if (!key) return
  const targets = storage ? [storage] : browserDraftStorages()
  for (const target of targets) {
    try { target.removeItem(key) } catch { /* private browsing */ }
  }
}


export function clearChatQuestionDrafts(chatId, storage) {
  if (chatId == null || chatId === '') return
  const prefix = `${QUESTION_DRAFT_PREFIX}${encodeURIComponent(String(chatId))}:`
  const targets = storage ? [storage] : browserDraftStorages()
  for (const target of targets) {
    try {
      const matches = []
      for (let i = 0; i < target.length; i++) {
        const key = target.key(i)
        if (key?.startsWith(prefix)) matches.push(key)
      }
      for (const key of matches) target.removeItem(key)
    } catch { /* private browsing */ }
  }
}


// The owner's unsent answers to a chat's open requests (OwnerRequestsPanel),
// one record per chat: drafts keyed by request id and the uploaded files
// attached to them (grouped by request id), under the same per-chat prefix so
// clearing a chat's question drafts clears these too.
function ownerRequestDraftsKey(chatId) {
  if (chatId == null || chatId === '') return null
  return `${QUESTION_DRAFT_PREFIX}${encodeURIComponent(String(chatId))}:owner-requests`
}


export function readOwnerRequestDrafts(chatId, storage) {
  const key = ownerRequestDraftsKey(chatId)
  const none = { drafts: {}, files: [] }
  if (!key) return none
  for (const target of storage ? [storage] : browserDraftStorages()) {
    try {
      const parsed = JSON.parse(target.getItem(key) || 'null')
      if (parsed?.drafts && typeof parsed.drafts === 'object') {
        return { drafts: parsed.drafts, files: Array.isArray(parsed.files) ? parsed.files : [] }
      }
    } catch { /* unreadable record: treat as absent */ }
  }
  return none
}


export function writeOwnerRequestDrafts(chatId, { drafts, files = [] }, storage) {
  const key = ownerRequestDraftsKey(chatId)
  if (!key) return
  const targets = storage ? [storage] : browserDraftStorages()
  // Only finished uploads can be restored; an upload in flight is lost.
  const savedFiles = files.filter(file => file.status === 'done')
    .map(({ name, size, mime_type, group }) => ({ name, size, mime_type, group, status: 'done' }))
  // Clearing is authoritative across every fallback, as for card drafts.
  if (!Object.keys(drafts || {}).length && !savedFiles.length) {
    for (const target of targets) {
      try { target.removeItem(key) } catch { /* blocked store */ }
    }
    return
  }
  const serialized = JSON.stringify({ version: 1, drafts: drafts || {}, files: savedFiles })
  for (const target of targets) {
    try {
      target.setItem(key, serialized)
      return
    } catch { /* quota or blocked store: try the next */ }
  }
}


// A request's saved files, as stored: only finished uploads, by what they are.
function savedRequestFiles(files, requestId) {
  return JSON.stringify(files.filter(file => file.group === requestId && file.status === 'done')
    .map(({ name, size, mime_type }) => [name, size, mime_type]))
}


// The requests whose draft or saved files differ between two panel states
// (`{drafts, files}`), of those named in `ids` or, by default, in either.
function differingRequestIds(a, b, ids = null) {
  const named = ids || new Set([
    ...Object.keys(a.drafts), ...Object.keys(b.drafts),
    ...a.files.map(file => file.group), ...b.files.map(file => file.group),
  ])
  return [...named].filter(id => id && (
    JSON.stringify(a.drafts[id]) !== JSON.stringify(b.drafts[id])
    || savedRequestFiles(a.files, id) !== savedRequestFiles(b.files, id)))
}


// The owner-request panels open on each chat, by drafts key: each hears the
// changes another saves, so one draft per request is current on every surface.
const ownerDraftPanels = new Map()


/**
 * Hear, as `listener(change)`, every change another panel on `chatId` saves
 * (saveOwnerRequestDraftChanges): `{ids, drafts, files}`, the requests it
 * changed and their drafts and finished files as it saved them (a missing
 * draft is a cleared one). Returns the unsubscribe.
 */
export function subscribeOwnerRequestDrafts(chatId, listener) {
  const key = ownerRequestDraftsKey(chatId)
  if (!key) return () => {}
  let panels = ownerDraftPanels.get(key)
  if (!panels) ownerDraftPanels.set(key, panels = new Set())
  panels.add(listener)
  return () => {
    panels.delete(listener)
    if (!panels.size && ownerDraftPanels.get(key) === panels) ownerDraftPanels.delete(key)
  }
}


/**
 * Save what one panel changed in a chat's owner-request drafts since `before`
 * (what it last read or saved), request by request, over the record as now
 * stored, and tell every other panel open on the chat (`from` is the saving
 * panel's own listener). Two panels can be open on one chat (the chat's own
 * block, an app's answer sheet): neither may write back its stale copy of a
 * request the other edited since, and each takes the other's change
 * (adoptOwnerRequestDraftChange), so a pick, a Submit or a rescue on either
 * works from the one current draft.
 */
export function saveOwnerRequestDraftChanges(chatId, before, after, storage, from = null) {
  const changed = differingRequestIds(before, after)
  if (!changed.length) return
  const change = {
    ids: changed,
    drafts: Object.fromEntries(changed.filter(id => after.drafts[id] !== undefined).map(id => [id, after.drafts[id]])),
    files: after.files.filter(file => changed.includes(file.group) && file.status === 'done')
      .map(({ name, size, mime_type, group }) => ({ name, size, mime_type, group, status: 'done' })),
  }
  const stored = readOwnerRequestDrafts(chatId, storage)
  const drafts = { ...stored.drafts }
  for (const id of changed) {
    if (after.drafts[id] === undefined) delete drafts[id]
    else drafts[id] = after.drafts[id]
  }
  const files = [
    ...stored.files.filter(file => !changed.includes(file.group)),
    ...after.files.filter(file => changed.includes(file.group)),
  ]
  writeOwnerRequestDrafts(chatId, { drafts, files }, storage)
  for (const listener of [...(ownerDraftPanels.get(ownerRequestDraftsKey(chatId)) || [])]) {
    if (listener !== from) listener(change)
  }
}


/**
 * A panel's `{drafts, files}` (`mine`, its upload chips) with another panel's
 * saved `change` taken in, or null when it already matches. For each changed
 * request the draft is the change's; its finished files are the change's,
 * keeping the panel's own chip for a file it already shows (`newId(file)`
 * names the rest) and its uploads still in flight. Every other request is
 * the panel's own.
 */
export function adoptOwnerRequestDraftChange(mine, change, newId) {
  const ids = differingRequestIds(mine, change, new Set(change.ids))
  if (!ids.length) return null
  const drafts = { ...mine.drafts }
  for (const id of ids) {
    if (change.drafts[id] === undefined) delete drafts[id]
    else drafts[id] = change.drafts[id]
  }
  const same = (a, b) => a.group === b.group && a.name === b.name && a.size === b.size && a.mime_type === b.mime_type
  const files = mine.files.filter(file => !ids.includes(file.group) || file.status !== 'done')
  for (const file of change.files.filter(item => ids.includes(item.group))) {
    const shown = mine.files.find(own => own.status === 'done' && same(own, file) && !files.includes(own))
    files.push(shown || { ...file, id: newId(file) })
  }
  return { ids, drafts, files }
}


/**
 * What a panel counts as saved (`saved`, the `{drafts, files}` its next save
 * compares against) once it took in `adopted` (adoptOwnerRequestDraftChange):
 * the adopted requests as the other panel saved them, every other request as
 * this panel last saved it. An edit or a finished upload of its own to
 * another request, not yet saved, stays unsaved, so its next save writes it.
 */
export function savedAfterAdopting(saved, adopted) {
  const drafts = { ...saved.drafts }
  for (const id of adopted.ids) {
    if (adopted.drafts[id] === undefined) delete drafts[id]
    else drafts[id] = adopted.drafts[id]
  }
  return {
    drafts,
    files: [
      ...saved.files.filter(file => !adopted.ids.includes(file.group)),
      ...adopted.files.filter(file => adopted.ids.includes(file.group)),
    ],
  }
}
