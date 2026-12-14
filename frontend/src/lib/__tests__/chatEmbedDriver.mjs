// Drive the real embedded-chat frame (ChatEmbed.jsx) the way its parent page
// does, without a DOM: a fake window carries the parent's postMessages, a fake
// document holds the frame's stylesheets, and the server's session exchange
// answers at once. ChatView is a stand-in, so a test reads the props the
// frame gives it. Load ChatEmbed with `shimHooksFor(CHAT_EMBED_SHIM)`.
import { HOOK_SHIM, elementsOf, flush } from './componentHooksHarness.mjs'

export const CHAT_EMBED_SHIM = {
  '/components/ChatEmbed/ChatEmbed.jsx': {
    '../ChatView/ChatView.jsx': 'export default function ChatView() { return null }',
    '../ErrorBoundary/ErrorBoundary.jsx': 'export default function ErrorBoundary() { return null }',
    '../../api/client.js': `export const apiUrl = path => path
      export function setEphemeralAuthSession() {}
      export function clearEphemeralAuthSession() {}
      export function setRemoteChatApiRoot() {}`,
    '../../lib/themeService.js': 'export function applyThemeToDom() {}',
    '../../lib/frameShellShortcuts.js': 'export function installFrameShellShortcuts() { return () => {} }',
  },
}

export function mediaRule(mediaText, cssRules = undefined) {
  return { media: { mediaText }, cssRules }
}

// A document with stylesheets, <html>'s classes and attributes, and listeners.
export function fakeDocument(sheets = [], classes = []) {
  const attrs = new Map()
  const classSet = new Set(classes)
  const listeners = []
  return {
    styleSheets: sheets,
    head: {},
    listeners,
    getElementById: () => null,
    documentElement: {
      classList: {
        contains: cls => classSet.has(cls),
        add: cls => classSet.add(cls),
        remove: cls => classSet.delete(cls),
      },
      setAttribute: (name, value) => attrs.set(name, value),
      getAttribute: name => (attrs.has(name) ? attrs.get(name) : null),
      removeAttribute: name => attrs.delete(name),
    },
    addEventListener: (type, fn) => listeners.push([type, fn]),
    removeEventListener: (type, fn) => {
      const at = listeners.findIndex(([t, f]) => t === type && f === fn)
      if (at >= 0) listeners.splice(at, 1)
    },
  }
}

export async function chatEmbedDriver(vite) {
  const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
  const { default: ChatEmbed } = await vite.ssrLoadModule('/src/components/ChatEmbed/ChatEmbed.jsx')
  const { INIT } = await vite.ssrLoadModule('/src/lib/chatEmbed.js')

  // Open the frame for `instanceId` and deliver the page's INIT (with its
  // `desktop` decision when given). close() unmounts it and restores globals.
  return async function openChatEmbed({ instanceId, desktop, sheets = [] }) {
    const listeners = new Set()
    const parent = { posted: [], postMessage(data) { this.posted.push(data) } }
    const win = {
      parent,
      location: { origin: 'https://owner.test' },
      addEventListener: (type, fn) => { if (type === 'message') listeners.add(fn) },
      removeEventListener: (type, fn) => { if (type === 'message') listeners.delete(fn) },
    }
    const doc = fakeDocument(sheets)
    const saved = { window: globalThis.window, document: globalThis.document, fetch: globalThis.fetch }
    globalThis.window = win
    globalThis.document = doc
    globalThis.fetch = async () => ({
      ok: true,
      json: async () => ({ chat_id: 'chat-1', instance_id: instanceId, role: 'participant', operations: ['chat:send'] }),
    })
    const deliver = data => { for (const fn of [...listeners]) fn({ origin: 'null', source: parent, data }) }

    const view = renderHook(() => ChatEmbed())
    const init = {
      type: INIT,
      instanceId,
      chatId: 'chat-1',
      authorizationId: 'authorization-1',
      bootstrapCapability: 'c'.repeat(40),
    }
    if (desktop !== undefined) init.desktop = desktop
    deliver(init)
    await flush()
    await flush()

    return {
      doc,
      deliver,
      elements: () => elementsOf(view.result.current),
      chatView: () => elementsOf(view.result.current).find(element => element.type?.name === 'ChatView'),
      close() {
        view.unmount()
        for (const [name, value] of Object.entries(saved)) {
          if (value === undefined) delete globalThis[name]
          else globalThis[name] = value
        }
      },
    }
  }
}
