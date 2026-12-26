import test from 'node:test'
import assert from 'node:assert/strict'

import {
  APP_ASSETS_CACHE,
  APP_ASSETS_MAX_ENTRIES,
  cachesToDeleteOnLogout,
  ESM_CACHE,
  OFFLINE_APPS_CACHE,
  SHELL_DOCUMENT_POLICY_REVISION,
  STANDALONE_APPS_CACHE,
  VENDOR_CACHE,
  appCodeCacheKey,
  appCodeRequestMayBeStored,
  appCodeStoreAction,
  entriesToTrim,
  isAppCodeRoute,
  isPinnableProxyResponse,
  PROXY_PINNED_CACHE,
  proxyCacheLane,
  packagedAssetCacheLane,
  isCacheableAppAssetResponse,
  hasOpaqueEmbedSandbox,
  isCacheableOpaqueEmbedDocument,
  isImmutableAppAsset,
  isPackagedAppAsset,
  isOpaqueFramePublicAssetPath,
  packagedAppAssetCacheKey,
  isStaleRuntimeCache,
  shouldServeCacheFirst,
  supersededVersionKeys,
  withOpaqueFramePublicAssetCors,
} from '../../sw-cache-policy.js'

test('shell document policy revision is explicit so a policy-only change ships a new worker', () => {
  // A shell/edge document-policy change with no asset change must still produce
  // byte-different sw.js so installed clients get a new install event and run
  // documentPolicyChanged(). This constant is that trigger; bump it per change.
  assert.equal(SHELL_DOCUMENT_POLICY_REVISION, '2026-08-17-edge-wasm-shell-v1')
})

test('logout clears owner runtime caches without deleting the installed shell', () => {
  assert.deepEqual(cachesToDeleteOnLogout([
    'mobius-shell-data',
    OFFLINE_APPS_CACHE,
    'mobius-proxy',
    'workbox-precache-v2-https://mobius.test/',
    'unrelated-cache',
  ]), [
    'mobius-shell-data',
    OFFLINE_APPS_CACHE,
    'mobius-proxy',
  ])
})

test('runtime cache cleanup keeps current cache names', () => {
  for (const name of [
    VENDOR_CACHE,
    ESM_CACHE,
    OFFLINE_APPS_CACHE,
    STANDALONE_APPS_CACHE,
    APP_ASSETS_CACHE,
  ]) {
    assert.equal(isStaleRuntimeCache(name), false, `${name} should be kept`)
  }
})

test('runtime cache cleanup evicts old offline app caches', () => {
  assert.equal(isStaleRuntimeCache('mobius-offline-apps'), true)
  assert.equal(isStaleRuntimeCache('mobius-offline-apps-v1'), true)
  // v2 superseded by the -v3 bump (frame-rev cache-key fix). Must be evicted on
  // activate so installed PWAs drop frames cached under the pre-fix un-revved key.
  assert.equal(isStaleRuntimeCache('mobius-offline-apps-v2'), true)
  // v3 stored app-frame responses before popup escape was added to their CSP.
  // It must not survive offline/cache-first into the revised policy.
  assert.equal(isStaleRuntimeCache('mobius-offline-apps-v3'), true)
  // v4 stored frames whose connect-src was 'self'-only, which matches nothing
  // from the frame's opaque origin. Serving one cache-first would reinstate the
  // blocked-network failure on exactly the devices the fix targets.
  assert.equal(isStaleRuntimeCache('mobius-offline-apps-v4'), true)
  // v5 stored frames before the narrow WebAssembly CSP source was enabled.
  // Those response headers must not keep blocking Wasm compilation after the
  // server policy changes.
  assert.equal(isStaleRuntimeCache('mobius-offline-apps-v5'), true)
  // v6/v7 predate the WebAssembly-frame delivery; they must be evicted so a
  // device does not keep serving a cached frame whose CSP blocks Wasm.
  assert.equal(isStaleRuntimeCache('mobius-offline-apps-v6'), true)
  assert.equal(isStaleRuntimeCache('mobius-offline-apps-v7'), true)
  // v8 stored frames whose connect-src had no wss:// form, which blocks the
  // live-room WebSocket for as long as the cached frame is served.
  assert.equal(isStaleRuntimeCache('mobius-offline-apps-v8'), true)
  assert.equal(isStaleRuntimeCache(OFFLINE_APPS_CACHE), false)
  assert.equal(isStaleRuntimeCache('mobius-standalone'), true)
  assert.equal(isStaleRuntimeCache('mobius-standalone-v1'), true)
  // v2 contains the retired direct-at-owner-origin standalone document.
  assert.equal(isStaleRuntimeCache('mobius-standalone-v2'), true)
})

test('only public executable assets cross the opaque app-frame origin', () => {
  assert.equal(isOpaqueFramePublicAssetPath('/vendor/pdfjs/pdf.worker.mjs'), true)
  assert.equal(isOpaqueFramePublicAssetPath('/mobius-runtime.js'), true)
  assert.equal(isOpaqueFramePublicAssetPath('/assets/index-abc.js'), true)
  assert.equal(isOpaqueFramePublicAssetPath('/assets/index-abc.css'), true)
  assert.equal(isOpaqueFramePublicAssetPath('/vendorfoo/module.mjs'), false)
  assert.equal(isOpaqueFramePublicAssetPath('/assetsfoo/index.js'), false)
  assert.equal(isOpaqueFramePublicAssetPath('/icons/icon-192.png'), false)
})

test('cached public assets are readable from opaque app frames', async () => {
  const original = new Response('export default 1', {
    status: 200,
    headers: { 'Content-Type': 'text/javascript' },
  })
  const repaired = withOpaqueFramePublicAssetCors(original)
  assert.notEqual(repaired, original)
  assert.equal(repaired.headers.get('access-control-allow-origin'), '*')
  assert.equal(await repaired.text(), 'export default 1')

  const alreadyReadable = new Response('ok', {
    headers: { 'Access-Control-Allow-Origin': '*' },
  })
  assert.equal(withOpaqueFramePublicAssetCors(alreadyReadable), alreadyReadable)
  assert.equal(withOpaqueFramePublicAssetCors(null), null)
})

test('hashed packaged-app asset names are immutable', () => {
  assert.equal(
    isImmutableAppAsset('/app-assets/cuberun/static/js/main.8f3a2b1c.js'),
    true,
  )
  assert.equal(
    isImmutableAppAsset('/app-assets/cuberun/chunk-a1b2c3d4e5f6.js'),
    true,
  )
  // An all-alpha hex digest (deadbeef) is still a content hash.
  assert.equal(
    isImmutableAppAsset('/app-assets/cuberun/chunk.deadbeef.js'),
    true,
  )
  // Exactly 8 chars with a single alpha char at the boundary still counts.
  assert.equal(isImmutableAppAsset('/app-assets/cuberun/x.1234567a.js'), true)
  assert.equal(
    isImmutableAppAsset('/app-embeds/by-id/60/static/js/main.8f3a2b1c.js'),
    true,
  )
})

test('only controlled packaged subresources reuse ordinary by-id cache keys', () => {
  const embed = 'https://mobius.test/app-embeds/by-id/60/static/js/main.deadbeef.js'
  const ordinary = 'https://mobius.test/app-assets/by-id/60/static/js/main.deadbeef.js'
  const entry = 'https://mobius.test/app-embeds/by-id/60/index.html'
  assert.equal(isPackagedAppAsset(new URL(embed).pathname), true)
  assert.equal(packagedAppAssetCacheKey(embed, { isSubresource: true }), ordinary)
  // Documents and fetch()/XHR keep the response-sandboxed alias identity.
  assert.equal(packagedAppAssetCacheKey(entry, { isDocument: true }), entry)
  assert.equal(packagedAppAssetCacheKey(entry), entry)
  assert.equal(packagedAppAssetCacheKey(ordinary, { isSubresource: true }), ordinary)
})

test('un-hashed or non-app-asset paths are not immutable', () => {
  // index.html and plain names can be replaced in place on re-install.
  assert.equal(isImmutableAppAsset('/app-assets/cuberun/index.html'), false)
  assert.equal(isImmutableAppAsset('/app-assets/cuberun/main.js'), false)
  // A short hex-looking word is not a content hash.
  assert.equal(isImmutableAppAsset('/app-assets/cuberun/cafe.js'), false)
  // A hash in a DIRECTORY segment doesn't make the file immutable.
  assert.equal(
    isImmutableAppAsset('/app-assets/cuberun/a1b2c3d4e5f6aa/main.js'),
    false,
  )
  // Other routes never match, hash or not.
  assert.equal(isImmutableAppAsset('/vendor/main.8f3a2b1c.js'), false)
})

test('all-digit version segments are NOT immutable (alpha-hex required)', () => {
  // The all-digit false-positive: a version number or timestamp in the
  // filename is reused across re-installs, so it must revalidate — caching
  // it forever pins a stale build. >=1 alpha hex char (a-f) is required.
  assert.equal(isImmutableAppAsset('/app-assets/cuberun/main.12345678.js'), false)
  assert.equal(isImmutableAppAsset('/app-assets/cuberun/app.20260612.js'), false)
  assert.equal(isImmutableAppAsset('/app-assets/cuberun/logo.00000000.png'), false)
  assert.equal(isImmutableAppAsset('/app-assets/cuberun/v1.99999999.css'), false)
  // A 7-char hex run is too short even WITH an alpha char.
  assert.equal(isImmutableAppAsset('/app-assets/cuberun/x.123456a.js'), false)
})

const res = (status, type) => ({
  status,
  headers: { get: () => type },
})

const documentRes = (status, type, csp) => ({
  status,
  headers: { get: name => name === 'content-type' ? type : csp },
})

test('opaque embed documents cache only with the response sandbox intact', () => {
  assert.equal(isCacheableOpaqueEmbedDocument(documentRes(
    200, 'text/html; charset=utf-8', "sandbox allow-scripts; default-src 'self'",
  )), true)
  assert.equal(isCacheableOpaqueEmbedDocument(documentRes(
    200, 'text/html', "sandbox allow-scripts allow-same-origin",
  )), false)
  assert.equal(isCacheableOpaqueEmbedDocument(documentRes(
    200, 'text/html', "default-src 'self'",
  )), false)
  assert.equal(isCacheableOpaqueEmbedDocument(documentRes(
    404, 'text/html', 'sandbox allow-scripts',
  )), false)
  assert.equal(hasOpaqueEmbedSandbox(documentRes(
    200, 'application/javascript', 'sandbox allow-scripts',
  )), true)
  assert.equal(hasOpaqueEmbedSandbox(documentRes(
    200, 'application/javascript', "default-src 'self'",
  )), false)
})

test('app-code route matches frame and module for any app id', () => {
  assert.equal(isAppCodeRoute('/api/apps/1/frame'), true)
  assert.equal(isAppCodeRoute('/api/apps/1/module'), true)
  assert.equal(isAppCodeRoute('/api/apps/4203/module'), true)
  assert.equal(isAppCodeRoute('/api/apps/1/page-code'), true)
})

test('app-code route rejects everything else', () => {
  // Other per-app endpoints must keep their network-only behavior.
  assert.equal(isAppCodeRoute('/api/apps/1/validate'), false)
  assert.equal(isAppCodeRoute('/api/apps/1'), false)
  // Non-numeric ids and nested paths never match.
  assert.equal(isAppCodeRoute('/api/apps/abc/frame'), false)
  assert.equal(isAppCodeRoute('/api/apps/1/frame/extra'), false)
  // Standalone navigations go through the gated route, not this one.
  assert.equal(isAppCodeRoute('/apps/notes/'), false)
})

test('install handoff fields normalize to one pass-free app cache key', () => {
  const carried = `${O}/apps/notes/?install=1&pass=opaque&token=owner&_=retry&v=4`
  assert.equal(appCodeCacheKey(carried), `${O}/apps/notes/?v=4`)
  assert.equal(appCodeRequestMayBeStored(carried), false)
  assert.equal(
    appCodeRequestMayBeStored(`${O}/apps/notes/?install=1&v=4`),
    true,
  )
})

test('ungated frame/module reads store every 200', () => {
  // Loading speed must not depend on the offline_capable flag: a 200
  // without the X-Mobius-Offline header is stored all the same.
  assert.equal(appCodeStoreAction(200, '1', false), 'store')
  assert.equal(appCodeStoreAction(200, null, false), 'store')
})

test('gated standalone navigations keep the offline_capable contract', () => {
  assert.equal(appCodeStoreAction(200, '1', true), 'store')
  // A 200 WITHOUT the header purges: the app was toggled
  // offline_capable off and the stale entry must self-heal away.
  assert.equal(appCodeStoreAction(200, null, true), 'purge')
})

test('only versioned frame and module routes serve cache-first', () => {
  assert.equal(shouldServeCacheFirst(true, false), true)
  assert.equal(shouldServeCacheFirst(false, false), false)
  // A standalone document keeps a stable URL across app revisions, so its
  // cached response is only a network-failure fallback.
  assert.equal(shouldServeCacheFirst(true, true), false)
  assert.equal(shouldServeCacheFirst(false, true), false)
})

test('non-200 responses are never stored or purged', () => {
  // 304s have no body; 4xx/5xx must not evict a known-good entry —
  // shouldFallBackToCacheOnError owns what the page sees instead.
  for (const gated of [false, true]) {
    assert.equal(appCodeStoreAction(304, '1', gated), 'ignore')
    assert.equal(appCodeStoreAction(404, '1', gated), 'ignore')
    assert.equal(appCodeStoreAction(500, '1', gated), 'ignore')
  }
})

test('immutable app-asset cache refuses non-200 and HTML bodies', () => {
  // Models/textures/fonts/audio are all fine — only a document body at a
  // hashed URL (fallback/error page) is the poisoning class.
  assert.equal(
    isCacheableAppAssetResponse(res(200, 'model/gltf-binary')), true,
  )
  assert.equal(
    isCacheableAppAssetResponse(res(200, 'application/octet-stream')), true,
  )
  assert.equal(isCacheableAppAssetResponse(res(200, 'text/html')), false)
  assert.equal(
    isCacheableAppAssetResponse(res(304, 'application/octet-stream')), false,
  )
  assert.equal(isCacheableAppAssetResponse(null), false)
})

const O = 'https://app.example.com'

test('supersededVersionKeys evicts prior versions of the same route', () => {
  const stored = `${O}/api/apps/7/module?v=200`
  const keys = [
    `${O}/api/apps/7/module?v=100`,   // older version of THIS route → evict
    `${O}/api/apps/7/module?v=150`,   // another older version → evict
    stored,                           // the just-stored key → keep
    `${O}/api/apps/7/frame?v=100`,    // different route type → keep
    `${O}/api/apps/8/module?v=100`,   // different app id → keep
  ]
  const out = supersededVersionKeys(stored, keys)
  assert.deepEqual(out.sort(), [
    `${O}/api/apps/7/module?v=100`,
    `${O}/api/apps/7/module?v=150`,
  ].sort())
})

test('supersededVersionKeys never evicts the stored key itself', () => {
  const stored = `${O}/api/apps/7/module?v=200`
  assert.deepEqual(supersededVersionKeys(stored, [stored]), [])
})

test('supersededVersionKeys treats a missing v as a distinct version', () => {
  // A legacy un-versioned entry for the same route is also superseded.
  const stored = `${O}/api/apps/7/module?v=200`
  assert.deepEqual(
    supersededVersionKeys(stored, [`${O}/api/apps/7/module`]),
    [`${O}/api/apps/7/module`],
  )
  // Conversely, storing the un-versioned key evicts the versioned ones.
  const storedBare = `${O}/api/apps/7/module`
  assert.deepEqual(
    supersededVersionKeys(storedBare, [`${O}/api/apps/7/module?v=200`]),
    [`${O}/api/apps/7/module?v=200`],
  )
})

test('supersededVersionKeys ignores a different origin', () => {
  const stored = `${O}/api/apps/7/module?v=200`
  const other = 'https://evil.example.com/api/apps/7/module?v=100'
  assert.deepEqual(supersededVersionKeys(stored, [other]), [])
})

test('supersededVersionKeys is robust to bad inputs', () => {
  // A non-URL stored key returns nothing rather than throwing.
  assert.deepEqual(supersededVersionKeys('not a url', []), [])
  // A non-URL entry in the list is skipped, not fatal.
  const stored = `${O}/api/apps/7/module?v=200`
  assert.deepEqual(
    supersededVersionKeys(stored, ['::::', `${O}/api/apps/7/module?v=1`]),
    [`${O}/api/apps/7/module?v=1`],
  )
  assert.deepEqual(supersededVersionKeys(stored, undefined), [])
})

test('entriesToTrim returns the oldest keys over the cap', () => {
  const keys = ['a', 'b', 'c', 'd', 'e']
  // Oldest-first (insertion order): trimming to 3 drops the first two.
  assert.deepEqual(entriesToTrim(keys, 3), ['a', 'b'])
})

test('entriesToTrim returns nothing at or under the cap', () => {
  assert.deepEqual(entriesToTrim(['a', 'b'], 3), [])
  assert.deepEqual(entriesToTrim(['a', 'b', 'c'], 3), [])
  assert.deepEqual(entriesToTrim([], 3), [])
})

test('entriesToTrim guards a non-positive cap and missing list', () => {
  // A zero/negative cap is treated as "no trim" rather than wiping everything.
  assert.deepEqual(entriesToTrim(['a', 'b'], 0), [])
  assert.deepEqual(entriesToTrim(['a', 'b'], -1), [])
  assert.deepEqual(entriesToTrim(undefined, 3), [])
})

test('APP_ASSETS_MAX_ENTRIES is a sane positive cap', () => {
  assert.equal(typeof APP_ASSETS_MAX_ENTRIES, 'number')
  assert.ok(APP_ASSETS_MAX_ENTRIES > 0)
})


test('authoritative shell reads bypass offline fallback while ordinary reads keep it', async () => {
  const { requiresLiveShellList } = await import('../../sw-cache-policy.js')
  for (const path of ['/api/chats', '/api/apps/']) {
    const url = `https://mobius.test${path}`
    assert.equal(requiresLiveShellList(new Request(url)), false)
    assert.equal(requiresLiveShellList(new Request(url, { cache: 'no-store' })), true)
  }
  assert.equal(requiresLiveShellList(new Request('https://mobius.test/api/theme', { cache: 'no-store' })), false)
})

test('shared-browser reads are marked for a network-only service-worker lane', async () => {
  const { isSharedBrowserRequest, isShellListUrl } = await import('../../sw-cache-policy.js')
  const guest = new Request('https://mobius.test/api/chats?shared_browser=1', {
    headers: { 'X-Mobius-Shared-Browser': '1' },
  })
  assert.equal(isSharedBrowserRequest(guest), true)
  assert.equal(isShellListUrl(new URL(guest.url)), false)
  assert.equal(isSharedBrowserRequest(new Request('https://mobius.test/api/chats')), false)
})

test('scoped chat row reads never enter the offline shell-list cache', async () => {
  const { isShellListUrl, requiresLiveShellList } = await import('../../sw-cache-policy.js')
  assert.equal(isShellListUrl(new URL('https://mobius.test/api/chats')), true)
  const scoped = 'https://mobius.test/api/chats?ids=a&ids=b'
  assert.equal(isShellListUrl(new URL(scoped)), false)
  assert.equal(requiresLiveShellList(new Request(scoped, { cache: 'no-store' })), false)
})

test('proxied third-party assets are cached for subresources but never answer a navigation', () => {
  const origin = 'https://mobius.example'
  const svg = new URL(`${origin}/api/proxy?url=${encodeURIComponent('https://evil.example/x.svg')}`)
  const favicon = new URL(`${origin}/api/proxy/favicon?url=https%3A%2F%2Fevil.example%2F`)
  const json = new URL(`${origin}/api/proxy?url=${encodeURIComponent('https://api.example/data')}`)
  assert.equal(proxyCacheLane(svg, { mode: 'no-cors' }, origin), 'revalidate')
  assert.equal(proxyCacheLane(favicon, { mode: 'cors' }, origin), 'revalidate')
  assert.equal(proxyCacheLane(json, { mode: 'cors' }, origin), null)
  assert.equal(proxyCacheLane(svg, { mode: 'navigate' }, origin), null)
  assert.equal(proxyCacheLane(favicon, { mode: 'navigate' }, origin), null)
  assert.equal(proxyCacheLane(svg, { mode: 'no-cors' }, 'https://other.example'), null)
})

test('commit-pinned proxied images are served cache-first; branch-relative ones still revalidate', () => {
  const origin = 'https://mobius.example'
  const commit = '0123456789abcdef0123456789abcdef01234567'
  const proxied = (target, extra = '') =>
    new URL(`${origin}/api/proxy?url=${encodeURIComponent(target)}${extra}`)
  const lane = (target, extra, request = { mode: 'cors' }) =>
    proxyCacheLane(proxied(target, extra), request, origin)
  const raw = 'https://raw.githubusercontent.com/mobius-os/app-voice'

  assert.equal(lane(`${raw}/${commit}/icon.png`), 'immutable')
  // The requested width is part of the URL, so each size is its own entry.
  assert.equal(lane(`${raw}/${commit}/media/banner.JPG`, '&w=1200'), 'immutable')
  assert.equal(lane(`${raw}/main/icon.png`), 'revalidate')
  assert.equal(lane(`${raw}/${commit.slice(1)}/icon.png`), 'revalidate')
  // The server pins lowercase hex only; predicting more would make it network-only.
  assert.equal(lane(`${raw}/${commit.toUpperCase()}/icon.png`), 'revalidate')
  assert.equal(lane(`${raw}/${commit}/mobius.json`), null)
  assert.equal(lane(`http://raw.githubusercontent.com/mobius-os/app-voice/${commit}/icon.png`), 'revalidate')
  assert.equal(lane(`https://raw.githubusercontent.com.evil.example/a/b/${commit}/icon.png`), 'revalidate')
  assert.equal(lane(`https://github.com/mobius-os/app-voice/${commit}/icon.png`), 'revalidate')
  assert.equal(lane(`${raw}/${commit}/icon.png`, '', { mode: 'navigate' }), null)
  assert.equal(
    proxyCacheLane(proxied(`${raw}/${commit}/icon.png`), { mode: 'cors' }, 'https://other.example'),
    null,
  )
})

test('only complete responses the server marked immutable enter the pinned proxy cache', () => {
  const response = (status, cacheControl) =>
    new Response(status === 304 ? null : 'x', {
      status,
      headers: cacheControl ? { 'cache-control': cacheControl } : {},
    })
  assert.equal(isPinnableProxyResponse(response(200, 'private, max-age=31536000, immutable')), true)
  assert.equal(isPinnableProxyResponse(response(200, 'private, max-age=299')), false)
  assert.equal(isPinnableProxyResponse(response(200, 'no-store')), false)
  assert.equal(isPinnableProxyResponse(response(200, 'private, x-not-immutable')), false)
  assert.equal(isPinnableProxyResponse(response(200)), false)
  assert.equal(isPinnableProxyResponse(response(404, 'private, max-age=31536000, immutable')), false)
  assert.equal(isPinnableProxyResponse(undefined), false)
})

test('the pinned proxy cache survives activation, a renamed version does not, and logout clears it', () => {
  assert.equal(isStaleRuntimeCache(PROXY_PINNED_CACHE), false)
  // Bumping the version is how a changed downscaled rendition reaches clients.
  assert.equal(isStaleRuntimeCache('mobius-proxy-pinned'), true)
  assert.equal(isStaleRuntimeCache('mobius-proxy-pinned-v0'), true)
  assert.equal(isStaleRuntimeCache('mobius-proxy'), false)
  assert.deepEqual(cachesToDeleteOnLogout([PROXY_PINNED_CACHE]), [PROXY_PINNED_CACHE])
})

test('packaged-asset navigations are served from cache only for sandboxed /app-embeds documents', () => {
  // /app-assets bytes are inert subresources. A navigation must reach the
  // server's fresh inert response, never a copy stored under an older policy.
  const origin = 'https://mobius.example'
  const lane = (path, request) => packagedAssetCacheLane(new URL(`${origin}${path}`), request, origin)
  const navigate = { mode: 'navigate', destination: 'document', headers: new Headers() }
  const frame = { mode: 'navigate', destination: 'iframe', headers: new Headers() }
  const image = { mode: 'no-cors', destination: 'image', headers: new Headers() }
  assert.equal(lane('/app-assets/app/x.html', navigate), null)
  assert.equal(lane('/app-assets/app/x.svg', frame), null)
  assert.equal(lane('/app-assets/app/main.8f3a2b1c.js', navigate), null)
  assert.equal(lane('/app-assets/app/x.svg', image), 'revalidate')
  assert.equal(lane('/app-assets/app/main.8f3a2b1c.js', image), 'immutable')
  assert.equal(lane('/app-embeds/by-id/1/index.html', frame), 'revalidate')
  assert.equal(lane('/app-embeds/by-id/1/main.8f3a2b1c.js', frame), 'revalidate')
  assert.equal(lane('/app-embeds/by-id/1/main.8f3a2b1c.js', image), 'immutable')
  assert.equal(lane('/app-assets/app/x.svg', { ...image, headers: new Headers({ range: 'bytes=0-0' }) }), null)
  assert.equal(packagedAssetCacheLane(new URL('https://other.example/app-assets/app/x.svg'), image, origin), null)
})
