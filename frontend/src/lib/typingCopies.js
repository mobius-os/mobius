// Typing in a project file that has not saved yet, copied to this browser so
// a reload, a closed project or a phone discarding the page does not lose it.
// Typing saves itself a moment after each pause (ProjectFinder), so a copy
// only ever holds what did not reach the server.
//
// A copy is never put back into its file, which may have changed, moved or
// gone since. What an earlier visit left is only offered: to copy, keep as a
// new file, or discard (KeptTyping.jsx). A copy goes once exactly its text is
// saved, or when the person lets go of it; nothing else removes it.
//
// Every editor (a tab, a page load) writes under keys of its own, so none
// replaces or removes another's. When the browser has no room, the copy made
// before stays.
//
// The keys start with `draft:`, so signing out clears copies like every
// draft (ownerDraftStorage.js). A link guest's typing is not copied.

import { getToken, isEphemeralAuth } from '../api/client.js'
import { isAtOrUnder, movedPath } from './projectFinderNav.js'
import { isOwnerWorkspace, localStore } from './workspaceStorage.js'

const PREFIX = 'draft:project-typing:'
const COPY_MS = 1000
const storage = () => (isEphemeralAuth() ? null : localStore())
// The owner's credential lasts one sign-in: an editor from before a sign-out
// copies nothing after it.
const signIn = () => (isOwnerWorkspace() ? getToken() : null)

const listeners = new Set()
const changed = () => { for (const listener of [...listeners]) listener() }
// Copies this page still has the typing of, or is saving: how many ways each.
// They are not offered.
const inUse = new Map()
const take = key => { inUse.set(key, (inUse.get(key) || 0) + 1) }
const letGo = key => {
  const left = inUse.get(key) - 1
  if (left) inUse.set(key, left)
  else { inUse.delete(key); changed() }
}

/** The copies one editor of a file source (`scope`) keeps, one per file. */
export function typingCopies(scope) {
  const signedInAs = signIn()
  const held = new Map() // path -> { key, path, text, stored }
  let timer = null
  const release = copy => {
    if (held.get(copy.path) !== copy) return
    held.delete(copy.path)
    letGo(copy.key)
  }
  const remove = copy => {
    try { storage()?.removeItem(copy.key) } catch { /* storage unavailable */ }
    release(copy)
  }
  const copies = {
    /** The file's unsaved typing, if there is any. */
    text: path => held.get(path)?.text,
    /** The file's unsaved typing as it is now. */
    note(path, text) {
      let copy = held.get(path)
      if (!copy) {
        copy = { key: `${PREFIX}${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`, path }
        held.set(path, copy)
        take(copy.key)
      }
      if (copy.text === text) return
      Object.assign(copy, { text, stored: false })
      timer ??= setTimeout(copies.flush, COPY_MS)
    },
    flush() {
      clearTimeout(timer)
      timer = null
      const store = storage()
      if (!store || signIn() !== signedInAs) return
      for (const copy of held.values()) {
        if (copy.stored) continue
        try {
          store.setItem(copy.key, JSON.stringify({ scope, path: copy.path, text: copy.text, at: Date.now() }))
          copy.stored = true
        } catch { /* no room: what was copied before stays */ }
      }
    },
    /** `work` saves the file's typing `text`: its copy goes once that lands,
     * unless there is newer typing by then. */
    saving(path, text, work) {
      const copy = held.get(path)
      if (!copy) return
      take(copy.key)
      void work.then(() => { if (copy.text === text) remove(copy) }, () => {}).then(() => letGo(copy.key))
    },
    /** The typing of a file (or `text` of it), or of a folder's files, is
     * saved elsewhere or discarded. */
    drop(path, text = null) {
      for (const copy of [...held.values()]) {
        if (isAtOrUnder(copy.path, path) && (text === null || copy.text === text)) remove(copy)
      }
    },
    /** The editor no longer has a file's typing: the copy is offered. */
    release(path) {
      copies.flush()
      if (held.has(path)) release(held.get(path))
    },
    /** The typing goes on under another name. It keeps its key, so a copy
     * the browser has no room to write again stays as it was. */
    moved(from, to) {
      for (const copy of [...held.values()]) {
        if (!isAtOrUnder(copy.path, from)) continue
        held.delete(copy.path)
        copy.path = movedPath(copy.path, from, to)
        copy.stored = false
        held.set(copy.path, copy)
      }
      copies.flush()
    },
    /** The editor goes: what it could not save is offered from then on. */
    close() {
      copies.flush()
      for (const copy of [...held.values()]) release(copy)
    },
  }
  return copies
}

/** What earlier editors of a file source left unsaved, newest first: { key, path, text, at }. */
export function leftTyping(scope) {
  const left = []
  try {
    const store = storage()
    for (let index = 0; index < (store?.length ?? 0); index += 1) {
      const key = store.key(index)
      if (!key?.startsWith(PREFIX) || inUse.has(key)) continue
      try {
        const copy = JSON.parse(store.getItem(key))
        if (copy.scope === scope && typeof copy.path === 'string' && typeof copy.text === 'string') left.push({ ...copy, key })
      } catch { /* unreadable */ }
    }
  } catch { /* storage unavailable */ }
  return left.sort((a, b) => b.at - a.at)
}

/** Discarded, kept as a new file, or already in its file: this copy goes,
 * unless another tab has typed on in it since. */
export function forgetLeftTyping({ key, text }) {
  try {
    const store = storage()
    if (JSON.parse(store.getItem(key)).text === text) store.removeItem(key)
  } catch { /* gone already */ }
  changed()
}

/** Calls `listener` when what is left may have changed, here or in another tab. */
export function onLeftTyping(listener) {
  const heard = event => { if (event.key === null || event.key.startsWith(PREFIX)) listener() }
  listeners.add(listener)
  window.addEventListener('storage', heard)
  return () => { listeners.delete(listener); window.removeEventListener('storage', heard) }
}
