import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { test } from 'node:test'
import assert from 'node:assert/strict'

const frame = readFileSync(
  new URL('../../../public/app-frame.html', import.meta.url),
  'utf8',
)
const canvas = readFileSync(
  new URL('../../components/AppCanvas/AppCanvas.jsx', import.meta.url),
  'utf8',
)
const bridgeSource = frame.match(
  /<script data-mobius-storage-rpc>([\s\S]*?)<\/script>/,
)?.[1]

function harness({ throwOnPost = null } = {}) {
  const listeners = new Map()
  const timers = new Map()
  const posts = []
  let nextTimer = 1
  const parent = {
    postMessage(message, origin) {
      if (throwOnPost) throw throwOnPost
      posts.push({ message, origin })
    },
  }
  const window = {
    parent,
    location: { origin: 'https://mobius.test' },
    addEventListener(type, listener) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(listener)
    },
  }
  runInNewContext(bridgeSource, {
    window,
    Map,
    Promise,
    Error,
    Date,
    Array,
    Object,
    setTimeout(callback) {
      const id = nextTimer++
      timers.set(id, callback)
      return id
    },
    clearTimeout(id) { timers.delete(id) },
  })
  return {
    window,
    parent,
    posts,
    timerCount: () => timers.size,
    message(source, data, origin = 'https://mobius.test') {
      for (const listener of listeners.get('message') || []) {
        listener({ source, origin, data })
      }
    },
  }
}

test('frame bridge removes its pending request when postMessage throws', async () => {
  assert.ok(bridgeSource, 'storage RPC script is present in app-frame.html')
  const h = harness({ throwOnPost: new Error('frame detached') })
  await assert.rejects(
    h.window.__mobiusStorageBridgeCall('get', ['note.json']),
    /frame detached/,
  )
  assert.equal(h.timerCount(), 0)
})

test('AppCanvas routes storage only after exact frame-source attribution', () => {
  const sourceGate = canvas.indexOf('if (srcVersion == null) return')
  const storageRpc = canvas.indexOf("if (msg.type === 'moebius:storage-rpc')")
  assert.ok(sourceGate >= 0 && storageRpc > sourceGate)
  assert.match(canvas, /createAppStorageHost\(/)
  assert.match(canvas, /storageHostRef\.current\.detachSource/)
  const appFrame = canvas.slice(canvas.indexOf('data-frame-version={v}'))
  assert.doesNotMatch(appFrame, /sandbox=/)
})

test('AppCanvas delegates export requests to the tested protocol before generic frame handling', () => {
  const route = canvas.indexOf('if (serveAppFileExportRequest({ message: msg')
  const genericAttribution = canvas.indexOf('const srcVersion = attributedFrameVersion(framesRef.current, e.source)')
  assert.ok(route > 0 && genericAttribution > route)
  assert.match(canvas, /return confirmAppFileExport\(\{ pendingRef: pendingFileExportRef/)
  assert.match(canvas, /retireStaleAppFileExport\(\{ pendingRef: pendingFileExportRef/)
})

test('export confirmation remains cancellable while busy and labels each dialog uniquely', () => {
  const dialog = canvas.slice(canvas.indexOf('function AppFileExportDialog('),
    canvas.indexOf('// ================================================================='))
  assert.match(dialog, /const titleId = useId\(\)/)
  assert.match(dialog, /aria-labelledby=\{titleId\}/)
  assert.match(dialog, /<h2 id=\{titleId\}>/)
  assert.match(dialog, /onClose: onCancel/)
  assert.doesNotMatch(dialog, /shouldCloseOnEscape/)
  assert.match(dialog, /ref=\{cancelRef\} onClick=\{onCancel\}>Cancel/)
  assert.match(canvas, /function cancelFileExport\(\) \{\s*const request = pendingFileExportRef\.current\s*if \(request\) finishFileExport\(request, \{ cancelled: true \}\)/)
  assert.match(canvas, /onCancel=\{cancelFileExport\}/)
})

test('frame bridge accepts results and changes only from its exact parent', async () => {
  const h = harness()
  const result = h.window.__mobiusStorageBridgeCall('get', ['note.json'])
  const requestId = h.posts.at(-1).message.requestId
  h.message({}, { type: 'moebius:storage-rpc-result', requestId, ok: true, result: 'wrong' })
  h.message(h.parent, { type: 'moebius:storage-rpc-result', requestId, ok: true, result: 'saved' })
  assert.equal(await result, 'saved')
  assert.equal(h.timerCount(), 0)

  const values = []
  const origins = []
  const unsubscribe = h.window.__mobiusStorageBridgeSubscribe(
    'text', 'note.txt', (value, info) => { values.push(value); origins.push(info.origin) },
  )
  const subscribePost = h.posts.at(-1).message
  const subscriptionId = subscribePost.args[0]
  h.message({}, { type: 'moebius:storage-change', subscriptionId, value: 'wrong' })
  h.message(h.parent, { type: 'moebius:storage-change', subscriptionId, value: 'snapshot', origin: 'read' })
  h.message(h.parent, { type: 'moebius:storage-change', subscriptionId, value: 'current' })
  h.message(h.parent, { type: 'moebius:storage-change', subscriptionId, value: 'odd', origin: 'other' })
  assert.deepEqual(values, ['snapshot', 'current', 'odd'])
  // A read snapshot stays distinguishable from a change; anything else is a change.
  assert.deepEqual(origins, ['read', 'change', 'change'])

  unsubscribe()
  h.message(h.parent, { type: 'moebius:storage-change', subscriptionId, value: 'late' })
  assert.deepEqual(values, ['snapshot', 'current', 'odd'])
  assert.equal(h.posts.at(-1).message.method, 'unsubscribe')
})

// The published-app host answers the same storage bridge as AppCanvas. Load the
// real host module beside the frame runtime's storage client, cloning every
// message as postMessage would.
async function withPublicHost(pages, run) {
  const hostListeners = []
  const replies = new Map()
  const posted = []
  const frameWindow = {
    postMessage(message) {
      const reply = structuredClone(message)
      posted.push(reply)
      queueMicrotask(() => replies.get(reply.requestId)?.(reply))
    },
  }
  const elements = {
    'mobius-public-host': { textContent: JSON.stringify({
      appId: 7, token: 'public-token', version: '1', appInstance: 'nonce', capabilityContract: {},
    }) },
    app: { contentWindow: frameWindow, addEventListener() {} },
  }
  const requested = []
  let sequence = 0
  const bridgeCall = (method, args) => new Promise((resolve, reject) => {
    const requestId = `storage-${++sequence}`
    replies.set(requestId, (reply) => {
      replies.delete(requestId)
      if (reply.ok) resolve(reply.result)
      else reject(Object.assign(new Error(reply.error.message), { code: reply.error.code }))
    })
    const data = structuredClone({ type: 'moebius:storage-rpc', requestId, method, args })
    for (const listener of hostListeners) listener({ source: frameWindow, origin: 'null', data })
  })
  const saved = Object.fromEntries(['window', 'document', 'fetch', 'indexedDB']
    .map(key => [key, globalThis[key]]))
  Object.assign(globalThis, {
    // One page hosts both sides here: the host listener and an opaque app
    // frame whose IndexedDB is denied and whose storage bridge is present.
    window: {
      location: { origin: 'https://mobius.test', reload() {} },
      addEventListener(type, listener) { if (type === 'message') hostListeners.push(listener) },
      removeEventListener() {},
      __mobiusStorageBridgeCall: bridgeCall,
    },
    document: {
      visibilityState: 'visible',
      addEventListener() {},
      removeEventListener() {},
      getElementById: id => elements[id] || { textContent: '', className: '' },
    },
    async fetch(url) {
      requested.push(url)
      const page = pages[new URL(url, 'https://mobius.test').searchParams.get('cursor') || '']
      if (!page) return { ok: false, status: 503, json: async () => null }
      return { ok: true, status: 200, json: async () => page }
    },
    indexedDB: { open() { throw Object.assign(new Error('denied'), { name: 'SecurityError' }) } },
  })
  try {
    await import(`../../publicHost/index.js?case=${Math.random()}`)
    const { makeStorage } = await import('../../runtime/storage.js')
    await run(makeStorage({
      appId: 7, appInstanceId: 'nonce', getToken: async () => null, isOnline: () => true,
    }), requested, { bridgeCall, posted })
  } finally {
    Object.assign(globalThis, saved)
  }
}

test('a published app lists its public storage through the public host', async () => {
  const entry = name => ({ name, path: `public/${name}`, type: 'file' })
  await withPublicHost({
    '': { entries: [entry('a.json')], next_cursor: 'next' },
    next: { entries: [entry('b.json')], next_cursor: null },
  }, async (storage) => {
    assert.deepEqual((await storage.list('public')).map(item => item.name), ['a.json', 'b.json'])
    const status = await storage.listWithStatus('public')
    assert.equal(status.complete, true)
    assert.equal(status.source, 'server')
  })

  // A walk that loses a later page is never presented as the whole collection.
  await withPublicHost({
    '': { entries: [entry('a.json')], next_cursor: 'next' },
  }, async (storage) => {
    const status = await storage.listWithStatus('public')
    assert.deepEqual(status.entries.map(item => item.name), ['a.json'])
    assert.equal(status.complete, false)
  })
})

test('the public host sends a storage name as the path the server decodes once', async () => {
  await withPublicHost({ '': { value: 1 } }, async (storage, requested) => {
    await storage.get('public/Caf%C3%A9.json').catch(() => null)
    await storage.get('public/C#.json').catch(() => null)
    assert.deepEqual(requested, [
      '/api/public-storage/public/Caf%C3%A9.json',
      '/api/public-storage/public/C%23.json',
    ])
  })
})

test('the public host labels its subscription snapshot as a read', async () => {
  await withPublicHost({ '': { n: 1 } }, async (_storage, _requested, { bridgeCall, posted }) => {
    assert.equal(await bridgeCall('subscribe', ['sub-1', 'public/a.json', 'json']), true)
    for (let i = 0; i < 20 && !posted.some(m => m.type === 'moebius:storage-change'); i++) {
      await new Promise(resolve => setTimeout(resolve, 0))
    }
    const change = posted.find(m => m.type === 'moebius:storage-change')
    assert.equal(change.subscriptionId, 'sub-1')
    assert.equal(change.origin, 'read')
  })
})
