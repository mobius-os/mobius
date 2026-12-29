// Shared whitelist parser for notification `target` deep-links.
//
// TRUST BOUNDARY: notification rows are writable by app-scoped tokens
// (POST /api/notifications/send), and the backend does not validate `target`,
// so every consumer must treat it as hostile input. This parser is consumed by
// BOTH the NotificationsView row click and shellLaunchTargets' installed-app /
// worker-message delivery, so they cannot drift; the push worker keeps its own
// `_safeTarget` copy (public/sw-push.js is served unbundled and cannot import
// this) with the same posture. Never navigate a raw target.
//
// Posture mirrors sw-push.js::_safeTarget: same-origin only for absolute URLs,
// known in-scope forms only, conservative id charsets, and FAIL CLOSED — any
// unrecognized or malformed target parses to null (a no-op for the caller),
// never to a best-effort navigation.
//
// Accepted forms (the shapes locked by backend/tests/test_notification_target.py
// and used by the bounded preview):
//   /shell/?app=<id-or-slug>[&intent=...]  → { view: 'canvas', app, intent }
//   /shell/?chat=<id>[&focus=question]      → { view: 'chat', chatId, focusQuestion }
//   /shell/?settings[=<section>]            → { view: 'settings', section }
//   /shell/?project=<id>                    → { view: 'project', projectId }
//   /shell/?projects=1                      → { view: 'projects' }
//   /shell/?drawer=shared                   → { view: 'shared-chats' }
//
// A settings target only navigates. Its section is narrowed to the known ids
// (settingsSections.js); an unknown one opens Settings with no focus, so a
// link minted before a section was renamed still lands somewhere sensible.
//
// `app` is returned as the RAW accepted string (id or slug) because the shell
// resolves slugs via openAppWithIntent, exactly like the cold deepLink parser.

import { settingsSectionOrNull } from './settingsSections.js'

const ID_RE = /^[A-Za-z0-9_-]+$/

/** Whether a link-supplied chat/app id is one safe path segment. Every shell
 * link entry point (notification, cold deep link, in-chat link, restore)
 * shares this so none can carry `../` into /api/chats/<id>. */
export function isShellLinkId(value) {
  return typeof value === 'string' && ID_RE.test(value)
}
// Ids plus the ':' and '.' that namespace an intent's target (see sw.js).
const INTENT_RE = /^[A-Za-z0-9_.:-]{1,128}$/

export function parseNotificationTarget(target) {
  if (typeof target !== 'string' || !target) return null
  let path = target
  let search = ''
  try {
    if (/^https?:\/\//i.test(target)) {
      const origin = globalThis.location?.origin
      const u = new URL(target)
      // Unknown own-origin (non-browser context) fails closed too.
      if (!origin || u.origin !== origin) return null
      path = u.pathname
      search = u.search
    } else {
      const q = target.indexOf('?')
      if (q !== -1) {
        path = target.slice(0, q)
        search = target.slice(q)
      }
    }
  } catch {
    return null
  }

  if (/^\/shell\/?$/.test(path)) {
    let params
    try {
      params = new URLSearchParams(search)
    } catch {
      return null
    }
    const app = params.get('app')
    const chat = params.get('chat')
    if (app && ID_RE.test(app)) {
      const intent = params.get('intent')
      return {
        view: 'canvas',
        app,
        intent: (intent && INTENT_RE.test(intent)) ? intent : null,
      }
    }
    if (chat && ID_RE.test(chat)) {
      return { view: 'chat', chatId: chat, focusQuestion: params.get('focus') === 'question',
        ...(params.get('focus') === 'question' && params.get('question') ? { questionId: params.get('question') } : {}) }
    }
    if (!app && !chat && params.has('settings')) {
      return { view: 'settings', section: settingsSectionOrNull(params.get('settings')) }
    }
    // One the shell doesn't list opens the Projects list instead.
    const project = params.get('project')
    if (project && ID_RE.test(project)) return { view: 'project', projectId: project }
    if (params.get('projects') === '1') return { view: 'projects' }
    // The sidebar's Shared list, where invitations to other people's chats wait.
    if (params.get('drawer') === 'shared') return { view: 'shared-chats' }
    return null
  }

  return null
}
