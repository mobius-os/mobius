import { isShellLinkId } from './notificationTarget.js'

const REQUEST_TYPES = new Set([
  'moebius:new-chat',
  'moebius:open-chat',
  'moebius:open-existing-chat',
  'moebius:open-app',
  'moebius:open-settings',
  'moebius:projects',
  'moebius:chat-control',
])

/**
 * Narrow the frame's navigation request wire format before it leaves the
 * exact-window-attributed AppCanvas boundary. Hosts receive one small, stable
 * contract rather than the frame's arbitrary postMessage object.
 *
 * A new-chat request only ever stages an editable draft. The owner's composer
 * Send is the trusted action bound to that exact text: a submitted first
 * message runs with the owner's full authority (including connected services
 * an app's own chats never receive), and no browser signal proves the owner
 * approved app-chosen text. Apps that need one-click work use
 * `mobius.chat.start`, which creates an app-attributed chat instead.
 * An open-chat draft is likewise only added after the owner's unsent text.
 */
export function appHostRequest(message) {
  if (!message || !REQUEST_TYPES.has(message.type)) return null
  if (message.type === 'moebius:new-chat') {
    return {
      type: message.type,
      draft: typeof message.draft === 'string' ? message.draft : '',
    }
  }
  if (message.type === 'moebius:open-chat' || message.type === 'moebius:open-existing-chat') {
    // An app chooses this id; only a one-segment chat id may reach the shell.
    if (!isShellLinkId(message.chatId)) return null
    // A distinct wire type, so an older host ignores it instead of falling
    // back to a new chat. Hosts see one open-chat request with a strict flag.
    const strict = message.type === 'moebius:open-existing-chat'
    if (strict && (typeof message.requestId !== 'string'
        || !/^open-chat:[a-z0-9]+:[a-z0-9]+$/i.test(message.requestId))) return null
    const draft = typeof message.draft === 'string' ? message.draft : ''
    const view = message.view === 'changes' ? 'changes' : null
    // `preview: true` asks for the read-only preview beside the app instead of
    // the full chat. It is an option rather than a request type so an older
    // host that drops it still opens the full chat. A draft or the Changes view
    // needs the full chat, so either one wins over a preview.
    const preview = message.preview === true && !draft && !view
    return {
      type: 'moebius:open-chat',
      chatId: message.chatId,
      ...(strict ? { requireExisting: true, requestId: message.requestId } : {}),
      ...(view ? { view } : {}),
      ...(preview ? { preview: true } : {}),
      draft,
    }
  }
  if (message.type === 'moebius:open-app') {
    if (!['string', 'number'].includes(typeof message.appId)) return null
    return {
      type: message.type,
      appId: message.appId,
      intent: typeof message.intent === 'string' ? message.intent : '',
    }
  }
  if (message.type === 'moebius:projects') {
    const actions = new Set(['templates', 'list', 'create', 'open', 'browse', 'import-sources', 'import-source'])
    if (
      typeof message.requestId !== 'string'
      || !/^projects:[a-z0-9]+:[a-z0-9]+$/i.test(message.requestId)
      || !actions.has(message.action)
    ) return null
    return {
      type: message.type,
      requestId: message.requestId,
      action: message.action,
      ...(message.action === 'import-source' ? { sourceId: typeof message.sourceId === 'string' ? message.sourceId.slice(0, 128) : '' } : {}),
      projectId: typeof message.projectId === 'string' ? message.projectId.slice(0, 128) : '',
      templateId: typeof message.templateId === 'string' ? message.templateId.slice(0, 128) : '',
      name: typeof message.name === 'string' ? message.name.trim().slice(0, 256) : '',
    }
  }
  if (message.type === 'moebius:chat-control') {
    const actions = new Set(['status', 'stop'])
    if (
      typeof message.requestId !== 'string'
      || !/^chat-control:[a-z0-9]+:[a-z0-9]+$/i.test(message.requestId)
      || !actions.has(message.action)
      || typeof message.chatId !== 'string'
      || !message.chatId.trim()
    ) return null
    return {
      type: message.type,
      requestId: message.requestId,
      action: message.action,
      chatId: message.chatId.trim().slice(0, 128),
    }
  }
  return {
    type: message.type,
    section: typeof message.section === 'string' ? message.section : '',
  }
}
