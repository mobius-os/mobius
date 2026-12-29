import { workspaceFileLink } from './workspaceFile.js'
import { isShellLinkId } from './notificationTarget.js'
import { isSharedBrowserRoute } from './sharedBrowserWorkspace.js'
import { settingsSectionOrNull } from './settingsSections.js'
import { localStore, sessionStore } from './workspaceStorage.js'

const ACTIVE_CHAT_KEY = 'moebius_active_chat'
const ACTIVE_VIEW_KEY = 'moebius_active_view'
const ACTIVE_APP_KEY = 'moebius_active_app'
const RETURN_VIEW_KEY = 'mobius:return-view'
const RETURN_SETTINGS_PAGE_KEY = 'mobius:return-settings-page'

export function readStoredChatId(storage = localStore()) {
  try {
    const chatId = storage?.getItem(ACTIVE_CHAT_KEY) ?? null
    return isShellLinkId(chatId) ? chatId : null
  } catch { return null }
}

export function readRestoredCanvas(storage = localStore()) {
  try {
    const view = storage?.getItem(ACTIVE_VIEW_KEY)
    const app = storage?.getItem(ACTIVE_APP_KEY)
    if (view !== 'canvas' || !app) return null
    const appId = Number.parseInt(app, 10)
    return Number.isFinite(appId) ? { view: 'canvas', appId } : null
  } catch { return null }
}

const PAGE_LIVE_KEY = 'mobius:page-live'

/**
 * Whether this tab's previous page died while on screen, and arm the same
 * check for this page. A page that ends normally (reload, navigation, going to
 * the background) clears the mark on pagehide/hidden/freeze; a page the browser
 * kills (iOS Safari's out-of-memory crash, which then reloads the tab) leaves it,
 * and sessionStorage survives into the reload.
 */
export function previousPageDied(
  session = sessionStore(), win = globalThis.window, doc = globalThis.document,
) {
  let died = false
  try { died = session?.getItem(PAGE_LIVE_KEY) === '1' } catch { /* storage disabled */ }
  const mark = (live) => {
    try {
      if (live) session?.setItem(PAGE_LIVE_KEY, '1')
      else session?.removeItem(PAGE_LIVE_KEY)
    } catch { /* storage disabled: no crash detection */ }
  }
  mark(doc?.visibilityState !== 'hidden')
  win?.addEventListener?.('pagehide', () => mark(false))
  win?.addEventListener?.('pageshow', () => mark(true))
  doc?.addEventListener?.('freeze', () => mark(false))
  doc?.addEventListener?.('visibilitychange', () => mark(doc.visibilityState !== 'hidden'))
  return died
}

// Keep this tab's reload destination current: while Settings is showing, a
// reload of the same tab returns to it, on the same page. Session-scoped on
// purpose, so a cold relaunch still opens on the chat rather than resurrecting
// Settings. Navigation owns the view; SettingsView owns its page.
export function rememberReturnView(activeView, storage = sessionStore()) {
  try {
    if (activeView === 'settings') {
      storage?.setItem(RETURN_VIEW_KEY, 'settings')
    } else {
      storage?.removeItem(RETURN_VIEW_KEY)
      storage?.removeItem(RETURN_SETTINGS_PAGE_KEY)
    }
  } catch { /* storage disabled: a reload lands on the chat */ }
}

export function rememberSettingsPage(page, storage = sessionStore()) {
  try {
    if (typeof page === 'string' && page) storage?.setItem(RETURN_SETTINGS_PAGE_KEY, page)
    else storage?.removeItem(RETURN_SETTINGS_PAGE_KEY)
  } catch { /* storage disabled: a reload lands on the Settings overview */ }
}

export function consumeReturnView(storage = sessionStore()) {
  try {
    const view = storage?.getItem(RETURN_VIEW_KEY)
    const page = storage?.getItem(RETURN_SETTINGS_PAGE_KEY)
    storage?.removeItem(RETURN_VIEW_KEY)
    storage?.removeItem(RETURN_SETTINGS_PAGE_KEY)
    if (view !== 'settings') return null
    return page ? { view: 'settings', page } : { view: 'settings' }
  } catch { return null }
}

export function parseShellDeepLink(location = globalThis.location) {
  const path = location?.pathname || ''
  if (/^\/shell\/?$/.test(path) || isSharedBrowserRoute(path)) {
    try {
      const params = new URLSearchParams(location?.search || '')
      if (!isSharedBrowserRoute(path)) {
        const filePath = workspaceFileLink({ pathname: path, searchParams: params })
        if (filePath) return { view: 'file', filePath }
      }
      const app = params.get('app')
      const chat = params.get('chat')
      const project = params.get('project')
      const projects = params.get('projects')
      const result = params.get('result')
      const intent = params.get('intent')
      const focusQuestion = params.get('focus') === 'question'
      if (app) {
        const appId = /^\d+$/.test(app) ? Number.parseInt(app, 10) : null
        return { view: 'canvas', app, appId, intent }
      }
      // A chat id is one path segment; anything else fails closed.
      if (chat && !isShellLinkId(chat)) return null
      if (chat) return { view: 'chat', chatId: chat, intent, focusQuestion,
        ...(focusQuestion && params.get('question') ? { questionId: params.get('question') } : {}) }
      if (project && result && /^[A-Za-z0-9_-]{1,128}$/.test(project)
        && /^[A-Za-z0-9_-]{1,64}$/.test(result)) {
        return { view: 'artifact', projectId: project, artifactId: result }
      }
      if (project) return { view: 'project', projectId: project }
      if (projects === '1') return { view: 'projects' }
      // Home, with the sidebar open on its Shared list (Shell opens it).
      if (params.get('drawer') === 'shared') return { view: 'chat', drawer: 'shared' }
      if (params.has('settings')) {
        const section = settingsSectionOrNull(params.get('settings'))
        return { view: 'settings', ...(section ? { section } : {}) }
      }
    } catch { /* malformed query is an ordinary empty destination */ }
    return null
  }
  // Legacy path-form deep links still arrive on a fresh page load (the
  // screenshot helper's /app/<id>, the AI-provider OAuth return to /settings).
  // Return the same shapes as the /shell/?app= and ?chat= forms above so the
  // ordinary boot and slug resolution run.
  const appMatch = path.match(/^\/app\/([^/]+)\/?$/)
  if (appMatch) {
    const app = appMatch[1]
    const appId = /^\d+$/.test(app) ? Number.parseInt(app, 10) : null
    return { view: 'canvas', app, appId, intent: null }
  }
  const chatMatch = path.match(/^\/chat\/([^/]+)\/?$/)
  if (chatMatch && !isShellLinkId(chatMatch[1])) return null
  if (chatMatch) return { view: 'chat', chatId: chatMatch[1], intent: null, focusQuestion: false }
  if (/^\/settings\/?$/.test(path)) {
    // The OAuth callback needs this one section after a cold navigation. Do
    // not carry arbitrary URL input into SettingsView's focus target.
    const params = new URLSearchParams(location?.search || '')
    const sections = params.getAll('section')
    if (sections.length !== 1 || sections[0] !== 'ai-providers') return { view: 'settings' }
    const returned = ['mobius_enroll_return', 'mobius_enroll_error'].some(key => {
      const values = params.getAll(key)
      return values.length === 1 && values[0] === '1'
    })
    return { view: 'settings', section: 'ai-providers', ...(returned ? { providerReturn: true } : {}) }
  }
  return null
}

export function persistActiveNavigation(
  storage, { activeView, activeChatId, activeAppId },
) {
  try {
    if (activeChatId) storage?.setItem(ACTIVE_CHAT_KEY, activeChatId)
    storage?.setItem(ACTIVE_VIEW_KEY, activeView)
    if (activeView === 'canvas' && activeAppId != null) {
      storage?.setItem(ACTIVE_APP_KEY, String(activeAppId))
    } else if (activeView !== 'canvas') {
      storage?.removeItem(ACTIVE_APP_KEY)
    }
  } catch { /* private mode / disabled storage: navigation remains live */ }
}
