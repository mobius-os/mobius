/** Installs the real worker beside an outgoing generation, as an update does. */
import { test } from 'node:test'
import assert from 'node:assert/strict'

const ORIGIN = 'https://mobius.test'
const POLICY = { 'content-security-policy': "default-src 'self'" }
const document = (body, headers = POLICY) => new Response(body, { headers })

function fakeCaches() {
  const stores = new Map()
  const key = request => new URL(typeof request === 'string' ? request : request.url, ORIGIN).href
  const open = async name => {
    if (!stores.has(name)) stores.set(name, new Map())
    const store = stores.get(name)
    return {
      keys: async () => [...store.keys()].map(url => new Request(url)),
      match: async request => store.get(key(request))?.clone(),
      put: async (request, response) => { store.set(key(request), response) },
      delete: async request => store.delete(key(request)),
    }
  }
  return {
    open,
    keys: async () => [...stores.keys()],
    match: async (request, { ignoreSearch = false } = {}) => {
      const address = url => (ignoreSearch ? url.split('?')[0] : url)
      for (const store of stores.values()) {
        for (const [url, response] of store) {
          if (address(url) === address(key(request))) return response.clone()
        }
      }
    },
  }
}

test('installing an update leaves the outgoing offline page as it was', async () => {
  const listeners = {}
  const pending = []
  let tookOver = false
  const caches = fakeCaches()
  const precache = await caches.open(`workbox-precache-v2-${ORIGIN}/`)
  const outgoingPage = `${ORIGIN}/index.html?__WB_REVISION__=old`
  await precache.put(outgoingPage, document('old page, old bundle'))

  process.env.NODE_ENV = 'production'
  class ExtendableEvent extends Event { waitUntil(promise) { pending.push(promise) } }
  Object.assign(globalThis, {
    self: globalThis,
    caches,
    ExtendableEvent,
    FetchEvent: class extends ExtendableEvent {},
    location: new URL(`${ORIGIN}/sw.js`),
    registration: { scope: `${ORIGIN}/`, active: {} },
    clients: {},
    skipWaiting: async () => { tookOver = true },
    addEventListener: (type, listener) => { (listeners[type] ||= []).push(listener) },
    fetch: async () => document('new page, new bundle'),
    __WB_MANIFEST: [{ url: 'index.html', revision: 'new' }],
    Request: class extends Request {
      constructor(input, init) { super(typeof input === 'string' ? new URL(input, ORIGIN) : input, init) }
    },
  })
  await import('../../sw.js')
  const event = new ExtendableEvent('install')
  for (const listener of listeners.install) listener(event)
  for (let settled = 0; settled < pending.length; settled += 1) await pending[settled]

  assert.equal(await (await precache.match(outgoingPage)).text(), 'old page, old bundle')
  assert.equal(
    await (await precache.match(`${ORIGIN}/index.html?__WB_REVISION__=new`)).text(),
    'new page, new bundle',
  )
  assert.equal(tookOver, false, 'an unchanged policy keeps the update waiting')
})
