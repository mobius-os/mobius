// A result's shared saves (ArtifactWorkspace's WebsitePreview): the same path
// grammar as the browser-private preview store, a refused save is never
// acknowledged, a failed load is never silently replaced by browser-only
// saves, and this browser's earlier saves move to the project only when the
// person asks.
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { runInNewContext } from 'node:vm'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { HOOK_SHIM, elementsOf, flush, shimHooksFor, withRefs } from './componentHooksHarness.mjs'
import {
  applySharedSavesRequest,
  copyPrivateSaves,
  dismissPrivateSavesOffer,
  privateSavesOffer,
  safeProjectHtmlDocument,
} from '../projectPreview.js'
import { applyProjectPreviewStorageRequest, projectPreviewStorageKey } from '../projectPreviewStorage.js'

const CLIENT_STUB = 'export const api = globalThis.__artifactSavesApi; export const BASE = ""; export const jsonOrThrow = response => response.json()'
const hooks = shimHooksFor({
  '/components/Projects/ArtifactWorkspace.jsx?hooks': { '../../api/client.js': CLIENT_STUB },
})
const vite = await createSsrRenderServer({ plugins: [hooks] })
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
globalThis.__artifactSavesApi = { projects: {} }
const {
  WebsitePreview, SharedSavesUnavailable, PrivateSavesOffer, loadResultSaves,
} = await vite.ssrLoadModule('/src/components/Projects/ArtifactWorkspace.jsx?hooks')
const plain = await vite.ssrLoadModule('/src/components/Projects/ArtifactWorkspace.jsx')
after(() => vite.close())
afterEach(() => { delete globalThis.localStorage })

function memoryStorage(initial = {}) {
  const items = new Map(Object.entries(initial))
  return {
    getItem: key => (items.has(key) ? items.get(key) : null),
    setItem: (key, value) => { items.set(key, String(value)) },
    removeItem: key => { items.delete(key) },
    items,
  }
}

const json = (status, body) => ({ ok: status < 300, status, json: async () => body })

function fakeApi({ data }) {
  const calls = []
  const api = {
    calls,
    projects: {
      artifactOutput: async () => ({ ok: true, status: 200, text: async () => '<h1>Game</h1>' }),
      artifactData: async () => { calls.push(['read']); return data() },
      putArtifactData: async (_project, _artifact, path, value) => { calls.push(['put', path, value]); return json(204) },
      deleteArtifactData: async (_project, _artifact, path) => { calls.push(['delete', path]); return json(204) },
    },
  }
  Object.assign(globalThis.__artifactSavesApi.projects, api.projects)
  return api
}

async function settle() {
  for (let turn = 0; turn < 10; turn += 1) await flush()
}

function openPreview(props = {}) {
  const view = renderHook(() => withRefs(WebsitePreview({
    projectId: 'p', artifactId: 'game', sourcePath: 'index.html', entryPath: 'index.html',
    version: 'v1', name: 'Game', thumbnail: false, saves: true, ...props,
  })))
  const elements = () => elementsOf(view.result.current)
  const text = node => (Array.isArray(node) ? node.map(text).join('')
    : node && typeof node === 'object' ? text(node.props?.children) : node == null || node === false ? '' : String(node))
  return {
    view,
    elements,
    button: label => elements().find(element => element.type === 'button' && text(element.props.children) === label),
    frame: () => elements().find(element => element.props?.srcDoc !== undefined),
    unavailable: () => elements().find(element => element.type === SharedSavesUnavailable),
    offer: () => elements().find(element => element.type === PrivateSavesOffer),
    text: () => text(view.result.current),
  }
}

test('shared saves take exactly the paths browser-private preview storage takes', async () => {
  const saved = []
  const store = { save: async (path, value) => saved.push([path, value]), remove: async () => {} }
  const paths = ['slots/one.json', 'Slot 2', 'a//b', './x', 'ñandú/𝒜', '@me+you', 'x'.repeat(200),
    '', '/abs', '../up', 'a/../b', 'back\\slash', 'q?x', 'dino 🦖', 'x'.repeat(201)]
  for (const path of paths) {
    let local = true
    try {
      applyProjectPreviewStorageRequest(memoryStorage(), 'k', { method: 'set', path, value: 1 })
    } catch { local = false }
    const shared = await applySharedSavesRequest(store, {}, { method: 'set', path, value: 1 }).then(() => true, () => false)
    assert.equal(shared, local, path)
  }
  assert.deepEqual(saved.map(([path]) => path), paths.filter((_path, index) => index < 7))
})

test('a save the server refuses rejects the page request and leaves the snapshot alone', async () => {
  const values = { 'slots/one.json': { progress: 10 } }
  const store = { save: async () => { throw new Error('Saving failed (503).') }, remove: async () => {} }
  await assert.rejects(
    applySharedSavesRequest(store, values, { method: 'set', path: 'slots/one.json', value: { progress: 25 } }),
    /Saving failed \(503\)/,
  )
  assert.deepEqual(values, { 'slots/one.json': { progress: 10 } })
  assert.deepEqual(await applySharedSavesRequest(store, values, { method: 'list', path: 'slots/' }), ['slots/one.json'])
})

test('the page reads back only what was kept after a refused save', async () => {
  const html = safeProjectHtmlDocument('<p>game</p>', 'personal', { progress: 10 })
  const script = html.match(/<script data-mobius-project-preview-runtime>([\s\S]*?)<\/script>/)[1]
  const posted = []
  const parent = { postMessage: message => posted.push(message) }
  const listeners = new Map()
  const window = {}
  runInNewContext(script, {
    parent, window, Map, Promise, setTimeout, clearTimeout, Object,
    addEventListener: (type, fn) => listeners.set(type, fn), dispatchEvent() {}, CustomEvent: class {},
  })
  const deliver = data => listeners.get('message')({ source: parent, data })
  deliver({ type: 'mobius:project-preview-storage-connected' })
  const storage = window.mobius.storage

  const refused = storage.set('progress', 25)
  assert.equal(storage.peek('progress'), 25)
  deliver({ type: 'mobius:project-preview-storage-result', requestId: posted.at(-1).requestId, error: 'Saving failed (503).' })
  await assert.rejects(refused, /Saving failed/)
  assert.equal(storage.peek('progress'), 10)

  const kept = storage.set('progress', 30)
  deliver({ type: 'mobius:project-preview-storage-result', requestId: posted.at(-1).requestId, value: 30 })
  assert.equal(await kept, 30)
  assert.equal(storage.peek('progress'), 30)
})

test('loading shared saves rejects on a failed read, and a refused save rejects', async () => {
  let reply = () => json(503, { detail: 'Service unavailable' })
  fakeApi({ data: () => reply() })
  await assert.rejects(loadResultSaves('p', 'game'), /Service unavailable/)
  reply = () => json(200, { values: { 'slots/one.json': 1 } })
  const store = await loadResultSaves('p', 'game')
  assert.deepEqual(store.values, { 'slots/one.json': 1 })
  globalThis.__artifactSavesApi.projects.putArtifactData = async () => json(503, {})
  await assert.rejects(store.save('slots/one.json', 2), /Saving failed \(503\)/)
})

test('when shared saves cannot load, the page waits for Retry or an explicit device-only choice', async () => {
  let reply = () => json(503, { detail: 'Service unavailable' })
  fakeApi({ data: () => reply() })
  const preview = openPreview()
  await settle()

  assert.equal(preview.frame(), undefined)
  assert.equal(preview.unavailable().props.message, 'Service unavailable')

  reply = () => json(200, { values: { progress: 10 } })
  preview.unavailable().props.onRetry()
  await settle()
  assert.equal(preview.unavailable(), undefined)
  assert.equal(preview.frame().props.savedStore.values.progress, 10)
  assert.match(preview.frame().props.srcDoc, /"progress":10/)

  reply = () => json(503, {})
  preview.button('Reload').props.onClick()
  await settle()
  assert.equal(preview.frame(), undefined)
  preview.unavailable().props.onPlayOnDevice()
  await settle()
  assert.equal(preview.frame().props.savedStore, null)
  assert.match(preview.text(), /Saves stay on this device only/)

  reply = () => json(200, { values: { progress: 10 } })
  preview.button('Use shared saves').props.onClick()
  await settle()
  assert.equal(preview.frame().props.savedStore.values.progress, 10)
})

test('the unavailable state names both choices plainly', () => {
  const markup = renderToStaticMarkup(React.createElement(plain.SharedSavesUnavailable, {
    message: 'The shared saves could not load (503).', onRetry() {}, onPlayOnDevice() {},
  }))
  assert.match(markup, /role="alert"/)
  assert.match(markup, /Couldn’t load the shared saves/)
  assert.match(markup, /<button type="button">Retry<\/button>/)
  assert.match(markup, /<button type="button">Play with saves on this device only<\/button>/)
  assert.match(markup, /won’t be shared/)
})

test('saves earlier kept in this browser are offered, copied only on request, and the offer is remembered', async () => {
  const key = projectPreviewStorageKey('p', 'index.html')
  globalThis.localStorage = memoryStorage({ [key]: JSON.stringify({ 'slots/one.json': { progress: 25 }, best: 7 }) })
  const calls = fakeApi({ data: () => json(200, { values: { best: 3 } }) }).calls
  const preview = openPreview()
  await settle()

  assert.equal(preview.offer().props.count, 2)
  assert.equal(preview.offer().props.replaced, 1)
  assert.match(renderToStaticMarkup(React.createElement(plain.PrivateSavesOffer, preview.offer().props)),
    /2 saves from this browser aren’t shared\. Copy them to the project\? This replaces a shared save with the same name\./)
  assert.deepEqual(calls.filter(([kind]) => kind === 'put'), [])
  const frameKey = preview.frame().key

  await preview.offer().props.onCopy()
  await settle()
  assert.deepEqual(calls.filter(([kind]) => kind === 'put'), [['put', 'best', 7], ['put', 'slots/one.json', { progress: 25 }]])
  assert.notEqual(preview.frame().key, frameKey)
  assert.equal(preview.offer(), undefined)
  // The browser keeps its own copies; the offer stays answered.
  assert.equal(privateSavesOffer(globalThis.localStorage, key), null)
  assert.ok(globalThis.localStorage.getItem(key))
})

test('a dismissed offer stays away and nothing is copied', async () => {
  const key = projectPreviewStorageKey('p', 'index.html')
  globalThis.localStorage = memoryStorage({ [key]: JSON.stringify({ best: 7 }) })
  const calls = fakeApi({ data: () => json(200, { values: {} }) }).calls
  const preview = openPreview()
  await settle()
  preview.offer().props.onDismiss()
  await settle()
  assert.equal(preview.offer(), undefined)
  preview.button('Reload').props.onClick()
  await settle()
  assert.equal(preview.offer(), undefined)
  assert.deepEqual(calls.filter(([kind]) => kind === 'put'), [])
})

test('one who only views never sees the offer', async () => {
  const key = projectPreviewStorageKey('p', 'index.html')
  globalThis.localStorage = memoryStorage({ [key]: JSON.stringify({ best: 7 }) })
  const calls = fakeApi({ data: () => json(200, { values: {} }) }).calls
  const preview = openPreview({ saves: false })
  await settle()
  assert.equal(preview.offer(), undefined)
  assert.equal(preview.frame().props.savedStore, null)
  assert.deepEqual(calls, [])
})

test('a dismissed offer returns only when this browser holds different saves', () => {
  const key = projectPreviewStorageKey('p', 'index.html')
  const storage = memoryStorage({ [key]: JSON.stringify({ best: 7 }) })
  const offer = privateSavesOffer(storage, key)
  assert.deepEqual(offer.paths, ['best'])
  dismissPrivateSavesOffer(storage, key, offer.signature)
  assert.equal(privateSavesOffer(storage, key), null)
  storage.setItem(key, JSON.stringify({ best: 9 }))
  assert.deepEqual(privateSavesOffer(storage, key).paths, ['best'])
  assert.equal(privateSavesOffer(memoryStorage(), key), null)
  assert.equal(privateSavesOffer(null, key), null)
})

test('a copy stops at the first refused save', async () => {
  const key = projectPreviewStorageKey('p', 'index.html')
  const storage = memoryStorage({ [key]: JSON.stringify({ a: 1, b: 2 }) })
  const saved = []
  await assert.rejects(copyPrivateSaves(storage, key, async (path) => {
    if (path === 'b') throw new Error('Saving failed (413).')
    saved.push(path)
  }), /413/)
  assert.deepEqual(saved, ['a'])
})
