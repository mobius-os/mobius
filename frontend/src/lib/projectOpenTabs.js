/* What a project has open (its tabs, the one in front, the level of Files its
   sidebar shows, and whether a phone's drawer is in front), kept for this
   browser tab so a reload returns there. Session-scoped on purpose, like the
   shell's own return view: a reload (or iOS Safari reloading a page it killed)
   comes back to the same file, while a fresh launch starts clean. The new chats
   among them that are not finished (useProjectNewChats) are kept too, with the
   message waiting to be sent in each. The file
   names belong to the session that opened them: signing out, an expired
   session and a guest leaving forget them (clearProjectOpenTabs,
   forgetProjectOpenTabs). */
import { sessionStore } from './workspaceStorage.js'

const KEY_PREFIX = 'mobius:project-open:'
// More than anyone keeps open; a damaged value cannot grow the restore.
const MAX_TABS = 50
const TAB_ID = /^(results$|settings$|chat:.|shared:.|artifact:.|file:.|version:.)/

export function projectOpenTabsKey(projectId, { member = false } = {}) {
  return `${KEY_PREFIX}${member ? 'member:' : ''}${projectId}`
}

const EMPTY = { tabs: [], activeTab: '', files: null, drawer: false, newChats: [] }

/** `{ tabs, activeTab, files, drawer, newChats }`, where `files` is null,
 *  'files' or 'changes'. */
export function readProjectOpenTabs(key, storage = sessionStore()) {
  let saved
  try { saved = JSON.parse(storage?.getItem(key) || 'null') } catch { return EMPTY }
  if (!saved || typeof saved !== 'object') return EMPTY
  const valid = Array.isArray(saved.tabs)
    ? [...new Set(saved.tabs.filter(id => typeof id === 'string' && TAB_ID.test(id)))]
    : []
  // The item in front stays within the bound, in its place after the others.
  const active = valid.includes(saved.activeTab) ? saved.activeTab : ''
  const tabs = valid.indexOf(active) >= MAX_TABS
    ? [...valid.slice(0, MAX_TABS - 1), active]
    : valid.slice(0, MAX_TABS)
  return {
    tabs,
    activeTab: active || tabs[0] || '',
    files: saved.files === 'files' || saved.files === 'changes' ? saved.files : null,
    drawer: saved.drawer === true,
    newChats: Array.isArray(saved.newChats) ? saved.newChats.filter(chat => tabs.includes(`chat:${chat?.chatId}`)).map(savedNewChat) : [],
  }
}

function savedNewChat({ chatId, options, text, materialized }) {
  return {
    chatId,
    options: typeof options?.title === 'string' ? { title: options.title } : {},
    text: typeof text === 'string' ? text : null,
    materialized: materialized === true,
  }
}

/** Whether a saved place holds anything to return to. A phone's drawer in
 *  front with nothing open counts: a reload shows that drawer again. A place
 *  that came back means the project was already opened in this browser tab,
 *  so it does not start a new chat. */
export function hasProjectPlace({ tabs, files, drawer }) {
  return tabs.length > 0 || !!files || drawer === true
}

/** Which open items stay loaded with `activeTab` in front, oldest first. A
 *  computer keeps what was shown until its tab closes. A phone has no tabs to
 *  close: a website put behind another item would run on with nothing to stop
 *  it, so an artifact is loaded only in front, and one chat waits behind. */
export function loadedTabs(shown, activeTab, phone) {
  const others = shown.filter(id => id !== activeTab)
  const isChat = id => id.startsWith('chat:') || id.startsWith('shared:')
  const waiting = isChat(activeTab) ? undefined : others.findLast(isChat)
  const kept = phone ? others.filter(id => id === waiting || !(isChat(id) || id.startsWith('artifact:'))) : others
  return activeTab ? [...kept, activeTab] : kept
}

export function rememberProjectOpenTabs(key, { tabs, activeTab, files, drawer = false, newChats = [] }, storage = sessionStore()) {
  try {
    if (!hasProjectPlace({ tabs, files, drawer })) storage?.removeItem(key)
    else storage?.setItem(key, JSON.stringify({ tabs, activeTab, files, drawer, newChats: newChats.map(savedNewChat) }))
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

/** The shell's tab request once a project reports `handled` shown: gone
 *  when it is that very request (by key), so it is met once and a reopen
 *  returns to the saved place; a newer request stays. */
export function settleTabRequest(current, handled) {
  return current && handled && current.key === handled.key ? null : current
}
