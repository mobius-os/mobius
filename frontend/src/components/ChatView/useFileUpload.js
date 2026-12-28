import { useState, useRef, useEffect, useCallback } from 'react'
import { getDeliveryReadySnapshot } from '../../lib/connectivityStore.js'
import { getAuthHeaders, getAuthSessionCacheKey, apiUrl, chatPath } from '../../api/client.js'
import { inMemoryCopy } from '../../lib/uploadFile.js'

/**
 * Hook encapsulating file upload state and API calls for chat attachments.
 *
 * @param {{ chatId: string, initialFiles?: Array }} options
 * @returns {{
 *   files: Array,
 *   addFiles: (fileList: File[], group?: string) => Promise<void>,
 *   removeFile: (id: string) => void,
 *   discardFiles: () => void,
 *   clearFiles: (opts?: {revoke?: boolean}) => void,
 *   restoreFiles: (files: Array) => void,
 *   releaseFiles: (files: Array) => void,
 * }}
 */
function isUploadInterruption(error) {
  return error instanceof TypeError || error?.name === 'TimeoutError'
    || error?.status === 408 || error?.status === 429 || error?.status >= 500
}

/** A saved draft file as a chip. Only local files keep their original id. */
function restoredFile(file, index) {
  return {
    id: file.id || `restored-${index}-${file.name || 'file'}`,
    name: file.name,
    size: file.size,
    mime_type: file.mime_type,
    objectUrl: file.objectUrl || (file.sourceFile?.type.startsWith('image/')
      ? URL.createObjectURL(file.sourceFile) : null),
    sourceFile: file.sourceFile,
    status: file.status || 'done',
    error: file.error || null,
    group: file.group,
  }
}

// An upload list several mounts can share by key. A question card is kept
// mounted in both worlds (Standard and Builder); passing one `shareKey` gives
// both copies the same chips, in-flight state and limit, so the per-card file
// cap and the submit guard count the whole card across the two worlds, not one
// copy. Without a key the list is private to the one hook, as before.
const sharedStores = new Map()

function makeStore(initialFiles) {
  return {
    files: initialFiles.map(restoredFile),
    // In-flight uploads explicitly removed or discarded are deleted on late
    // success. Shared question uploads survive the last unmount instead.
    discardedIds: new Set(),
    uploadLimit: null,
    // One setter per mounted copy; also the live count of copies, so the final
    // unmount can retire an idle list and revoke its object URLs.
    subscribers: new Set(),
  }
}

/** Test seam: forget every shared list, as a fresh page would. */
export function forgetSharedFileStores() { sharedStores.clear() }

/** Let a shared list go if nothing holds it any more, for an owner whose own
 * lifetime ended outside a mount (its `isPendingSubmit` now says false). */
export function releaseSharedFileStore(shareKey) {
  const store = sharedStores.get(shareKey)
  if (store) releaseIdleStore(store, shareKey)
}

function releaseIdleStore(store, shareKey) {
  // This also runs during effect cleanup, after an owner may have retired its
  // draft. `retainWhile` must only observe that draft, never resolve/create it.
  if (store.subscribers.size || store.files.some(file => file.status === 'uploading') || store.retainWhile?.()) return
  for (const file of store.files) {
    if (file.objectUrl) URL.revokeObjectURL(file.objectUrl)
  }
  if (shareKey != null && sharedStores.get(shareKey) === store) sharedStores.delete(shareKey)
}

export default function useFileUpload({ chatId, initialFiles = [], onFilesChange, onUploadSettled, shareKey = null, maxFiles = null, onCapExceeded, isLocked, isPendingSubmit, deferUnavailable = false }) {
  const authority = getAuthSessionCacheKey()
  const authorityIsCurrent = useCallback(() => getAuthSessionCacheKey() === authority, [authority])
  // The latest durable seed, used only when a store is (re)created. A
  // function is read at that moment, for an owner whose seed can be renewed
  // between render and effect (a StrictMode remount recreating its record).
  const initialRef = useRef(initialFiles)
  initialRef.current = initialFiles
  const seed = () => (typeof initialRef.current === 'function' ? initialRef.current() : initialRef.current)
  const privateRef = useRef(null)
  // Always resolve the backing store from its key, never a once-captured
  // object: a shared key maps to the one registry store (created on first use,
  // dropped when unmounted and idle), so a StrictMode remount or a changed key
  // converges every copy on the same store rather than splitting or crossing.
  const resolveStore = useCallback(() => {
    if (shareKey == null) {
      if (!privateRef.current) privateRef.current = makeStore(seed())
      return privateRef.current
    }
    // Leaving a keyless identity retires its private store; a later keyless
    // identity gets a fresh one rather than resurrecting the old chips.
    privateRef.current = null
    let store = sharedStores.get(shareKey)
    if (!store) {
      store = makeStore(seed())
      sharedStores.set(shareKey, store)
    }
    return store
  }, [shareKey])
  const store = resolveStore()
  const getFiles = useCallback(() => store.files, [store])
  store.retainWhile = isPendingSubmit
  const releaseIdleFiles = useCallback(() => releaseIdleStore(store, shareKey), [store, shareKey])
  const [files, setFiles] = useState(store.files)
  // When the key changes the backing store changes with it: adopt the new
  // store's list in the same render, before any effect or save reads a stale
  // one from the previous identity.
  const trackedStoreRef = useRef(store)
  if (trackedStoreRef.current !== store) {
    trackedStoreRef.current = store
    setFiles(store.files)
  }
  const onFilesChangeRef = useRef(onFilesChange)
  onFilesChangeRef.current = onFilesChange
  const onUploadSettledRef = useRef(onUploadSettled)
  onUploadSettledRef.current = onUploadSettled
  const onCapExceededRef = useRef(onCapExceeded)
  onCapExceededRef.current = onCapExceeded
  const isLockedRef = useRef(isLocked)
  isLockedRef.current = isLocked

  // Subscribe this copy to the live store for its key and keep it alive while
  // mounted. The final unmount keeps an in-flight shared upload until it
  // settles, then drops the idle store; a later mount restores from the
  // durable draft. Resolving inside the effect keeps a StrictMode mount→cleanup→mount
  // cycle on the same store as a sibling copy.
  useEffect(() => {
    const live = resolveStore()
    live.subscribers.add(setFiles)
    setFiles(live.files)
    return () => {
      live.subscribers.delete(setFiles)
      // Private lists have no durable question-draft owner to receive a late
      // result, so keep their original orphan-discard behavior.
      if (!live.subscribers.size && shareKey == null) {
        for (const file of live.files) {
          if (file.status !== 'uploading') continue
          live.discardedIds.add(file.id)
          if (file.objectUrl) URL.revokeObjectURL(file.objectUrl)
        }
        // No copy can show these pending chips now. Removing them makes the
        // private list idle and prevents a late settlement revoking twice.
        live.files = live.files.filter(file => file.status !== 'uploading')
      }
      // An in-flight upload still belongs to this draft after navigation.
      // Keep its store until settlement so a reopening copy can rejoin it.
      releaseIdleStore(live, shareKey)
    }
  }, [resolveStore, shareKey])

  // Every action below is wrapped in useCallback and reads its inputs through
  // refs, so the returned identities only change when `chatId` does. Callers
  // put these in dependency arrays (ChatView's `doSend`), and an unstable
  // identity there re-allocates `doSend` on every render, which breaks
  // MsgContent's memo and re-renders the whole transcript on each keystroke.
  const commitFiles = useCallback((nextOrUpdater) => {
    const next = typeof nextOrUpdater === 'function'
      ? nextOrUpdater(store.files)
      : nextOrUpdater
    store.files = next
    // Every mounted copy renders the one shared list.
    for (const subscriber of store.subscribers) subscriber(next)
    onFilesChangeRef.current?.(next)
    return next
  }, [store])

  const discardUpload = useCallback((file) => {
    // The server deletes only drafts no sent message or answer has claimed,
    // so a stale chip or late cleanup can never delete a file in use.
    if (!file?.name || !authorityIsCurrent()) return
    fetch(apiUrl(`/api${chatPath(chatId)}/uploads/${encodeURIComponent(file.name)}`), {
      method: 'DELETE', headers: getAuthHeaders(),
    }).catch(() => {})
  }, [chatId, authorityIsCurrent])

  // `group` is an opaque caller label kept on each chip, so one upload list
  // can serve several targets (a Question Box keeps each answer's files).
  const addFiles = useCallback(async (fileList, group) => {
    if (!authorityIsCurrent() || isLockedRef.current?.()) return
    if (!fileList.length) {
      releaseIdleStore(store, shareKey)
      return
    }
    // The card may be reused for another question before this request lands.
    // Bind persistence to the draft that admitted the file, not its later ref.
    const persistSettled = onUploadSettledRef.current

    // Admit against the live shared list, synchronously and before any chip or
    // network work, so two callbacks from one render cannot both take the last
    // slot: the first commit has already raised the count the second one reads.
    // A caller with no cap (maxFiles null) is never limited here.
    let admitted = Array.from(fileList)
    if (maxFiles != null) {
      const room = Math.max(0, maxFiles - store.files.length)
      if (admitted.length > room) onCapExceededRef.current?.()
      if (room <= 0) {
        releaseIdleStore(store, shareKey)
        return
      }
      admitted = admitted.slice(0, room)
    }

    const newChips = admitted.map(f => ({
      id: crypto.randomUUID(),
      group,
      name: f.name,
      size: f.size,
      mime_type: f.type,
      objectUrl: f.type.startsWith('image/') ? URL.createObjectURL(f) : null,
      sourceFile: deferUnavailable ? f : undefined,
      status: deferUnavailable && !getDeliveryReadySnapshot() ? 'deferred' : 'uploading',
      error: null,
    }))
    commitFiles(prev => [...prev, ...newChips])
    const retireStaleChips = () => {
      if (authorityIsCurrent()) return false
      const ids = new Set(newChips.map(chip => chip.id))
      for (const chip of newChips) {
        if (chip.objectUrl) URL.revokeObjectURL(chip.objectUrl)
        store.discardedIds.delete(chip.id)
      }
      store.files = store.files.filter(chip => !ids.has(chip.id))
      for (const subscriber of store.subscribers) subscriber(store.files)
      releaseIdleStore(store, shareKey)
      return true
    }

    if (newChips[0].status === 'deferred') return
    const deferChips = (ids) => commitFiles(prev => prev.map(c => ids.has(c.id)
      ? { ...c, status: 'deferred', error: null } : c))

    // Ask the owning upload route for its effective limit. A server override
    // may lower it, so a client-side literal would mislead the picker.
    if (store.uploadLimit?.chatId !== chatId || store.uploadLimit?.authority !== authority) {
      store.uploadLimit = {
        chatId,
        authority,
        promise: fetch(apiUrl(`/api${chatPath(chatId)}/upload-limits`), {
          headers: getAuthHeaders(),
          ...(deferUnavailable ? { signal: AbortSignal.timeout(15_000) } : {}),
        }).then(async res => {
          if (!res.ok) throw Object.assign(
            new Error('Could not check upload limit. Try again.'), { status: res.status },
          )
          const maxBytes = (await res.json()).max_bytes
          if (!Number.isSafeInteger(maxBytes) || maxBytes <= 0) {
            throw new Error('Upload limit is unavailable. Try again.')
          }
          return maxBytes
        }),
      }
    }
    let maxBytes
    try {
      maxBytes = await store.uploadLimit.promise
    } catch (error) {
      if (retireStaleChips()) return
      store.uploadLimit = null
      for (const chip of newChips) store.discardedIds.delete(chip.id)
      if (deferUnavailable && isUploadInterruption(error)) {
        deferChips(new Set(newChips.map(chip => chip.id)))
        releaseIdleStore(store, shareKey)
        return
      }
      commitFiles(prev => prev.map(c => newChips.some(chip => chip.id === c.id)
        ? { ...c, status: 'error', error: error.message } : c))
      releaseIdleStore(store, shareKey)
      return
    }

    // Limit discovery can outlive the workspace. Never start an upload using
    // whatever credentials happen to be current after its authority retires.
    if (retireStaleChips()) return

    for (let i = 0; i < newChips.length; i++) {
      const chip = newChips[i]
      // Removal during limit discovery happens before any upload has started.
      if (store.discardedIds.delete(chip.id)) {
        releaseIdleStore(store, shareKey)
        continue
      }
      if (deferUnavailable && !getDeliveryReadySnapshot()) {
        deferChips(new Set([chip.id]))
        releaseIdleStore(store, shareKey)
        continue
      }
      if (admitted[i].size > maxBytes) {
        commitFiles(prev => prev.map(c => c.id === chip.id ? {
          ...c, status: 'error',
          error: `${chip.name} exceeds the ${Math.floor(maxBytes / (1024 * 1024))} MiB upload limit.`,
        } : c))
        releaseIdleStore(store, shareKey)
        continue
      }
      try {
        const copy = await inMemoryCopy(admitted[i])
        if (store.discardedIds.has(chip.id)) continue
        if (retireStaleChips()) return
        // Multipart: the browser sets Content-Type with the boundary, so no
        // Content-Type header is sent here (apiFetch also leaves FormData alone).
        const fd = new FormData()
        fd.append('files', copy, admitted[i].name)
        const res = await fetch(apiUrl(`/api${chatPath(chatId)}/uploads`), {
          method: 'POST',
          headers: getAuthHeaders(),
          body: fd,
          ...(deferUnavailable ? { signal: AbortSignal.timeout(120_000) } : {}),
        })
        if (retireStaleChips()) return
        if (!res.ok) {
          if (deferUnavailable && isUploadInterruption({ status: res.status })) {
            deferChips(new Set([chip.id]))
            continue
          }
          const body = await res.text().catch(() => '')
          if (retireStaleChips()) return
          let msg = body || 'Upload failed'
          try { msg = JSON.parse(body).detail || msg } catch { /* plain response */ }
          commitFiles(prev => prev.map(c =>
            c.id === chip.id ? { ...c, status: 'error', error: msg } : c
          ))
        } else {
          // Update name from server response (sanitized filename).
          const data = await res.json().catch(() => [])
          if (retireStaleChips()) return
          const uploaded = data?.[0]
          if (!uploaded?.name) throw new Error('Upload response is missing file metadata')
          if (store.discardedIds.has(chip.id)) {
            discardUpload(uploaded)
            continue
          }
          commitFiles(prev => prev.map(c =>
            c.id === chip.id
              ? { ...c, name: uploaded.name, size: uploaded.size, mime_type: uploaded.mime_type, status: 'done', sourceFile: undefined }
              : c
          ))
          // A hidden or unmounted card has no visible-copy draft effect. Let
          // its owner persist this settled file against the original key.
          persistSettled?.(store.files)
        }
      } catch (err) {
        if (retireStaleChips()) return
        if (deferUnavailable && isUploadInterruption(err)) {
          deferChips(new Set([chip.id]))
          continue
        }
        commitFiles(prev => prev.map(c =>
          c.id === chip.id ? { ...c, status: 'error', error: err.message } : c
        ))
      } finally {
        store.discardedIds.delete(chip.id)
        releaseIdleStore(store, shareKey)
      }
    }
  }, [chatId, commitFiles, discardUpload, store, maxFiles, shareKey, authority, authorityIsCurrent, deferUnavailable])

  const removeFile = useCallback((id) => {
    if (isLockedRef.current?.()) return
    // Extract the side effects (URL revoke + network DELETE) from the
    // setFiles updater. React may double-invoke state updaters in
    // Strict Mode, which would fire two DELETE requests for the same
    // file. Compute the next state first, then apply side effects once.
    const removing = store.files.find(c => c.id === id)
    if (removing?.objectUrl) URL.revokeObjectURL(removing.objectUrl)
    commitFiles(prev => prev.filter(c => c.id !== id))
    if (removing?.status === 'uploading') store.discardedIds.add(id)
    if (removing?.status === 'done') discardUpload(removing)
  }, [commitFiles, discardUpload, store])

  const releaseFiles = useCallback((fileList) => {
    for (const f of fileList || []) {
      if (f.objectUrl) URL.revokeObjectURL(f.objectUrl)
    }
  }, [])

  const clearFiles = useCallback(({ revoke = true } = {}) => {
    const current = store.files
    for (const file of current) {
      if (file.status === 'uploading') store.discardedIds.add(file.id)
    }
    if (revoke) releaseFiles(current)
    commitFiles([])
  }, [releaseFiles, commitFiles, store])

  // A submitted answer claims only the files present when it began. An older
  // upload can finish while the answer is pending; it is not part of that
  // answer and must remain in the draft rather than being deleted or cleared.
  const releaseSubmittedFiles = useCallback((ids) => {
    const claimed = new Set(ids)
    const released = store.files.filter(file => claimed.has(file.id))
    releaseFiles(released)
    return commitFiles(prev => prev.filter(file => !claimed.has(file.id)))
  }, [commitFiles, releaseFiles, store])

  // Drop every held file. The server keeps any a sent message or answer has
  // already claimed, so callers need not work out which ones were sent.
  const discardFiles = useCallback(() => {
    for (const file of store.files) {
      // A failed chip never got a server name; its local name could belong
      // to someone else's draft, so only finished uploads are discarded.
      if (file.status === 'uploading') store.discardedIds.add(file.id)
      else if (file.status === 'done') discardUpload(file)
    }
    clearFiles()
  }, [clearFiles, discardUpload, store])

  const restoreFiles = useCallback((fileList) => {
    const restored = Array.isArray(fileList) ? fileList.map(restoredFile) : []
    // Chips the restored list drops are let go like removed ones: their
    // previews are freed and an upload still in flight is discarded on arrival.
    const kept = new Set(restored.map(file => file.id))
    for (const file of store.files) {
      if (kept.has(file.id)) continue
      if (file.objectUrl) URL.revokeObjectURL(file.objectUrl)
      if (file.status === 'uploading') store.discardedIds.add(file.id)
    }
    commitFiles(restored)
  }, [commitFiles, store])

  // A committed send/edit takes ownership of these particular chips without
  // deleting a server upload or affecting files added while saving.
  const forgetFiles = useCallback((ids) => {
    const current = store.files
    releaseFiles(current.filter(file => ids.has(file.id)))
    return commitFiles(current.filter(file => !ids.has(file.id)))
  }, [commitFiles, releaseFiles, store])

  const markUploaded = useCallback((uploaded) => {
    commitFiles(prev => prev.map(chip => {
      const file = uploaded.get(chip.id)
      return file ? { ...chip, ...file, sourceFile: undefined, status: 'done' } : chip
    }))
  }, [commitFiles])

  return { files, getFiles, addFiles, removeFile, clearFiles, restoreFiles, releaseFiles, releaseSubmittedFiles, releaseIdleFiles, discardFiles, forgetFiles, markUploaded }
}
