/* What a project has open (its tabs, the one in front, and the level of Files
   its sidebar shows), kept for this browser tab so a reload returns there.
   Session-scoped on purpose, like the shell's own return view: a reload (or
   iOS Safari reloading a page it killed) comes back to the same file, while a
   fresh launch starts clean. */
import { sessionStore } from './workspaceStorage.js'

const KEY_PREFIX = 'mobius:project-open:'
// More than anyone keeps open; a damaged value cannot grow the restore.
const MAX_TABS = 50
const TAB_ID = /^(results$|chat:.|shared:.|artifact:.|file:.)/

export function projectOpenTabsKey(projectId, { member = false } = {}) {
  return `${KEY_PREFIX}${member ? 'member:' : ''}${projectId}`
}

const EMPTY = { tabs: [], activeTab: '', files: null }

/** `{ tabs, activeTab, files }`, where `files` is null, 'files' or 'changes'. */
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
  }
}

export function rememberProjectOpenTabs(key, { tabs, activeTab, files }, storage = sessionStore()) {
  try {
    if (!tabs.length && !files) storage?.removeItem(key)
    else storage?.setItem(key, JSON.stringify({ tabs, activeTab, files }))
  } catch { /* storage full or disabled: a reload opens the project fresh */ }
}
