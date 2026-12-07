import { useState, useRef, useEffect, useCallback } from 'react'
import { getAuthHeaders, BASE, chatPath } from '../../api/client.js'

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
/** A saved draft file as a chip: saved drafts keep metadata, not chip ids. */
function restoredFile(file, index) {
  return {
    id: file.id || `restored-${index}-${file.name || 'file'}`,
    name: file.name,
    size: file.size,
    mime_type: file.mime_type,
    objectUrl: file.objectUrl || null,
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
    // In-flight uploads a subscriber gave up on (removed, discarded or last
    // unmounted): their late success is discarded instead of shown.
    discardedIds: new Set(),
    uploadLimit: null,
    // One setter per mounted copy; also the live count of copies, so the final
    // unmount (an empty set) is the only one that revokes shared object URLs.
    subscribers: new Set(),
  }
}

export default function useFileUpload({ chatId, initialFiles = [], onFilesChange, shareKey = null, maxFiles = null, onCapExceeded }) {
  // The latest durable seed, used only when a store is (re)created.
  const initialRef = useRef(initialFiles)
  initialRef.current = initialFiles
  const privateRef = useRef(null)
  // Always resolve the backing store from its key, never a once-captured
  // object: a shared key maps to the one registry store (created on first use,
  // dropped by its last unmount), so a StrictMode remount or a changed key
  // converges every copy on the same store rather than splitting or crossing.
  const resolveStore = useCallback(() => {
    if (shareKey == null) {
      if (!privateRef.current) privateRef.current = makeStore(initialRef.current)
      return privateRef.current
    }
    // Leaving a keyless identity retires its private store; a later keyless
    // identity gets a fresh one rather than resurrecting the old chips.
    privateRef.current = null
    let store = sharedStores.get(shareKey)
    if (!store) {
      store = makeStore(initialRef.current)
      sharedStores.set(shareKey, store)
    }
    return store
  }, [shareKey])
  const store = resolveStore()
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
  const onCapExceededRef = useRef(onCapExceeded)
  onCapExceededRef.current = onCapExceeded

  // Subscribe this copy to the live store for its key and keep it alive while
  // mounted. The final unmount (no subscribers left) revokes surviving object
  // URLs and drops a shared store so a later mount restores from the durable
  // draft. Resolving inside the effect keeps a StrictMode mount→cleanup→mount
  // cycle on the same store as a sibling copy.
  useEffect(() => {
    const live = resolveStore()
    live.subscribers.add(setFiles)
    setFiles(live.files)
    return () => {
      live.subscribers.delete(setFiles)
      if (live.subscribers.size > 0) return
      for (const f of live.files) {
        if (f.objectUrl) URL.revokeObjectURL(f.objectUrl)
        // Completed uploads are durable drafts. In-flight uploads have no saved
        // server name yet, and cannot be restored after the last copy unmounts.
        if (f.status === 'uploading') live.discardedIds.add(f.id)
      }
      if (shareKey != null) sharedStores.delete(shareKey)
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
    if (!file?.name) return
    fetch(`${BASE}/api${chatPath(chatId)}/uploads/${encodeURIComponent(file.name)}`, {
      method: 'DELETE', headers: getAuthHeaders(),
    }).catch(() => {})
  }, [chatId])

  // `group` is an opaque caller label kept on each chip, so one upload list
  // can serve several targets (a Question Box keeps each answer's files).
  const addFiles = useCallback(async (fileList, group) => {
    if (!fileList.length) return

    // Admit against the live shared list, synchronously and before any chip or
    // network work, so two callbacks from one render cannot both take the last
    // slot: the first commit has already raised the count the second one reads.
    // A caller with no cap (maxFiles null) is never limited here.
    let admitted = Array.from(fileList)
    if (maxFiles != null) {
      const room = Math.max(0, maxFiles - store.files.length)
      if (admitted.length > room) onCapExceededRef.current?.()
      if (room <= 0) return
      admitted = admitted.slice(0, room)
    }

    const newChips = admitted.map(f => ({
      id: crypto.randomUUID(),
      group,
      name: f.name,
      size: f.size,
      mime_type: f.type,
      objectUrl: f.type.startsWith('image/') ? URL.createObjectURL(f) : null,
      status: 'uploading',
      error: null,
    }))
    commitFiles(prev => [...prev, ...newChips])

    // Ask the owning upload route for its effective limit. A server override
    // may lower it, so a client-side literal would mislead the picker.
    if (store.uploadLimit?.chatId !== chatId) {
      store.uploadLimit = {
        chatId,
        promise: fetch(`${BASE}/api${chatPath(chatId)}/upload-limits`, {
          headers: getAuthHeaders(),
        }).then(async res => {
          if (!res.ok) throw new Error('Could not check upload limit. Try again.')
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
      store.uploadLimit = null
      for (const chip of newChips) store.discardedIds.delete(chip.id)
      commitFiles(prev => prev.map(c => newChips.some(chip => chip.id === c.id)
        ? { ...c, status: 'error', error: error.message } : c))
      return
    }

    for (let i = 0; i < newChips.length; i++) {
      const chip = newChips[i]
      // Removal during limit discovery happens before any upload has started.
      if (store.discardedIds.delete(chip.id)) continue
      if (admitted[i].size > maxBytes) {
        commitFiles(prev => prev.map(c => c.id === chip.id ? {
          ...c, status: 'error',
          error: `${chip.name} exceeds the ${Math.floor(maxBytes / (1024 * 1024))} MiB upload limit.`,
        } : c))
        continue
      }
      try {
        // Multipart: the browser sets Content-Type with the boundary, so no
        // Content-Type header is sent here (apiFetch also leaves FormData alone).
        const fd = new FormData()
        fd.append('files', admitted[i])
        const res = await fetch(`${BASE}/api${chatPath(chatId)}/uploads`, {
          method: 'POST',
          headers: getAuthHeaders(),
          body: fd,
        })
        if (!res.ok) {
          const body = await res.text().catch(() => '')
          let msg = body || 'Upload failed'
          try { msg = JSON.parse(body).detail || msg } catch { /* plain response */ }
          commitFiles(prev => prev.map(c =>
            c.id === chip.id ? { ...c, status: 'error', error: msg } : c
          ))
        } else {
          // Update name from server response (sanitized filename).
          const data = await res.json().catch(() => [])
          const uploaded = data?.[0]
          if (!uploaded?.name) throw new Error('Upload response is missing file metadata')
          if (store.discardedIds.has(chip.id)) {
            discardUpload(uploaded)
            continue
          }
          commitFiles(prev => prev.map(c =>
            c.id === chip.id
              ? { ...c, name: uploaded.name, size: uploaded.size, mime_type: uploaded.mime_type, status: 'done' }
              : c
          ))
        }
      } catch (err) {
        commitFiles(prev => prev.map(c =>
          c.id === chip.id ? { ...c, status: 'error', error: err.message } : c
        ))
      } finally {
        store.discardedIds.delete(chip.id)
      }
    }
  }, [chatId, commitFiles, discardUpload, store, maxFiles])

  const removeFile = useCallback((id) => {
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
    if (revoke) releaseFiles(current)
    commitFiles([])
  }, [releaseFiles, commitFiles, store])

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

  return { files, addFiles, removeFile, clearFiles, restoreFiles, releaseFiles, discardFiles }
}
