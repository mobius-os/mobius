/* Unsaved text from a project's Settings (its instructions, memory and
   skills), kept in this browser tab's memory by file path. It outlives the
   screen it was typed on: a project the owner steps out of can leave the page
   and come back, and finds its text as it was. A draft goes only when it is
   saved or discarded (editDraft, draftAfterSave), and reloading or closing the
   browser tab asks first while any is left. */
function createDraftStore(onChange) {
  let drafts = {}
  const listeners = new Set()
  function set(next) {
    if (next === drafts) return
    drafts = next
    onChange?.(drafts)
    for (const listener of [...listeners]) listener(drafts)
  }
  return {
    get: () => drafts,
    subscribe(listener) { listeners.add(listener); return () => { listeners.delete(listener) } },
    // One file's draft: a value or an updater, as a state setter takes; null ends it.
    update(path, update) {
      const before = drafts[path] ?? null
      const next = typeof update === 'function' ? update(before) : update
      if (next === before) return
      const copy = { ...drafts }
      if (next == null) delete copy[path]
      else copy[path] = next
      set(copy)
    },
    clear() { if (Object.keys(drafts).length) set({}) },
  }
}

const stores = new Map()
const unsavedProjects = new Set()

function askBeforeUnload(event) {
  event.preventDefault()
  event.returnValue = ''
}

/** The one store for `projectId`, or a store of its own without an id. */
export function projectDraftStore(projectId) {
  if (projectId == null) return createDraftStore()
  const key = String(projectId)
  if (!stores.has(key)) {
    stores.set(key, createDraftStore(drafts => {
      if (Object.keys(drafts).length) unsavedProjects.add(key)
      else unsavedProjects.delete(key)
      if (typeof window === 'undefined') return
      if (unsavedProjects.size) window.addEventListener?.('beforeunload', askBeforeUnload)
      else window.removeEventListener?.('beforeunload', askBeforeUnload)
    }))
  }
  return stores.get(key)
}

/** A deleted project's drafts go with it: nothing is left to save them in. */
export function forgetDrafts(projectId) {
  stores.get(String(projectId))?.clear()
}
