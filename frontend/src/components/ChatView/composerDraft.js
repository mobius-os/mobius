import {
  clear as clearIdbStore,
  createStore,
  del as delIdbValue,
  get as getIdbValue,
  set as setIdbValue,
} from 'idb-keyval'
import { reclaimStoredStreamSnapshots } from './streamSnapshotCache.js'
// A guest's drafts live only in its grant's tab storage: never in the owner's
// durable IndexedDB store, and never in the page-wide memory mirror, which is
// not partitioned by grant.
import { isOwnerWorkspace, sessionStore } from '../../lib/workspaceStorage.js'

function availableStorage(storage) {
  return storage !== undefined ? storage : sessionStore()
}

const DRAFT_ENVELOPE = 'mobius-composer-draft'
const DRAFT_VERSION = 2
const DURABLE_DRAFT_DB = 'mobius-owner-drafts'
const DURABLE_DRAFT_STORE = 'drafts-v1'
const COMPOSER_HANDOFF_KEY = 'composer-handoff'
const durableDraftStore = createStore(DURABLE_DRAFT_DB, DURABLE_DRAFT_STORE)

// Same-document navigation must never depend on a fallible browser-storage
// round-trip. A present entry with raw:null is an intentional empty tombstone;
// absence means this module has not learned the chat's current value yet.
const liveDrafts = new Map()
const draftRevisions = new Map()

const NO_DURABLE_WRITE = Symbol('no-durable-draft-write')
const durableWrites = new Map()
let durableGeneration = 0
let lastDraftTimestamp = 0

function draftId(chatId) {
  return String(chatId)
}

function revisionOf(chatId) {
  return draftRevisions.get(draftId(chatId)) || 0
}

function rememberLiveDraft(chatId, raw, source, { advance = false } = {}) {
  const id = draftId(chatId)
  if (advance) draftRevisions.set(id, revisionOf(id) + 1)
  liveDrafts.set(id, { raw, source })
}

function queueDurableDraftWrite(chatId, raw) {
  if (!isOwnerWorkspace()) return Promise.resolve()
  const id = draftId(chatId)
  let state = durableWrites.get(id)
  if (state) {
    state.latest = raw
    return state.done
  }

  const generation = durableGeneration
  let resolveDone
  state = {
    latest: raw,
    done: new Promise(resolve => { resolveDone = resolve }),
  }
  durableWrites.set(id, state)

  const drain = async () => {
    while (state.latest !== NO_DURABLE_WRITE && generation === durableGeneration) {
      const next = state.latest
      state.latest = NO_DURABLE_WRITE
      try {
        if (next == null) await delIdbValue(id, durableDraftStore)
        else await setIdbValue(id, next, durableDraftStore)
      } catch {
        // The synchronous memory mirror remains authoritative for this page.
        // Session storage is attempted independently by persistComposerDraft.
      }
    }
  }

  const finishDrain = () => {
    // A microtask may enqueue a fresher value after drain's final loop check
    // but before its promise continuation runs. Re-open the drain rather than
    // resolving a write that never reached the database.
    if (state.latest !== NO_DURABLE_WRITE && generation === durableGeneration) {
      void drain().finally(finishDrain)
      return
    }
    if (durableWrites.get(id) === state) durableWrites.delete(id)
    resolveDone()
  }
  void drain().finally(finishDrain)
  return state.done
}

export function composerDraftRevision(chatId) {
  if (chatId == null) return 0
  return isOwnerWorkspace() ? revisionOf(chatId) : 0
}

export async function flushComposerDraftPersistence() {
  while (durableWrites.size > 0) {
    await Promise.all([...durableWrites.values()].map(state => state.done))
  }
}

/** Clear both the live mirror and the dedicated owner-draft database on logout. */
export async function clearDurableComposerDrafts() {
  if (!isOwnerWorkspace()) return
  durableGeneration += 1
  liveDrafts.clear()
  draftRevisions.clear()
  lastDraftTimestamp = 0
  for (const state of durableWrites.values()) state.latest = NO_DURABLE_WRITE
  await Promise.all([...durableWrites.values()].map(state => state.done))
  try { await clearIdbStore(durableDraftStore) } catch {}
}

// Test-only: emulate a document reload without deleting the durable database.
export function _clearComposerDraftMemoryForTests() {
  liveDrafts.clear()
  draftRevisions.clear()
  lastDraftTimestamp = 0
}

function attachmentMetadata(attachment) {
  return {
    name: attachment.name,
    size: Number.isFinite(attachment.size) ? attachment.size : 0,
    mime_type: typeof attachment.mime_type === 'string'
      ? attachment.mime_type
      : 'application/octet-stream',
  }
}

function isNamedAttachment(attachment) {
  return !!(
    attachment
    && typeof attachment.name === 'string'
    && attachment.name.length > 0
  )
}

// Live upload state is an explicit trust boundary: only a completed upload is
// safe to persist as a sendable draft. Unknown/future states fail closed.
function completedAttachments(attachments) {
  if (!Array.isArray(attachments)) return []
  return attachments
    .filter(attachment => isNamedAttachment(attachment) && attachment.status === 'done')
    .map(attachmentMetadata)
}

// Stored envelopes are intentionally status-less because persistence already
// crossed the completed-only boundary above. Reject status-bearing/malformed
// rows instead of accidentally blessing a future pending state on reload.
function storedAttachments(attachments) {
  if (!Array.isArray(attachments)) return []
  return attachments
    .filter(attachment => isNamedAttachment(attachment) && attachment.status === undefined)
    // The envelope stays status-less on disk, but the live composer boundary
    // is explicit: a successfully validated stored row is a completed upload.
    // Returning `done` prevents the mount persistence effect (and React strict
    // remount) from immediately filtering the restored attachment back out.
    .map(attachment => ({ ...attachmentMetadata(attachment), status: 'done' }))
}

function decodeDraft(value) {
  // Files are structured-cloned only by the owner draft database, never
  // serialized into Web Storage. An interrupted upload restores as local.
  const raw = typeof value === 'object' && value !== null ? value.metadata : value
  const files = value?.localFiles || []
  if (!raw) return { input: '', attachments: [], updatedAt: null }
  try {
    const parsed = JSON.parse(raw)
    if (parsed?.type === DRAFT_ENVELOPE
        && (parsed.version === 1 || parsed.version === DRAFT_VERSION)) {
      if (Number.isFinite(parsed.updated_at)) {
        lastDraftTimestamp = Math.max(lastDraftTimestamp, parsed.updated_at)
      }
      return {
        input: typeof parsed.input === 'string' ? parsed.input : '',
        attachments: [
          ...storedAttachments(parsed.attachments),
          ...files.map(({ id, name, blob }) => ({
            id, name, size: blob.size, mime_type: blob.type,
            sourceFile: blob, status: 'deferred',
          })),
        ],
        updatedAt: Number.isFinite(parsed.updated_at) ? parsed.updated_at : null,
      }
    }
  } catch { /* legacy plain text */ }
  return {
    input: typeof raw === 'string' ? raw : '',
    attachments: [],
    updatedAt: null,
  }
}

function publicDraft(decoded) {
  return { input: decoded.input, attachments: decoded.attachments }
}

function encodeDraft(input, attachments, hasLocalFiles) {
  const safeAttachments = completedAttachments(attachments)
  if (!input && safeAttachments.length === 0 && !hasLocalFiles) return null
  // Date.now() can repeat across several keystrokes. A strictly monotonic
  // value lets async hydration distinguish a newer durable write from the
  // older session copy even when quota failed within the same millisecond.
  lastDraftTimestamp = Math.max(Date.now(), lastDraftTimestamp + 1)
  return JSON.stringify({
    type: DRAFT_ENVELOPE,
    version: DRAFT_VERSION,
    updated_at: lastDraftTimestamp,
    input: typeof input === 'string' ? input : '',
    attachments: safeAttachments.map(({ status: _status, ...attachment }) => attachment),
  })
}

/**
 * Reads either the current structured draft or a legacy plain-text draft.
 * Object URLs are deliberately not stored: they stop working when the chat
 * unmounts. Restored image cards point at the already-uploaded chat file.
 */
export function readComposerDraft(chatId, storage) {
  if (chatId == null) return { input: '', attachments: [] }
  // Guest drafts use the grant-partitioned tab store directly. Never consult
  // the owner/chat keyed live mirror when a grant changes in this document.
  const useLiveMirror = storage === undefined && isOwnerWorkspace()
  const id = draftId(chatId)
  if (useLiveMirror && liveDrafts.has(id)) {
    return publicDraft(decodeDraft(liveDrafts.get(id).raw))
  }

  const target = availableStorage(storage)
  if (!target) return { input: '', attachments: [] }
  try {
    const raw = target.getItem(`draft:${chatId}`)
    if (useLiveMirror && raw) rememberLiveDraft(id, raw, 'session')
    return publicDraft(decodeDraft(raw))
  } catch {
    return { input: '', attachments: [] }
  }
}

/**
 * Resolve the durable fallback after mount without overwriting a newer local
 * edit. Versioned session and IndexedDB values carry the same timestamp, so a
 * reload can recover a newer durable write even when quota left an older
 * session value behind. Legacy plain-text session drafts win over durable data
 * because app-to-chat handoffs still intentionally use that format.
 */
export async function readComposerDraftAsync(chatId) {
  if (chatId == null) return { input: '', attachments: [] }
  if (!isOwnerWorkspace()) return readComposerDraft(chatId)
  const id = draftId(chatId)
  // A cold start has not mirrored this chat yet: read session storage first so
  // the comparison below weighs both persisted copies, not IndexedDB alone.
  if (!liveDrafts.has(id)) readComposerDraft(chatId)
  const revisionAtStart = revisionOf(id)
  const current = liveDrafts.get(id)
  if (current?.source === 'live' || current?.source === 'durable') {
    return publicDraft(decodeDraft(current.raw))
  }

  let durableRaw = null
  try { durableRaw = await getIdbValue(id, durableDraftStore) } catch {}

  if (revisionOf(id) !== revisionAtStart) {
    return publicDraft(decodeDraft(liveDrafts.get(id)?.raw))
  }

  const latestCurrent = liveDrafts.get(id)
  const currentDecoded = decodeDraft(latestCurrent?.raw)
  const durableDecoded = decodeDraft(durableRaw)
  const currentIsLegacy = latestCurrent?.raw && currentDecoded.updatedAt == null
  const durableIsNewer = durableRaw && !currentIsLegacy && (
    !latestCurrent?.raw
    || (durableDecoded.updatedAt ?? -1) > (currentDecoded.updatedAt ?? -1)
    || (durableRaw.localFiles?.length && durableDecoded.updatedAt === currentDecoded.updatedAt)
  )

  if (durableIsNewer) {
    rememberLiveDraft(id, durableRaw, 'durable')
    return publicDraft(durableDecoded)
  }
  if (latestCurrent?.raw) {
    queueDurableDraftWrite(id, latestCurrent.raw)
    return publicDraft(currentDecoded)
  }
  if (durableRaw) {
    rememberLiveDraft(id, durableRaw, 'durable')
    return publicDraft(durableDecoded)
  }
  return { input: '', attachments: [] }
}

export function clearComposerDraft(chatId, storage) {
  if (chatId == null) return
  if (storage === undefined) {
    if (isOwnerWorkspace()) {
      rememberLiveDraft(chatId, null, 'live', { advance: true })
      queueDurableDraftWrite(chatId, null)
    }
  }
  const target = availableStorage(storage)
  if (!target) return
  try { target.removeItem(`draft:${chatId}`) } catch {}
}

/**
 * Persist a composer value immediately.
 *
 * This deliberately belongs on the input event path rather than only in a
 * React effect. A browser back gesture can commit navigation and unmount the
 * chat before passive effects run, especially while the mobile keyboard is
 * settling. Synchronous storage here makes the text durable before React gets
 * a chance to remove the composer.
 */
export function persistComposerDraft(chatId, input, attachments = [], storage) {
  const useDurableStore = storage === undefined && isOwnerWorkspace()
  if (chatId == null) return false
  const key = `draft:${chatId}`
  const localFiles = useDurableStore
    ? attachments.filter(chip => chip.sourceFile && ['uploading', 'deferred'].includes(chip.status))
        .map(chip => ({ id: chip.id, name: chip.name, blob: chip.sourceFile }))
    : []
  const value = encodeDraft(input, attachments, localFiles.length > 0)

  if (useDurableStore) {
    const durableValue = localFiles.length ? { metadata: value, localFiles } : value
    rememberLiveDraft(chatId, durableValue, 'live', { advance: true })
    queueDurableDraftWrite(chatId, durableValue)
  }

  const target = availableStorage(storage)
  // Dedicated memory + IndexedDB ownership does not depend on Web Storage
  // being exposed (private/opaque contexts can deny it altogether).
  if (!target) return useDurableStore

  try {
    if (value) target.setItem(key, value)
    else target.removeItem(key)
    return true
  } catch (error) {
    const quotaExceeded = error?.name === 'QuotaExceededError' || error?.code === 22
    if (!useDurableStore) return false
    if (!quotaExceeded) {
      // Security/privacy modes may expose a Storage object whose writes still
      // fail. The live mirror and independent durable write remain valid.
      return true
    }

    // Owner text outranks a regenerable stream-remount cache. Reclaim that
    // cache and retry once, but never delete this or another chat's draft.
    reclaimStoredStreamSnapshots(target)
    try {
      if (value) target.setItem(key, value)
      else target.removeItem(key)
    } catch {
      // The live mirror + dedicated IndexedDB write still preserve the draft.
    }
    return true
  }
}

/**
 * Add text and completed uploads after a chat's saved draft, as its open
 * composer does with a reply its question block could not send
 * (ChatView's rescueOwnerDraft), for a surface that answers the chat's
 * requests while the chat itself may not be mounted (OwnerRequestAnswerSheet).
 * Resolves to the combined text.
 */
export async function appendComposerDraft(chatId, { text = '', files = [] } = {}) {
  await readComposerDraftAsync(chatId)
  const saved = readComposerDraft(chatId)
  const input = !text ? saved.input
    : saved.input.trim() ? `${saved.input.trimEnd()}\n${text}` : text
  const attachments = [...saved.attachments, ...files.map(({ group: _group, ...file }) => file)]
  persistComposerDraft(chatId, input, attachments)
  return input
}

/**
 * Stage text for a chat that another app surface is about to open.
 *
 * The per-chat draft is the durable owner. A small chat-keyed intent record
 * tells the destination whether this exact value should submit automatically;
 * no other chat can claim it.
 */
export function stageComposerHandoff(
  chatId,
  input,
  { autoSend = false, storage } = {},
) {
  if (chatId == null || typeof input !== 'string' || input.length === 0) return false
  const persisted = persistComposerDraft(chatId, input, [], storage)
  const target = availableStorage(storage)
  if (!target) return persisted

  try {
    target.setItem(COMPOSER_HANDOFF_KEY, JSON.stringify({
      chatId: String(chatId),
      input,
      autoSend: !!autoSend,
    }))
  } catch {
    // The keyed draft still survives through the live/durable owner.
  }
  return persisted
}

export function readComposerHandoff(chatId, storage) {
  const target = availableStorage(storage)
  if (!target || chatId == null) return { draft: null, autoSendDraft: null }
  try {
    const parsed = JSON.parse(
      target.getItem(COMPOSER_HANDOFF_KEY) || 'null',
    )
    if (String(parsed?.chatId) !== String(chatId)
        || typeof parsed.input !== 'string'
        || !parsed.input) {
      return { draft: null, autoSendDraft: null }
    }
    return {
      draft: parsed.input,
      autoSendDraft: parsed.autoSend === true ? parsed.input : null,
    }
  } catch {
    return { draft: null, autoSendDraft: null }
  }
}

/** Claim one matching handoff synchronously; stale or duplicate consumers lose. */
export function consumeComposerHandoff(
  chatId,
  input,
  { autoSend = false, storage } = {},
) {
  const target = availableStorage(storage)
  if (!target || chatId == null || typeof input !== 'string') return false
  try {
    const parsed = JSON.parse(target.getItem(COMPOSER_HANDOFF_KEY) || 'null')
    if (String(parsed?.chatId) === String(chatId)
        && parsed?.input === input
        && parsed?.autoSend === !!autoSend) {
      target.removeItem(COMPOSER_HANDOFF_KEY)
      return true
    }
  } catch { /* unavailable browser storage */ }
  return false
}
