/**
 * Unit tests for the PURE read-your-writes / LWW logic in the mini-app
 * runtime (frontend/public/mobius-runtime.js → overlayPending).
 *
 * Run with:
 *   cd frontend && node --test src/lib/__tests__/mobiusRuntime.test.js
 *
 * The rest of the runtime (IndexedDB outbox + cache store + subscribe) needs a
 * browser and is covered by the persistent-profile Playwright e2e. overlayPending
 * is the single source of truth for "what value should the caller see right now"
 * given the pending outbox + the server/cache fallback — so it gets a focused,
 * deterministic test here, the same way appToken.js extracts its decision logic.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { IDBFactory } from 'fake-indexeddb'
import {
  appChatMetadataBody,
  makeChat,
  makeCapabilities,
  makeNav,
  makeProjects,
  makeSignal,
  overlayPending,
  sanitizeEmbedGuidance,
} from '../../../public/mobius-runtime.js'

const SERVER = { value: 5 }       // a fallback (server/cache mirror) value
const QUEUED = { value: 9 }

const put = (path, data) => ({ method: 'PUT', path, data })
const del = (path) => ({ method: 'DELETE', path })

test('runtime normalizes app guidance at the same boundary used by setGuidance', () => {
  assert.equal(sanitizeEmbedGuidance('  Edit the selected file.  '), 'Edit the selected file.')
  assert.equal(sanitizeEmbedGuidance('   '), null)
  assert.equal(sanitizeEmbedGuidance(42), null)
  assert.equal(sanitizeEmbedGuidance('x'.repeat(500)).length, 300)
})

test('a probed reachability verdict outranks later raw browser events', async (t) => {
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, 'window')
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, 'document')
  const originalIndexedDb = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB')
  const handlers = {}

  const restore = (name, descriptor) => {
    if (descriptor) Object.defineProperty(globalThis, name, descriptor)
    else delete globalThis[name]
  }
  t.after(() => {
    restore('navigator', originalNavigator)
    restore('window', originalWindow)
    restore('document', originalDocument)
    restore('indexedDB', originalIndexedDb)
  })

  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: { onLine: true },
  })
  Object.defineProperty(globalThis, 'window', {
    configurable: true,
    value: {
      location: { origin: 'https://mobius.test' },
      addEventListener(type, callback) {
        handlers[type] = [...(handlers[type] || []), callback]
      },
      removeEventListener() {},
    },
  })
  Object.defineProperty(globalThis, 'document', {
    configurable: true,
    value: {
      visibilityState: 'visible',
      addEventListener() {},
      removeEventListener() {},
    },
  })
  Object.defineProperty(globalThis, 'indexedDB', {
    configurable: true,
    value: new IDBFactory(),
  })

  const runtime = await import(
    `../../../public/mobius-runtime.js?reachability=${Date.now()}`
  )
  const api = runtime.init({ appId: 999, getToken: async () => null })
  const emit = (type, event = {}) => {
    for (const callback of handlers[type] || []) callback(event)
  }

  assert.equal(api.online, true)
  emit('message', {
    origin: window.location.origin,
    data: { type: 'moebius:online-status', online: false },
  })
  assert.equal(api.online, false)
  emit('online')
  assert.equal(api.online, false)

  emit('message', {
    origin: window.location.origin,
    data: { type: 'moebius:online-status', online: true },
  })
  assert.equal(api.online, true)
  emit('offline')
  assert.equal(api.online, true)
  await api.storage.pendingCount()
  await api.storage._drain()
  api.storage._destroy()
  await new Promise(resolve => setTimeout(resolve, 0))
})

test('init seeds the frame verdict its host kept before the runtime listened', async (t) => {
  const names = ['navigator', 'window', 'document', 'indexedDB']
  const originals = names.map(name => Object.getOwnPropertyDescriptor(globalThis, name))
  t.after(() => names.forEach((name, i) => {
    if (originals[i]) Object.defineProperty(globalThis, name, originals[i])
    else delete globalThis[name]
  }))
  const messageHandlers = []
  const shellWindow = {}
  const define = (name, value) => Object.defineProperty(globalThis, name, {
    configurable: true, value,
  })
  define('navigator', { onLine: true })
  define('window', {
    location: { origin: 'https://mobius.test' },
    parent: shellWindow,
    addEventListener(type, callback) {
      if (type === 'message') messageHandlers.push(callback)
    },
    removeEventListener() {},
  })
  define('document', {
    hidden: false,
    visibilityState: 'visible',
    addEventListener() {},
    removeEventListener() {},
  })
  define('indexedDB', new IDBFactory())

  const runtime = await import(
    `../../../public/mobius-runtime.js?frame-visibility=${Date.now()}`
  )
  // app-frame.html received AppCanvas's load-time hide before this module ran.
  const api = runtime.init({ appId: 998, getToken: async () => null, frameVisible: false })
  const seen = []
  api.onVisibilityChange(v => seen.push(v))
  assert.equal(api.visible, false)
  for (const callback of messageHandlers) {
    callback({
      source: shellWindow,
      data: { type: 'moebius:frame-visibility', visible: true },
    })
  }
  assert.equal(api.visible, true)
  assert.deepEqual(seen, [false, true])
  await api.storage.pendingCount()
  await api.storage._drain()
  api.storage._destroy()
  await new Promise(resolve => setTimeout(resolve, 0))
})

test('no pending op → fallback stands (the cached/server value)', () => {
  assert.deepEqual(overlayPending([], 'hi.json', SERVER), SERVER)
  assert.deepEqual(overlayPending([put('other.json', QUEUED)], 'hi.json', SERVER), SERVER)
})

test('a pending PUT for the path wins over the fallback (read-your-writes)', () => {
  assert.deepEqual(overlayPending([put('hi.json', QUEUED)], 'hi.json', SERVER), QUEUED)
})

test('a pending DELETE for the path resolves to null', () => {
  assert.equal(overlayPending([del('hi.json')], 'hi.json', SERVER), null)
})

test('the NEWEST queued op for a path wins (FIFO order, last entry)', () => {
  // The outbox coalesces to one op per path, but be robust if several survive:
  // the last (newest by seq) must win — that is LWW.
  const ops = [put('hi.json', { value: 1 }), put('hi.json', { value: 2 }), put('hi.json', QUEUED)]
  assert.deepEqual(overlayPending(ops, 'hi.json', SERVER), QUEUED)
  // A later DELETE supersedes an earlier PUT.
  assert.equal(overlayPending([put('hi.json', QUEUED), del('hi.json')], 'hi.json', SERVER), null)
  // A later PUT supersedes an earlier DELETE (re-created offline).
  assert.deepEqual(overlayPending([del('hi.json'), put('hi.json', QUEUED)], 'hi.json', SERVER), QUEUED)
})

test('fallback null with no pending → null (never-cached / known-absent)', () => {
  assert.equal(overlayPending([], 'hi.json', null), null)
})

test('pending op only affects its own path', () => {
  const ops = [put('a.json', QUEUED), del('b.json')]
  assert.deepEqual(overlayPending(ops, 'a.json', SERVER), QUEUED)
  assert.equal(overlayPending(ops, 'b.json', SERVER), null)
  assert.deepEqual(overlayPending(ops, 'c.json', SERVER), SERVER)
})

test('app chat metadata body preserves explicit clears', () => {
  assert.deepEqual(appChatMetadataBody({
    systemPrompt: '',
    model: null,
    provider: 'codex',
  }), {
    system_prompt: '',
    model: '',
    provider: 'codex',
  })
})

test('app chat metadata body can omit provider for existing-chat updates', () => {
  assert.deepEqual(appChatMetadataBody({
    systemPrompt: 'You are inside Notes.',
    model: '',
    provider: 'codex',
  }, { includeProvider: false }), {
    system_prompt: 'You are inside Notes.',
    model: '',
  })
})

test('app chat metadata body forwards scoped chat fields', () => {
  assert.deepEqual(appChatMetadataBody({
    scope: ' workout-session:session-123 ',
    scopeLabel: ' Workout Jul 11 ',
  }), {
    scope: 'workout-session:session-123',
    scope_label: 'Workout Jul 11',
  })
})

test('app chat metadata body exposes owner visibility only on create', () => {
  assert.deepEqual(appChatMetadataBody({
    ownerVisible: true,
  }, { includeOwnerVisible: true }), {
    owner_visible: true,
  })
  assert.deepEqual(appChatMetadataBody({ ownerVisible: true }), {})
})

test('app chat metadata preserves an explicit effort without inventing a default', () => {
  assert.deepEqual(appChatMetadataBody({ effort: 'high' }), { effort: 'high' })
  assert.deepEqual(appChatMetadataBody({ effort: 'low' }, { includeProvider: false }), { effort: 'low' })
  assert.deepEqual(appChatMetadataBody({ effort: null }), { effort: null })
  assert.equal(Object.hasOwn(appChatMetadataBody({ model: 'chosen-model' }), 'effort'), false)
})

test('chat.start creates one owner-visible app chat and submits its first turn', async () => {
  const previousFetch = globalThis.fetch
  const calls = []
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url, init })
    if (url === '/api/app-chats') {
      return new Response(JSON.stringify({ id: 'chat-started' }), {
        status: 201,
        headers: { 'Content-Type': 'application/json' },
      })
    }
    if (url === '/api/chats/chat-started/messages') {
      return new Response(JSON.stringify({ status: 'started' }), {
        status: 202,
        headers: { 'Content-Type': 'application/json' },
      })
    }
    return new Response(null, { status: 404 })
  }
  try {
    const chat = makeChat({
      appId: 80,
      getToken: async () => 'app-token',
      storage: null,
    })
    const result = await chat.start({
      title: 'Address Contribute follow-ups',
      draft: 'Address every active follow-up.',
    })

    assert.equal(result.chatId, 'chat-started')
    assert.equal(calls.length, 2)
    assert.deepEqual(JSON.parse(calls[0].init.body), {
      title: 'Address Contribute follow-ups',
      owner_visible: true,
    })
    const sent = JSON.parse(calls[1].init.body)
    assert.equal(sent.content, 'Address every active follow-up.')
    assert.equal(typeof sent.cid, 'string')
    assert.equal(typeof sent.timezone, 'string')
  } finally {
    globalThis.fetch = previousFetch
  }
})

test('chat.start admits a scoped first turn atomically and exposes reuse', async () => {
  const previousFetch = globalThis.fetch
  const calls = []
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url, init })
    if (url === '/api/app-chats/start') {
      return new Response(JSON.stringify({
        chat_id: 'existing-review-chat',
        outcome: 'reused',
        response: null,
      }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }
    return new Response(null, { status: 404 })
  }
  try {
    const chat = makeChat({
      appId: 80,
      getToken: async () => 'app-token',
      storage: null,
    })
    const result = await chat.start({
      title: 'Fix and review contribution',
      draft: 'Review the exact prepared head.',
      provider: 'claude',
      model: 'chosen-model',
      effort: 'high',
      scope: 'contribute-review:exact-head',
      scopeLabel: 'Fix and review contribution',
    })

    assert.deepEqual(result, {
      chatId: 'existing-review-chat',
      outcome: 'reused',
      reused: true,
      response: null,
    })
    assert.equal(calls.length, 1)
    assert.equal(calls[0].url, '/api/app-chats/start')
    const body = JSON.parse(calls[0].init.body)
    assert.equal(body.title, 'Fix and review contribution')
    assert.equal(body.provider, 'claude')
    assert.equal(body.model, 'chosen-model')
    assert.equal(body.effort, 'high')
    assert.equal(body.scope, 'contribute-review:exact-head')
    assert.equal(body.scope_label, 'Fix and review contribution')
    assert.equal(body.owner_visible, true)
    assert.equal(body.content, 'Review the exact prepared head.')
    assert.equal(typeof body.cid, 'string')
    assert.equal(typeof body.timezone, 'string')
  } finally {
    globalThis.fetch = previousFetch
  }
})

test('chat.start keeps a terminal scoped refusal code instead of retrying work', async () => {
  const previousFetch = globalThis.fetch
  const calls = []
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url, init })
    return new Response(JSON.stringify({
      detail: { code: 'scope_cancelled', chat_id: 'cancelled-chat', message: 'cancelled' },
    }), { status: 409, headers: { 'Content-Type': 'application/json' } })
  }
  try {
    const chat = makeChat({ appId: 80, getToken: async () => 'app-token', storage: null })
    await assert.rejects(
      chat.start({ draft: 'Prepare it.', scope: 'contribute-cycle:lost' }),
      (error) => {
        assert.match(error.message, /scoped start failed \(409\)/)
        assert.equal(error.code, 'scope_cancelled')
        assert.equal(error.chatId, 'cancelled-chat')
        assert.equal(error.status, 409)
        return true
      },
    )
    assert.deepEqual(calls.map(call => call.url), ['/api/app-chats/start'])
  } finally {
    globalThis.fetch = previousFetch
  }
})

test('chat.cancelStart fences one exact scope and returns its definitive outcome', async () => {
  const previousFetch = globalThis.fetch
  const calls = []
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url, init })
    return new Response(JSON.stringify({
      scope: 'contribute-cycle:pending', outcome: 'started', chat_id: 'admitted-chat',
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }
  try {
    const chat = makeChat({ appId: 80, getToken: async () => 'app-token', storage: null })
    const result = await chat.cancelStart({ scope: ' contribute-cycle:pending ' })

    assert.deepEqual(result, { outcome: 'started', chatId: 'admitted-chat' })
    assert.equal(calls.length, 1)
    assert.equal(calls[0].url, '/api/app-chats/start/cancel')
    assert.equal(calls[0].init.method, 'POST')
    assert.deepEqual(JSON.parse(calls[0].init.body), { scope: 'contribute-cycle:pending' })
    await assert.rejects(chat.cancelStart({ scope: '  ' }), /opts\.scope must not be empty/)
    assert.equal(calls.length, 1)
  } finally {
    globalThis.fetch = previousFetch
  }
})

test('chat.start rejects an empty first turn before creating a chat', async () => {
  const chat = makeChat({
    appId: 80,
    getToken: async () => 'app-token',
    storage: null,
  })
  await assert.rejects(
    chat.start({ draft: '   ' }),
    /opts\.draft must not be empty/,
  )
})

test('chat status and stop cross the opaque frame boundary through the trusted parent', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    window.location.origin = 'null'
    const chat = makeChat({ appId: 80, getToken: async () => 'app-token', storage: null })
    const statusPromise = chat.status('chat-cycle')
    const statusEnvelope = parent.messages.at(-1)
    const statusRequest = statusEnvelope.data
    assert.equal(statusEnvelope.origin, '*')
    assert.equal(statusRequest.type, 'moebius:chat-control')
    assert.equal(statusRequest.action, 'status')
    assert.equal(statusRequest.chatId, 'chat-cycle')
    window.emit({
      type: 'moebius:chat-control-result',
      requestId: statusRequest.requestId,
      ok: true,
      result: { running: false },
    }, { origin: 'https://untrusted.test', source: {} })
    window.emit({
      type: 'moebius:chat-control-result',
      requestId: statusRequest.requestId,
      ok: true,
      result: { running: true },
    }, { origin: 'https://mobius.test' })
    assert.deepEqual(await statusPromise, { running: true })

    const stopPromise = chat.stop('chat-cycle')
    const stopEnvelope = parent.messages.at(-1)
    const stopRequest = stopEnvelope.data
    assert.equal(stopEnvelope.origin, '*')
    assert.equal(stopRequest.action, 'stop')
    window.emit({
      type: 'moebius:chat-control-result',
      requestId: stopRequest.requestId,
      ok: true,
      result: { stopped: true },
    }, { origin: 'https://mobius.test' })
    assert.deepEqual(await stopPromise, { stopped: true })
    chat._destroy()
  })
})

test('chat controls reject direct top-level use without starting a timeout', async () => {
  const previousWindow = globalThis.window
  const fakeWindow = {
    location: { origin: 'https://mobius.test' },
    addEventListener() {},
    removeEventListener() {},
  }
  fakeWindow.parent = fakeWindow
  globalThis.window = fakeWindow
  try {
    const chat = makeChat({ appId: 80, getToken: async () => 'app-token', storage: null })
    await assert.rejects(chat.status('chat-cycle'), /trusted host is unavailable/)
    chat._destroy()
  } finally {
    globalThis.window = previousWindow
  }
})

test('chat list exposes only the calling app chat index', async () => {
  const previousFetch = globalThis.fetch
  const calls = []
  globalThis.fetch = async (url) => {
    calls.push(url)
    return new Response(JSON.stringify([{ id: 'cycle-chat' }]), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  }
  try {
    const chat = makeChat({ appId: 80, getToken: async () => 'app-token', storage: null })
    assert.deepEqual(await chat.list({ scope: 'contribute-cycle' }), [{ id: 'cycle-chat' }])
    assert.deepEqual(calls, ['/api/app-chats?scope=contribute-cycle'])
  } finally {
    globalThis.fetch = previousFetch
  }
})

async function withFakeWindow(fn) {
  const previousWindow = globalThis.window
  const listeners = new Set()
  const parent = {
    messages: [],
    postMessage(data, origin) {
      this.messages.push({ data, origin })
    },
  }
  const fakeWindow = {
    location: { origin: 'https://mobius.test' },
    parent,
    addEventListener(type, cb) {
      if (type === 'message') listeners.add(cb)
    },
    removeEventListener(type, cb) {
      if (type === 'message') listeners.delete(cb)
    },
    emit(data, { origin = 'https://mobius.test', source = parent } = {}) {
      for (const cb of [...listeners]) cb({ data, origin, source })
    },
  }
  globalThis.window = fakeWindow
  try {
    await fn({ window: fakeWindow, parent })
  } finally {
    globalThis.window = previousWindow
  }
}

// Existing ownership tests start in an already promoted, visible document.
function makeVisibleNav(options) {
  const nav = makeNav(options)
  window.emit?.({ type: 'moebius:frame-visibility', visible: true })
  return nav
}

test('nav restoration waits for trusted visibility and starts its timeout at send', async () => {
  const previousSetTimeout = globalThis.setTimeout
  const previousClearTimeout = globalThis.clearTimeout
  const timers = []
  globalThis.setTimeout = (cb, ms) => { timers.push({ cb, ms }); return timers.length }
  globalThis.clearTimeout = () => {}
  try {
    await withFakeWindow(async ({ window, parent }) => {
      const nav = makeNav({ location: '{"detail":"notes"}', waitForNavigationReady: true })
      const first = nav.open('collection')
      const second = nav.open('detail')
      window.emit({ type: 'moebius:frame-visibility', visible: false })
      window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: false })
      window.emit({ type: 'moebius:frame-visibility', visible: true }, { source: {} })
      window.emit({ type: 'moebius:frame-visibility', visible: true }, { origin: 'https://other.test' })
      assert.equal(parent.messages.length, 0)
      assert.equal(timers.length, 0, 'hidden restoration has no ownership deadline')
      window.emit({ type: 'moebius:frame-visibility', visible: true })
      assert.deepEqual(parent.messages.map(msg => msg.data.label), ['collection', 'detail'])
      assert.deepEqual(timers.map(timer => timer.ms), [5000, 5000])
      window.emit({ type: 'moebius:frame-visibility', visible: true })
      assert.equal(parent.messages.length, 2, 'visibility replay must not resend')
      for (const msg of parent.messages) {
        window.emit({ type: 'moebius:nav-push-ack', requestId: msg.data.requestId })
      }
      assert.equal(await first.ready, true)
      assert.equal(await second.ready, true)
      first.close()
      second.close()
    })
  } finally {
    globalThis.setTimeout = previousSetTimeout
    globalThis.clearTimeout = previousClearTimeout
  }
})

test('closing a deferred nav request cancels it before visibility can send it', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const nav = makeNav({ waitForNavigationReady: true })
    const handle = nav.open('detail')
    handle.close()
    assert.deepEqual(await handle.outcome, { status: 'cancelled' })
    assert.equal(await handle.ready, false)
    window.emit({ type: 'moebius:frame-visibility', visible: true })
    assert.equal(parent.messages.length, 0)
  })
})

test('nav helper waits for ack before owning a back entry', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const nav = makeVisibleNav()
    let backed = false
    const handle = nav.open('detail', () => { backed = true })
    const push = parent.messages.at(-1).data
    assert.equal(push.type, 'moebius:nav-push')
    assert.equal(push.label, 'detail')

    window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
    assert.deepEqual(await handle.outcome, { status: 'owned' })
    assert.equal(await handle.ready, true)

    window.emit({ type: 'moebius:nav-back' })
    assert.equal(backed, true)
    assert.equal(parent.messages.some((msg) => msg.data.type === 'moebius:nav-pop'), false)
  })
})

test('projects runtime sends bounded requests and accepts only its parent response', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const projects = makeProjects()
    try {
      const pending = projects.create({
        templateId: 'webstudio:web-app',
        name: `  ${'A'.repeat(300)}  `,
      })
      const message = parent.messages.at(-1)
      assert.equal(message.origin, 'https://mobius.test')
      assert.equal(message.data.type, 'moebius:projects')
      assert.equal(message.data.action, 'create')
      assert.equal(message.data.templateId, 'webstudio:web-app')
      assert.equal(message.data.name.length, 256)

      let settled = false
      pending.then(() => { settled = true }, () => { settled = true })
      window.emit({
        type: 'moebius:projects-result',
        requestId: message.data.requestId,
        ok: true,
        result: { id: 'attacker-origin' },
      }, { origin: 'https://attacker.test' })
      await Promise.resolve()
      assert.equal(settled, false, 'even the parent cannot reply from a foreign origin')

      window.emit({
        type: 'moebius:projects-result',
        requestId: message.data.requestId,
        ok: true,
        result: { id: 'attacker-sibling' },
      }, { source: {} })
      await Promise.resolve()
      assert.equal(settled, false, 'same-origin siblings cannot settle the parent request')

      window.emit({
        type: 'moebius:projects-result',
        requestId: message.data.requestId,
        ok: true,
        result: { id: 'project-1' },
      })
      assert.deepEqual(await pending, { id: 'project-1' })
    } finally {
      projects._destroy()
    }
  })
})

test('reversible nav restores the same app view on Forward and can unwind again', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const events = []
    const nav = makeVisibleNav()
    const handle = nav.open('report', {
      onBack: () => events.push('back'),
      onForward: () => events.push('forward'),
    })
    const push = parent.messages.at(-1).data
    assert.equal(push.reversible, true)
    window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
    assert.deepEqual(await handle.outcome, { status: 'owned' })

    window.emit({ type: 'moebius:nav-back', requestId: push.requestId })
    assert.deepEqual(events, ['back'])
    assert.equal(parent.messages.filter((msg) => msg.data.type === 'moebius:nav-pop').length, 0)

    window.emit({ type: 'moebius:nav-forward', requestId: push.requestId })
    assert.deepEqual(events, ['back', 'forward'])
    assert.equal(
      parent.messages.filter((msg) => msg.data.type === 'moebius:nav-forward-ack').length,
      1,
    )
    window.emit({ type: 'moebius:nav-back', requestId: push.requestId })
    assert.deepEqual(events, ['back', 'forward', 'back'])
  })
})

test('a reversible in-app close keeps Forward restoration but emits one pop', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    let forwards = 0
    const handle = makeVisibleNav().open('report', {
      onBack() {},
      onForward() { forwards += 1 },
    })
    const push = parent.messages.at(-1).data
    window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
    await handle.outcome

    handle.close()
    assert.equal(parent.messages.filter((msg) => msg.data.type === 'moebius:nav-pop').length, 1)
    window.emit({ type: 'moebius:nav-forward', requestId: push.requestId })
    assert.equal(forwards, 1)
    assert.equal(parent.messages.at(-1).data.type, 'moebius:nav-forward-ack')
  })
})

test('a fresh runtime explicitly rejects Forward state it cannot reconstruct', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    makeVisibleNav()
    window.emit({ type: 'moebius:nav-forward', requestId: 'missing-entry' })
    assert.deepEqual(parent.messages.at(-1).data, {
      type: 'moebius:nav-forward-rejected',
      requestId: 'missing-entry',
    })
  })
})

test('Forward is rejected when onForward synchronously closes the restored view', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    let handle
    handle = makeVisibleNav().open('report', {
      onBack() {},
      onForward() { handle.close() },
    })
    const push = parent.messages.at(-1).data
    window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
    await handle.outcome
    window.emit({ type: 'moebius:nav-back', requestId: push.requestId })

    window.emit({ type: 'moebius:nav-forward', requestId: push.requestId })
    assert.equal(parent.messages.at(-1).data.type, 'moebius:nav-forward-rejected')
  })
})

test('microphone capability correlates shell capture and exposes PCM to the app', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const levels = []
    const capabilities = makeCapabilities({
      declarations: {
        'media.microphone.capture': {
          version: 1, limits: { max_duration_ms: 8000 },
        },
      },
    })
    const session = capabilities.open('media.microphone.capture', { maxDurationMs: 8000 })
    session.on('level', (value) => levels.push(value))
    const start = parent.messages.at(-1).data
    assert.equal(start.type, 'moebius:capability-open')
    assert.equal(start.capability, 'media.microphone.capture')
    assert.equal(start.input.maxDurationMs, 8000)

    window.emit({
      type: 'moebius:capability-ready', requestId: start.requestId,
      capability: start.capability, value: { sampleRate: 48000 },
    })
    assert.deepEqual(await session.ready, { sampleRate: 48000 })
    window.emit({
      type: 'moebius:capability-event', requestId: start.requestId,
      capability: start.capability, event: 'level', value: 0.6,
    })
    session.finish()
    assert.equal(parent.messages.at(-1).data.type, 'moebius:capability-control')
    assert.equal(parent.messages.at(-1).data.action, 'finish')

    const samples = new Float32Array([0.1, -0.2, 0.3])
    window.emit({
      type: 'moebius:capability-result', requestId: start.requestId,
      capability: start.capability, value: { sampleRate: 48000, samples },
    })
    const result = await session.result
    assert.equal(result.sampleRate, 48000)
    assert.deepEqual([...result.samples], [...samples])
    assert.deepEqual(levels, [0.6])
    capabilities._destroy()
  })
})

test('microphone capability can cancel while permission is still pending', async () => {
  await withFakeWindow(async ({ parent }) => {
    const capabilities = makeCapabilities({
      declarations: {
        'media.microphone.capture': {
          version: 1, limits: { max_duration_ms: 4000 },
        },
      },
    })
    const session = capabilities.open('media.microphone.capture', { maxDurationMs: 4000 })
    session.cancel()
    assert.equal(parent.messages.at(-1).data.type, 'moebius:capability-control')
    assert.equal(parent.messages.at(-1).data.action, 'cancel')
    await assert.rejects(session.ready, { name: 'AbortError' })
    await assert.rejects(session.result, { name: 'AbortError' })
    capabilities._destroy()
  })
})

test('camera capability exposes readiness, progress, and transferred video bytes', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const progress = []
    const capabilities = makeCapabilities({
      declarations: {
        'media.camera.capture': {
          version: 1,
          limits: { max_duration_ms: 30_000, max_bytes: 16 * 1024 * 1024 },
        },
      },
    })
    const session = capabilities.open('media.camera.capture', {
      facingMode: 'environment', maxDurationMs: 20_000, audio: false,
    })
    session.on('progress', (value) => progress.push(value))
    const start = parent.messages.at(-1).data
    assert.deepEqual(start.input, {
      facingMode: 'environment', maxDurationMs: 20_000, audio: false,
    })

    const ready = {
      mimeType: 'video/webm', width: 1920, height: 1080, audio: false,
    }
    window.emit({
      type: 'moebius:capability-ready', requestId: start.requestId,
      capability: start.capability, value: ready,
    })
    assert.deepEqual(await session.ready, ready)
    window.emit({
      type: 'moebius:capability-event', requestId: start.requestId,
      capability: start.capability, event: 'progress',
      value: { durationMs: 500, bytes: 4096 },
    })

    const bytes = new Uint8Array([1, 2, 3, 4]).buffer
    window.emit({
      type: 'moebius:capability-result', requestId: start.requestId,
      capability: start.capability,
      value: {
        mimeType: 'video/webm', durationMs: 900,
        width: 1920, height: 1080, bytes,
      },
    })
    const result = await session.result

    assert.equal(result.bytes, bytes)
    assert.deepEqual(progress, [{ durationMs: 500, bytes: 4096 }])
    capabilities._destroy()
  })
})

test('a superseded speech stream rejects its outer synthesis promptly', async (t) => {
  const OriginalWorker = globalThis.Worker
  const originalFetch = globalThis.fetch
  globalThis.Worker = class FakeWorker {
    postMessage() {}
    terminate() {}
  }
  globalThis.fetch = async () => ({
    ok: true,
    async text() { return '// test speech worker' },
  })
  t.after(() => {
    globalThis.Worker = OriginalWorker
    globalThis.fetch = originalFetch
  })

  await withFakeWindow(async ({ window, parent }) => {
    const capabilities = makeCapabilities({
      declarations: {
        'media.speech': {
          version: 1, limits: { max_text_chars: 1000 },
        },
      },
    })
    const session = capabilities.open('media.speech', {
      operation: 'synthesize', text: 'Hello.',
    })
    try {
      let streamOpen
      for (let attempt = 0; attempt < 10 && !streamOpen; attempt += 1) {
        await new Promise((resolve) => setImmediate(resolve))
        streamOpen = parent.messages.find(({ data }) => (
          data.input?.operation === 'model-stream'
        ))?.data
      }
      assert.ok(streamOpen, 'the in-frame synthesis opens its host model stream')

      window.emit({
        type: 'moebius:capability-error',
        requestId: streamOpen.requestId,
        capability: streamOpen.capability,
        name: 'AbortError',
        code: 'superseded',
        message: 'Another request took over this capability.',
      })

      let deadline
      const didNotSettle = new Promise((_, reject) => {
        deadline = setTimeout(() => reject(new Error('outer synthesis stayed pending')), 100)
      })
      try {
        await assert.rejects(
          Promise.race([session.result, didNotSettle]),
          { name: 'AbortError', code: 'superseded' },
        )
      } finally {
        clearTimeout(deadline)
      }
    } finally {
      session.cancel()
      capabilities._destroy()
    }
  })
})

test('capabilities reject direct top-level use instead of bypassing the host', async () => {
  const previousWindow = globalThis.window
  const topLevel = {
    location: { origin: 'https://mobius.test' },
    addEventListener() {},
    removeEventListener() {},
  }
  topLevel.parent = topLevel
  globalThis.window = topLevel
  try {
    const capabilities = makeCapabilities({
      declarations: {
        'media.microphone.capture': {
          version: 1, limits: { max_duration_ms: 2000 },
        },
      },
    })
    assert.equal(capabilities.available('media.microphone.capture'), false)
    assert.throws(
      () => capabilities.open('media.microphone.capture', { maxDurationMs: 2000 }),
      { code: 'unavailable' },
    )
    capabilities._destroy()
  } finally {
    globalThis.window = previousWindow
  }
})

test('nav helper ignores same-origin messages from non-parent frames', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const nav = makeVisibleNav()
    const handle = nav.open('detail')
    const push = parent.messages.at(-1).data

    window.emit(
      { type: 'moebius:nav-push-ack', requestId: push.requestId },
      { source: { postMessage() {} } },
    )
    handle.close()
    window.emit({ type: 'moebius:nav-push-rejected', requestId: push.requestId })
    assert.deepEqual(await handle.outcome, { status: 'cancelled' })
    assert.equal(await handle.ready, false)
    assert.equal(parent.messages.some((msg) => msg.data.type === 'moebius:nav-pop'), false)
  })
})

test('nav helper handles rejected pushes without owning or popping', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const nav = makeVisibleNav()
    const handle = nav.open('detail')
    const push = parent.messages.at(-1).data

    window.emit({ type: 'moebius:nav-push-rejected', requestId: push.requestId })
    assert.deepEqual(await handle.outcome, { status: 'rejected' })
    assert.equal(await handle.ready, false)
    handle.close()
    assert.equal(parent.messages.some((msg) => msg.data.type === 'moebius:nav-pop'), false)
  })
})

test('nav helper close after ownership emits one pop and is idempotent', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const handle = makeVisibleNav().open('detail')
    const push = parent.messages.at(-1).data
    window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
    await handle.outcome

    handle.close()
    handle.close()
    assert.equal(parent.messages.filter((msg) => msg.data.type === 'moebius:nav-pop').length, 1)
  })
})

test('nav helper auto-pops a late ack after local close', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const nav = makeVisibleNav()
    const handle = nav.open('detail')
    const push = parent.messages.at(-1).data

    handle.close()
    assert.deepEqual(await handle.outcome, { status: 'cancelled' })
    assert.equal(await handle.ready, false)
    window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
    assert.equal(parent.messages.at(-1).data.type, 'moebius:nav-pop')
    assert.equal(parent.messages.filter((msg) => msg.data.type === 'moebius:nav-pop').length, 1)
    assert.deepEqual(await handle.outcome, { status: 'cancelled' })
  })
})

test('nav helper rejects direct top-level use instead of growing a second host', async () => {
  const previousWindow = globalThis.window
  const listeners = new Set()
  const standalone = {
    location: { origin: 'https://mobius.test' },
    addEventListener(type, cb) { if (type === 'message') listeners.add(cb) },
    removeEventListener(type, cb) { if (type === 'message') listeners.delete(cb) },
  }
  standalone.parent = standalone
  globalThis.window = standalone
  try {
    const handle = makeVisibleNav().open('detail')
    assert.deepEqual(await handle.outcome, { status: 'unavailable' })
    assert.equal(await handle.ready, false)
    assert.equal(listeners.size, 0)
  } finally {
    globalThis.window = previousWindow
  }
})

test('nav helper reports timeout and compensates a late acknowledgement', async () => {
  const previousSetTimeout = globalThis.setTimeout
  const previousClearTimeout = globalThis.clearTimeout
  const timers = []
  globalThis.setTimeout = (cb, ms) => {
    timers.push({ cb, ms })
    return timers.length
  }
  globalThis.clearTimeout = () => {}
  try {
    await withFakeWindow(async ({ window, parent }) => {
      const handle = makeVisibleNav().open('detail')
      const push = parent.messages.at(-1).data
      timers.find((timer) => timer.ms === 5000).cb()
      assert.deepEqual(await handle.outcome, { status: 'timeout' })
      assert.equal(await handle.ready, false)
      window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
      assert.equal(parent.messages.at(-1).data.type, 'moebius:nav-pop')
      assert.equal(parent.messages.filter((msg) => msg.data.type === 'moebius:nav-pop').length, 1)
      assert.deepEqual(await handle.outcome, { status: 'timeout' })
    })
  } finally {
    globalThis.setTimeout = previousSetTimeout
    globalThis.clearTimeout = previousClearTimeout
  }
})

test('nav helper reports a postMessage error without rejecting either promise', async () => {
  await withFakeWindow(async ({ parent }) => {
    parent.postMessage = () => { throw new Error('frame detached') }
    const handle = makeVisibleNav().open('detail')
    assert.deepEqual(await handle.outcome, { status: 'error' })
    assert.equal(await handle.ready, false)
  })
})

test('nav helper sends shell back only to the most recent owned entry', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const backed = []
    const nav = makeVisibleNav()
    const first = nav.open('first', () => backed.push('first'))
    const firstPush = parent.messages.at(-1).data
    window.emit({ type: 'moebius:nav-push-ack', requestId: firstPush.requestId })
    await first.outcome

    const second = nav.open('second', () => backed.push('second'))
    const secondPush = parent.messages.at(-1).data
    window.emit({ type: 'moebius:nav-push-ack', requestId: secondPush.requestId })
    await second.outcome

    window.emit({ type: 'moebius:nav-back' })
    assert.deepEqual(backed, ['second'])
    window.emit({ type: 'moebius:nav-back' })
    assert.deepEqual(backed, ['second', 'first'])
  })
})

test('nav location reports bounded JSON to the parent and exposes the restored place', async () => {
  await withFakeWindow(async ({ parent }) => {
    const nav = makeVisibleNav({ location: '{"tab":"browse","item":"notes"}' })
    assert.deepEqual(nav.location, { tab: 'browse', item: 'notes' })

    nav.setLocation({ tab: 'browse', item: 'notes' })
    assert.equal(parent.messages.length, 1, 'the replacement document must report its own place')
    nav.setLocation({ tab: 'browse', item: 'notes' })
    assert.equal(parent.messages.length, 1, 'later unchanged reports are deduplicated')

    nav.setLocation({ tab: 'library' })
    assert.deepEqual(parent.messages.at(-1), {
      data: { type: 'moebius:nav-location', location: '{"tab":"library"}' },
      origin: 'https://mobius.test',
    })
    assert.deepEqual(nav.location, { tab: 'library' })
    nav.location.tab = 'mutated'
    assert.deepEqual(nav.location, { tab: 'library' }, 'readers get a copy')

    nav.setLocation(null)
    assert.equal(parent.messages.at(-1).data.location, null)
    assert.equal(nav.location, null)
  })
})

test('the first report after promotion reconciles a restored place changed by the outgoing frame', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    let saved = '{"detail":"A"}'
    const nav = makeNav({ location: saved, waitForNavigationReady: true })
    // The outgoing frame stays interactive while this document mounts.
    saved = '{"detail":"B"}'
    window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true })
    assert.equal(parent.messages.length, 0, 'inherited location is not an app report')
    nav.setLocation({ detail: 'A' })
    saved = parent.messages.at(-1)?.data.location
    assert.equal(saved, '{"detail":"A"}', 'the saved place must match the promoted screen')
    nav.setLocation({ detail: 'A' })
    assert.equal(parent.messages.length, 1)
  })
})

test('nav location rejects oversized or non-JSON values without reporting them', async () => {
  await withFakeWindow(async ({ parent }) => {
    const nav = makeVisibleNav()
    assert.throws(() => nav.setLocation({ query: 'x'.repeat(5000) }), RangeError)
    assert.throws(() => nav.setLocation(() => {}), TypeError)
    const cyclic = {}
    cyclic.self = cyclic
    assert.throws(() => nav.setLocation(cyclic), TypeError)
    assert.equal(parent.messages.length, 0)
    assert.equal(nav.location, null)
  })
})

test('nav location ignores restored text that is not bounded JSON', async () => {
  await withFakeWindow(async () => {
    assert.equal(makeVisibleNav({ location: '{broken' }).location, null)
    assert.equal(makeVisibleNav({ location: JSON.stringify({ q: 'x'.repeat(5000) }) }).location, null)
    assert.equal(makeVisibleNav({ location: { tab: 'object, not text' } }).location, null)
  })
})

test('signal helper queues bounded structured events instead of overwriting a file', async () => {
  const previousWindow = globalThis.window
  const previousDocument = globalThis.document
  const previousSetTimeout = globalThis.setTimeout
  const previousClearTimeout = globalThis.clearTimeout
  let flush
  const batches = []
  globalThis.window = { addEventListener() {} }
  globalThis.document = { visibilityState: 'visible', addEventListener() {} }
  globalThis.setTimeout = (cb) => { flush = cb; return 1 }
  globalThis.clearTimeout = () => {}
  try {
    const signal = makeSignal('7', {
      async _queueSignals(batch) { batches.push(batch) },
    })
    signal(' item_created ', {
      type: 'note',
      count: 2,
      nested: { ignored: true },
      infinite: Infinity,
    })
    flush()
    await new Promise((resolve) => setImmediate(resolve))

    assert.equal(batches.length, 1)
    assert.equal(batches[0].length, 1)
    assert.equal(batches[0][0].name, 'item_created')
    assert.match(batches[0][0].id, /\S+/)
    assert.match(batches[0][0].occurred_at, /^\d{4}-\d{2}-\d{2}T/)
    assert.deepEqual(batches[0][0].payload, { type: 'note', count: 2 })
  } finally {
    globalThis.window = previousWindow
    globalThis.document = previousDocument
    globalThis.setTimeout = previousSetTimeout
    globalThis.clearTimeout = previousClearTimeout
  }
})

function queuedSignal(name, payload) {
  const events = []
  const previousWindow = globalThis.window
  const previousDocument = globalThis.document
  globalThis.window = new EventTarget()
  globalThis.document = new EventTarget()
  const signal = makeSignal('7', {
    async _queueSignals(batch) { events.push(...batch) },
  })
  try {
    signal(name, payload)
    globalThis.window.dispatchEvent(new Event('pagehide'))
    assert.equal(events.length, 1)
    return events[0]
  } finally {
    signal._destroy()
    globalThis.window = previousWindow
    globalThis.document = previousDocument
  }
}

test('signal field limits never leave half a Unicode character at the boundary', () => {
  const short = 'a'.repeat(79) + '🌍'
  const long = 'a'.repeat(499) + '🌍'
  const event = queuedSignal(short, { [short]: long })
  assert.ok(event.name.isWellFormed())
  const [key] = Object.keys(event.payload)
  assert.ok(key.isWellFormed())
  assert.ok(event.payload[key].isWellFormed())
  assert.ok(event.payload[key].startsWith('a'.repeat(499)))
})

test('signal keeps the first field when another key truncates to the same spelling', () => {
  const key = 'a'.repeat(79)
  const fitting = queuedSignal('sample', { [key]: 'kept', [key + '🌍']: 'other' })
  assert.deepEqual(fitting.payload, { [key]: 'kept' })

  const filler = 'é'.repeat(500)
  const padding = 'x'.repeat(400)
  const oversized = queuedSignal('sample', { filler, padding, [key]: 'kept', [key + '🌍']: 'b'.repeat(500) })
  assert.deepEqual(oversized.payload, { filler, padding, [key]: 'kept' })
})

test('signal text from the caller with half a Unicode character stays valid', () => {
  const half = '🌍'.slice(0, 1)
  const event = queuedSignal(`clip-${half}-done`, { [`key-${half}-x`]: `${half}value` })
  assert.equal(event.name, 'clip-\uFFFD-done')
  assert.deepEqual(event.payload, { 'key-\uFFFD-x': '\uFFFDvalue' })
})

test('a trailing unmatched surrogate is replaced unless clipping split a pair', () => {
  const high = '🌍'.slice(0, 1)
  const event = queuedSignal(high, { [high]: 'tail' + high })
  assert.equal(event.name, '\uFFFD')
  assert.deepEqual(event.payload, { '\uFFFD': 'tail\uFFFD' })
  const prefix = 'a'.repeat(79)
  assert.equal(queuedSignal(prefix + high + 'x', {}).name, prefix + '\uFFFD')
  assert.equal(queuedSignal(prefix + '🌍', {}).name, prefix)
})

test('signal size includes the six-byte server escape for ASCII DEL', () => {
  const text = '\x7f'.repeat(500)
  const { payload } = queuedSignal('sample', { first: text, second: text, last: 1 })
  assert.deepEqual(payload, { first: text, last: 1 })
})

test('signal helper never queues an event above the server ASCII byte budget', async () => {
  const previousWindow = globalThis.window
  const previousDocument = globalThis.document
  const previousSetTimeout = globalThis.setTimeout
  const previousClearTimeout = globalThis.clearTimeout
  let flush
  const batches = []
  globalThis.window = { addEventListener() {} }
  globalThis.document = { visibilityState: 'visible', addEventListener() {} }
  globalThis.setTimeout = (cb) => { flush = cb; return 1 }
  globalThis.clearTimeout = () => {}
  try {
    const signal = makeSignal('7', {
      async _queueSignals(batch) { batches.push(batch) },
    })
    const payload = Object.fromEntries(Array.from(
      { length: 20 },
      (_, index) => [
        `field-${index}`,
        index < 12 ? 1e-7 : '😀'.repeat(500),
      ],
    ))
    signal('large_unicode_event', payload)
    flush()
    await new Promise((resolve) => setImmediate(resolve))

    const serialized = JSON.stringify(batches[0][0]).replace(
      /[^\x00-\x7f]/g,
      (character) => `\\u${character.charCodeAt(0).toString(16).padStart(4, '0')}`,
    )
    assert.ok(serialized.length <= 4000)
  } finally {
    globalThis.window = previousWindow
    globalThis.document = previousDocument
    globalThis.setTimeout = previousSetTimeout
    globalThis.clearTimeout = previousClearTimeout
  }
})

// ── makeChat embed bootstrap watchdog ────────────────────────────────────────
//
// A nested embed frame whose document never executes (an ancestor frame
// policy blocking it, a failed asset) posts NOTHING: no BOOTSTRAP_READY, no
// EMBED_ERROR — so without a watchdog the mount looks alive while the panel
// stays blank forever. These tests pin the bounded-silence contract: silence
// past the deadline emits the sticky 'error'; any authentic embed message
// stands the watchdog down.

function fakeEmbedDocument() {
  const frames = []
  const doc = {
    createElement(tag) {
      const el = {
        tag,
        style: {},
        attributes: {},
        setAttribute(name, value) { this.attributes[name] = value },
        addEventListener() {},
        removeEventListener() {},
        contentWindow: {
          messages: [],
          postMessage(data) { this.messages.push(data) },
        },
        parentNode: null,
      }
      if (tag === 'iframe') frames.push(el)
      return el
    },
  }
  const mount = {
    children: [],
    appendChild(el) {
      this.children.push(el)
      el.parentNode = this
    },
    removeChild(el) {
      this.children = this.children.filter((child) => child !== el)
      el.parentNode = null
    },
  }
  return { doc, mount, frames }
}

test('embedded chat mount reports a frame that never boots', async () => {
  await withFakeWindow(async () => {
    const { doc, mount } = fakeEmbedDocument()
    const previousDocument = globalThis.document
    globalThis.document = doc
    try {
      const chat = makeChat({
        appId: 81,
        getToken: async () => 'app-token',
        storage: null,
      })
      const handle = await chat({
        mount,
        chatId: 'chat-silent',
        bootstrapTimeoutMs: 20,
      })
      await new Promise((resolve) => setTimeout(resolve, 80))
      // Attach AFTER the deadline: the sticky emitter must replay the error
      // to a late listener, exactly like the mount-time READY contract.
      const seen = []
      handle.on('error', (detail) => seen.push(detail))
      assert.equal(seen.length, 1)
      assert.equal(seen[0].chatId, 'chat-silent')
      assert.match(seen[0].error, /did not start/)
      handle.destroy()
    } finally {
      globalThis.document = previousDocument
    }
  })
})

test('embedded chat watchdog stands down once the frame posts', async () => {
  await withFakeWindow(async ({ window: fakeWindow }) => {
    const { doc, mount, frames } = fakeEmbedDocument()
    const previousDocument = globalThis.document
    globalThis.document = doc
    try {
      const chat = makeChat({
        appId: 82,
        getToken: async () => 'app-token',
        storage: null,
      })
      const handle = await chat({
        mount,
        chatId: 'chat-booted',
        bootstrapTimeoutMs: 30,
      })
      const seen = []
      handle.on('error', (detail) => seen.push(detail))
      // The child's first authentic message (bootstrap-ready from the exact
      // mounted frame) proves the document booted.
      fakeWindow.emit(
        { type: 'moebius:chat-embed:bootstrap-ready' },
        { origin: 'null', source: frames[0].contentWindow },
      )
      await new Promise((resolve) => setTimeout(resolve, 90))
      assert.equal(
        seen.filter((detail) => /did not start/.test(detail.error)).length,
        0,
      )
      handle.destroy()
    } finally {
      globalThis.document = previousDocument
    }
  })
})

test('Projects source import stays parent-mediated and bounds the source identity', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const projects = makeProjects()
    const listing = projects.importSources()
    const listRequest = parent.messages.at(-1).data
    assert.equal(listRequest.action, 'import-sources')
    window.emit({ type: 'moebius:projects-result', requestId: listRequest.requestId, ok: true, result: [{ id: 'site' }] })
    assert.deepEqual(await listing, [{ id: 'site' }])
    const pending = projects.importSource('s'.repeat(200))
    const request = parent.messages.at(-1).data
    assert.equal(request.action, 'import-source')
    assert.equal(request.sourceId.length, 128)
    assert.equal(request.kind, undefined)
    window.emit({ type: 'moebius:projects-result', requestId: request.requestId, ok: true, result: { id: 'linked-project' } })
    assert.deepEqual(await pending, { id: 'linked-project' })
    projects._destroy()
  })
})

test('hosts without readiness opt-in still send and time out without visibility messages', async () => {
  const previousSetTimeout = globalThis.setTimeout
  const previousClearTimeout = globalThis.clearTimeout
  const timers = []
  globalThis.setTimeout = (cb, ms) => { timers.push({ cb, ms }); return timers.length }
  globalThis.clearTimeout = () => {}
  try {
    await withFakeWindow(async ({ parent }) => {
      const handle = makeNav().open('detail')
      assert.equal(parent.messages.length, 1)
      assert.equal(timers[0].ms, 5000)
      timers[0].cb()
      assert.deepEqual(await handle.outcome, { status: 'timeout' })
      assert.equal(await handle.ready, false)
      timers[1].cb()
    })
  } finally {
    globalThis.setTimeout = previousSetTimeout
    globalThis.clearTimeout = previousClearTimeout
  }
})

test('background restoration waits without an ownership deadline only after the host defers growth', async () => {
  const previousSetTimeout = globalThis.setTimeout
  const previousClearTimeout = globalThis.clearTimeout
  const timers = new Map()
  let timerId = 0
  globalThis.setTimeout = (cb, ms) => { timers.set(++timerId, { cb, ms }); return timerId }
  globalThis.clearTimeout = id => timers.delete(id)
  try {
    await withFakeWindow(async ({ window, parent }) => {
      const nav = makeNav({ waitForNavigationReady: true })
      window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true, navigationFocused: false })
      const handle = nav.open('restored')
      assert.equal(parent.messages.length, 1)
      window.emit({ type: 'moebius:nav-push-deferred', requestId: parent.messages[0].data.requestId })
      assert.equal(timers.size, 0, 'focus wait has no ownership timeout')
      window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true, navigationFocused: false })
      assert.equal(parent.messages.length, 1, 'background visibility does not retry history growth')
      window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true, navigationFocused: true })
      const push = parent.messages.at(-1).data
      assert.equal(push.userActivated, false)
      assert.equal(push.label, 'restored')
      assert.equal(timers.size, 1)
      window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
      assert.equal(await handle.ready, true)
      handle.close()
    })
  } finally {
    globalThis.setTimeout = previousSetTimeout
    globalThis.clearTimeout = previousClearTimeout
  }
})

test('an activated background-pane request still waits for promotion, not focus', async () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { userActivation: { isActive: true } } })
  try {
    await withFakeWindow(async ({ window, parent }) => {
      const nav = makeNav({ waitForNavigationReady: true })
      window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: false, navigationFocused: false })
      const handle = nav.open('clicked')
      assert.equal(parent.messages.length, 0)
      window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true, navigationFocused: false })
      const push = parent.messages.at(-1).data
      assert.equal(push.userActivated, true)
      window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
      assert.equal(await handle.ready, true)
      handle.close()
    })
  } finally {
    if (previous) Object.defineProperty(globalThis, 'navigator', previous)
    else delete globalThis.navigator
  }
})

test('a user gesture flushes deferred outer views before its own inner view', async () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  const userActivation = { isActive: false }
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { userActivation } })
  try {
    await withFakeWindow(async ({ window, parent }) => {
      const nav = makeNav({ waitForNavigationReady: true })
      window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true, navigationFocused: false })
      const outer = nav.open('outer')
      window.emit({ type: 'moebius:nav-push-deferred', requestId: parent.messages[0].data.requestId })
      parent.messages.length = 0
      userActivation.isActive = true
      const inner = nav.open('inner')
      assert.deepEqual(parent.messages.map(m => m.data.label), ['outer', 'inner'])
      for (const { data } of parent.messages) {
        assert.equal(data.userActivated, true)
        window.emit({ type: 'moebius:nav-push-ack', requestId: data.requestId })
      }
      assert.equal(await outer.ready, true)
      assert.equal(await inner.ready, true)
      inner.close()
      outer.close()
    })
  } finally {
    if (previous) Object.defineProperty(globalThis, 'navigator', previous)
    else delete globalThis.navigator
  }
})

test('background restoration can acquire a reused slot without waiting for focus', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const nav = makeNav({ waitForNavigationReady: true })
    window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true, navigationFocused: false })
    const handle = nav.open('restored')
    const push = parent.messages.at(-1).data
    window.emit({ type: 'moebius:nav-push-ack', requestId: push.requestId })
    assert.equal(await handle.ready, true)
    assert.deepEqual(await handle.outcome, { status: 'owned' })
    handle.close()
  })
})

test('closing a focus-deferred restoration cancels it without a later push', async () => {
  await withFakeWindow(async ({ window, parent }) => {
    const nav = makeNav({ waitForNavigationReady: true })
    window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true, navigationFocused: false })
    const handle = nav.open('detail')
    window.emit({ type: 'moebius:nav-push-deferred', requestId: parent.messages[0].data.requestId })
    handle.close()
    assert.deepEqual(await handle.outcome, { status: 'cancelled' })
    window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true, navigationFocused: true })
    assert.equal(parent.messages.length, 1)
  })
})

test('promotion flushes queued restoration before a queued user gesture in a background pane', async () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  const userActivation = { isActive: false }
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { userActivation } })
  try {
    await withFakeWindow(async ({ window, parent }) => {
      const nav = makeNav({ waitForNavigationReady: true })
      const outer = nav.open('outer')
      userActivation.isActive = true
      const inner = nav.open('inner')
      assert.equal(parent.messages.length, 0)
      window.emit({ type: 'moebius:frame-visibility', visible: true, navigationReady: true, navigationFocused: false })
      assert.deepEqual(parent.messages.map(m => m.data.label), ['outer', 'inner'])
      for (const { data } of parent.messages) window.emit({ type: 'moebius:nav-push-ack', requestId: data.requestId })
      assert.equal(await outer.ready, true)
      assert.equal(await inner.ready, true)
      inner.close()
      outer.close()
    })
  } finally {
    if (previous) Object.defineProperty(globalThis, 'navigator', previous)
    else delete globalThis.navigator
  }
})
