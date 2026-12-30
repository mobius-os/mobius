/* A project's embedded chat is desktop when the window around it is (the
   shell's rule), not when its own frame is 1024px wide: the page sends its
   decision and the frame's 1024px breakpoint follows it. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import {
  DESKTOP_DENSITY,
  DESKTOP_DENSITY_CLASS,
  DESKTOP_DENSITY_FOLLOW_ATTR,
  desktopDensityScale,
} from '../desktopDensity.js'
import { followDesktopBreakpoint } from '../followDesktopBreakpoint.js'
import { makeChat } from '../../../public/mobius-runtime.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { shimHooksFor, flush } from './componentHooksHarness.mjs'
import { CHAT_EMBED_SHIM, chatEmbedDriver, fakeDocument, mediaRule } from './chatEmbedDriver.mjs'

const vite = await createSsrRenderServer({ plugins: [shimHooksFor(CHAT_EMBED_SHIM)] })
const openChatEmbed = await chatEmbedDriver(vite)
const { DESKTOP, PROJECT_CHAT_EMBED_ID, RECEIVED_CHAT_EMBED_ID, isShellChatInstance } = await vite.ssrLoadModule('/src/lib/chatEmbed.js')
after(() => vite.close())

test('the frame’s 1024px rules follow the window’s decision, in place, and go back on stop', () => {
  const minified = mediaRule('(width >= 1024px)')
  const negated = mediaRule('not all and (width >= 1024px)')
  const written = mediaRule('(min-width: 1024px)')
  const nested = mediaRule('(min-width: 1024px)')
  const other = mediaRule('(hover: hover) and (pointer: fine)')
  const doc = fakeDocument([
    { cssRules: [minified, negated, other, { cssRules: [nested] }] },
    { cssRules: [written] },
    { get cssRules() { throw new Error('cross-origin') } },
  ])

  let stop = followDesktopBreakpoint(doc, true)
  assert.equal(minified.media.mediaText, '(min-width: 0px)')
  assert.equal(negated.media.mediaText, 'not all and (min-width: 0px)')
  assert.equal(written.media.mediaText, '(min-width: 0px)')
  assert.equal(nested.media.mediaText, '(min-width: 0px)')
  assert.equal(other.media.mediaText, '(hover: hover) and (pointer: fine)')
  assert.equal(doc.documentElement.getAttribute(DESKTOP_DENSITY_FOLLOW_ATTR), 'on')
  stop()

  assert.equal(minified.media.mediaText, '(width >= 1024px)')
  assert.equal(negated.media.mediaText, 'not all and (width >= 1024px)')
  assert.equal(written.media.mediaText, '(min-width: 1024px)')
  assert.equal(doc.documentElement.getAttribute(DESKTOP_DENSITY_FOLLOW_ATTR), null)
  assert.equal(doc.listeners.length, 0)

  stop = followDesktopBreakpoint(doc, false)
  assert.equal(minified.media.mediaText, '(min-width: 1000000px)')
  assert.equal(doc.documentElement.getAttribute(DESKTOP_DENSITY_FOLLOW_ATTR), 'off')
  // A stylesheet that loads later is brought in line too.
  const late = mediaRule('(width >= 1024px)')
  doc.styleSheets.push({ cssRules: [late] })
  const [, onLoad] = doc.listeners.find(([type]) => type === 'load')
  onLoad({ target: { nodeName: 'LINK' } })
  assert.equal(late.media.mediaText, '(min-width: 1000000px)')
  stop()
  assert.equal(late.media.mediaText, '(width >= 1024px)')
})

test('dpx() reads the followed decision rather than the frame’s own width', () => {
  const doc = fakeDocument([], [DESKTOP_DENSITY_CLASS])
  const win = { document: doc, matchMedia: () => ({ matches: false }) }
  assert.equal(desktopDensityScale(win), 1)
  doc.documentElement.setAttribute(DESKTOP_DENSITY_FOLLOW_ATTR, 'on')
  assert.equal(desktopDensityScale(win), DESKTOP_DENSITY)
  doc.documentElement.setAttribute(DESKTOP_DENSITY_FOLLOW_ATTR, 'off')
  assert.equal(desktopDensityScale({ ...win, matchMedia: () => ({ matches: true }) }), 1)
})

// The page side, as served (public/mobius-runtime.js): mount a chat for
// `appId` in a fake window whose width the test controls.
async function mountRuntimeChat(appId, { wide }) {
  const desktopMedia = {
    matches: wide,
    listeners: new Set(),
    addEventListener(type, fn) { if (type === 'change') this.listeners.add(fn) },
    removeEventListener(type, fn) { if (type === 'change') this.listeners.delete(fn) },
  }
  const asked = []
  const messageListeners = new Set()
  const frameWindow = { posted: [], postMessage(data) { this.posted.push(data) } }
  const saved = { window: globalThis.window, document: globalThis.document, fetch: globalThis.fetch }
  globalThis.window = {
    location: { origin: 'https://app.test' },
    matchMedia(query) {
      asked.push(query)
      return query === '(min-width: 1024px)' ? desktopMedia : { matches: false }
    },
    addEventListener: (type, fn) => { if (type === 'message') messageListeners.add(fn) },
    removeEventListener: (type, fn) => { if (type === 'message') messageListeners.delete(fn) },
  }
  globalThis.document = {
    createElement: () => ({
      style: {},
      contentWindow: frameWindow,
      setAttribute() {},
      addEventListener() {},
      removeEventListener() {},
    }),
  }
  globalThis.fetch = async () => new Response(JSON.stringify({ capability: 'one-use-grant' }), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  })
  const restore = () => {
    for (const [name, value] of Object.entries(saved)) {
      if (value === undefined) delete globalThis[name]
      else globalThis[name] = value
    }
  }
  try {
    const chat = makeChat({ appId, getToken: async () => 'app-token', storage: null })
    const handle = await chat({ mount: { appendChild() {} }, chatId: 'chat-1' })
    // The frame's document says its receiver is live; the page sends INIT.
    for (const fn of [...messageListeners]) {
      fn({ origin: 'null', source: frameWindow, data: { type: 'moebius:chat-embed:bootstrap-ready' } })
    }
    for (let i = 0; i < 5; i += 1) await flush()
    return {
      handle,
      asked,
      desktopMedia,
      posted: frameWindow.posted,
      close() { handle.destroy(); restore() },
    }
  } catch (error) {
    restore()
    throw error
  }
}

test('a chat shared with the owner is told the window’s decision too', async () => {
  const received = await mountRuntimeChat(RECEIVED_CHAT_EMBED_ID, { wide: true })
  try {
    assert.equal(received.posted[0].desktop, true)
    // The frame reads the same id from its own copy of the rule.
    assert.equal(isShellChatInstance(received.handle.instanceId), true)
    assert.equal(isShellChatInstance('chat-guest:1:1700000000000'), false)
  } finally { received.close() }
})

test('an app’s chat is never told the window’s decision; a project’s is told it, and keeps hearing it', async () => {
  const project = await mountRuntimeChat(PROJECT_CHAT_EMBED_ID, { wide: true })
  try {
    const [init] = project.posted
    assert.equal(init.type, 'moebius:chat-embed:init')
    assert.equal(init.desktop, true)
    // The window narrows: the frame hears it, for its own instance.
    project.desktopMedia.matches = false
    for (const fn of [...project.desktopMedia.listeners]) fn()
    assert.deepEqual(project.posted.at(-1), {
      type: DESKTOP,
      instanceId: project.handle.instanceId,
      desktop: false,
    })
  } finally {
    project.close()
  }
  // Closing the chat stops listening to the window.
  assert.equal(project.desktopMedia.listeners.size, 0)

  const app = await mountRuntimeChat(42, { wide: true })
  try {
    const [init] = app.posted
    assert.equal(init.type, 'moebius:chat-embed:init')
    assert.equal('desktop' in init, false)
    assert.equal(app.asked.includes('(min-width: 1024px)'), false)
    assert.equal(app.desktopMedia.listeners.size, 0)
  } finally {
    app.close()
  }
})

test('a project’s frame follows the page’s decision, not its own width; an app’s frame keeps its own', async () => {
  const instanceId = `${PROJECT_CHAT_EMBED_ID}:3:1700000000000`
  const rule = mediaRule('(width >= 1024px)')
  const frame = await openChatEmbed({ instanceId, desktop: true, sheets: [{ cssRules: [rule] }] })
  try {
    assert.equal(rule.media.mediaText, '(min-width: 0px)')
    assert.equal(frame.doc.documentElement.getAttribute(DESKTOP_DENSITY_FOLLOW_ATTR), 'on')
    // A later decision for this frame moves the breakpoint with it.
    frame.deliver({ type: DESKTOP, instanceId, desktop: false })
    assert.equal(rule.media.mediaText, '(min-width: 1000000px)')
    assert.equal(frame.doc.documentElement.getAttribute(DESKTOP_DENSITY_FOLLOW_ATTR), 'off')
    // One for another frame, or without a decision, changes nothing.
    frame.deliver({ type: DESKTOP, instanceId: `${PROJECT_CHAT_EMBED_ID}:4:1700000000000`, desktop: true })
    frame.deliver({ type: DESKTOP, instanceId, desktop: 'yes' })
    assert.equal(rule.media.mediaText, '(min-width: 1000000px)')
  } finally {
    frame.close()
  }
  // Unmounting puts the frame's own rules back.
  assert.equal(rule.media.mediaText, '(width >= 1024px)')

  const appRule = mediaRule('(width >= 1024px)')
  const app = await openChatEmbed({
    instanceId: '42:3:1700000000000', desktop: true, sheets: [{ cssRules: [appRule] }],
  })
  try {
    app.deliver({ type: DESKTOP, instanceId: '42:3:1700000000000', desktop: true })
    assert.equal(appRule.media.mediaText, '(width >= 1024px)')
    assert.equal(app.doc.documentElement.getAttribute(DESKTOP_DENSITY_FOLLOW_ATTR), null)
  } finally {
    app.close()
  }
})
