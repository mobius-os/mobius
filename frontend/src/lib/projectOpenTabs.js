/* What a project has open (its tabs, the one in front, the level of Files its
   sidebar shows, and whether a phone's drawer is in front), kept for this
   browser tab so a reload returns there. Session-scoped on purpose, like the
   shell's own return view: a reload (or iOS Safari reloading a page it killed)
   comes back to the same file, while a fresh launch starts clean. The file
   names belong to the session that opened them: signing out, an expired
   session and a guest leaving forget them (clearProjectOpenTabs,
   forgetProjectOpenTabs). */
import { sessionStore } from './workspaceStorage.js'

const KEY_PREFIX = 'mobius:project-open:'
// More than anyone keeps open; a damaged value cannot grow the restore.
const MAX_TABS = 50
const TAB_ID = /^(results$|chat:.|shared:.|artifact:.|file:.)/

export function projectOpenTabsKey(projectId, { member = false } = {}) {
  return `${KEY_PREFIX}${member ? 'member:' : ''}${projectId}`
}

const EMPTY = { tabs: [], activeTab: '', files: null, drawer: false }

/** `{ tabs, activeTab, files, drawer }`, where `files` is null, 'files' or
 *  'changes'. */
export function readProjectOpenTabs(key, storage = sessionStore()) {
  let saved
  try { saved = JSON.parse(storage?.getItem(key) || 'null') } catch { return EMPTY }
  if (!saved || typeof saved !== 'object') return EMPTY
  const tabs = Array.isArray(saved.tabs)
    ? [...new Set(saved.tabs.filter(id => typeof id === 'string' && TAB_ID.test(id)))].slice(0, MAX_TABS)
    : []
  return {
    tabs,
    activeTab: tabs.includes(saved.activeTab) ? saved.activeTab : (tabs[0] || ''),
    files: saved.files === 'files' || saved.files === 'changes' ? saved.files : null,
    drawer: saved.drawer === true,
  }
}

export function rememberProjectOpenTabs(key, { tabs, activeTab, files, drawer = false }, storage = sessionStore()) {
  try {
    if (!tabs.length && !files) storage?.removeItem(key)
    else storage?.setItem(key, JSON.stringify({ tabs, activeTab, files, drawer }))
  } catch { /* storage full or disabled: a reload opens the project fresh */ }
}

/** One project's saved place, when the session that kept it ends. */
export function forgetProjectOpenTabs(key, storage = sessionStore()) {
  try { storage?.removeItem(key) } catch { /* nothing was kept */ }
}

/** Every project's saved place, when the owner's session ends. */
export function clearProjectOpenTabs(storage = sessionStore()) {
  try {
    for (let index = (storage?.length || 0) - 1; index >= 0; index -= 1) {
      const key = storage.key(index)
      if (key?.startsWith(KEY_PREFIX)) storage.removeItem(key)
    }
  } catch { /* nothing was kept */ }
}
