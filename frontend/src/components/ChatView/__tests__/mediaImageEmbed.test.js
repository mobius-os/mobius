/**
 * Tests for media image embedding in chat markdown.
 *
 * Verifies the full flow: MEDIA_PATH_RE regex matching, chat-id extraction,
 * and the ExpandableImage async resolution path that fetches a short-lived
 * media token (POST /api/chats/{id}/media-token) instead of leaking the
 * 30-day owner JWT into the image URL.
 *
 * Key invariants:
 *   1. Root-relative paths (/api/chats/<id>/media/<file>) match the regex.
 *   2. Absolute paths (https://host/api/chats/<id>/media/<file>) also match.
 *   3. External URLs (https://example.com/img.png) do NOT match — they render
 *      as direct <img> sources without any token.
 *   4. /uploads/ paths match alongside /media/.
 *   5. Chat IDs with hyphens (UUID4 format) are extracted correctly.
 *   6. When a media path is detected, the media token is fetched and appended
 *      as ?token=<media>. The owner JWT is never put on the URL.
 *   7. When a media path is detected, new URL(rawSrc, origin).pathname is used
 *      — so neither the hash nor query from the raw href leaks into the final
 *      URL before the token param is appended.
 *
 * These tests exercise the logic extracted from InlineContent.jsx and
 * mediaToken.js directly — no React/DOM rendering required.
 *
 * Run with:
 *   cd frontend && node --loader=./src/lib/__tests__/vite-env-loader.mjs \
 *     --test src/components/ChatView/__tests__/mediaImageEmbed.test.js
 */
import { after, test, describe } from 'node:test'
import assert from 'node:assert/strict'
import { imageDimensionsForHref, imageVarsFromDims } from '../markdown/imageDims.js'
import {
  getMediaChatId,
  privateChatImageLink,
  previewSrcForChatMedia,
} from '../markdown/mediaImageSource.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

test('only same-origin plain chat media image links enter the authenticated viewer', () => {
  const origin = 'https://mobius.example.com'
  const path = '/api/chats/d7fb94ab-0614-4c65-98ff-65ffa30483d1/media/generated-ea85ca232e98468d.png'
  const expected = { chatId: 'd7fb94ab-0614-4c65-98ff-65ffa30483d1', path }
  assert.deepEqual(privateChatImageLink(path, origin), expected)
  assert.deepEqual(privateChatImageLink(`${origin}${path}`, origin), expected)
  for (const ext of ['jpg', 'JPEG', 'webp', 'gif']) {
    const other = path.replace('.png', `.${ext}`)
    assert.deepEqual(privateChatImageLink(other, origin), { chatId: expected.chatId, path: other })
  }
  assert.deepEqual(privateChatImageLink(`/base${path}`, origin, '/base'), { chatId: expected.chatId, path: `/base${path}` })
  for (const href of [
    `https://evil.example${path}`, `//evil.example${path}`,
    `${path}?token=untrusted`, `${path}#fragment`,
    path.replace('/media/', '/uploads/'), path.replace('.png', '.svg'), path.replace('.png', '.html'),
    path.replace('/media/', '/media/%2e%2e/'),
    '/api/chats/other/messages', 'javascript:alert(1)',
  ]) assert.equal(privateChatImageLink(href, origin), null, href)
})

// ---------------------------------------------------------------------------
// Regex contract used by the shared media-image helper
// ---------------------------------------------------------------------------

const MEDIA_PATH_RE = /^(?:.*)?\/api\/chats\/([^/]+)\/(?:uploads|media)\//

// ---------------------------------------------------------------------------
// Replicate safeUrl from InlineContent.jsx (protocol allowlist check)
// ---------------------------------------------------------------------------

const SAFE_IMAGE_PROTOCOLS = new Set(['http:', 'https:'])
const FAKE_ORIGIN = 'https://mobius.example.com'

function safeUrl(href) {
  const cleaned = (href || '').trim()
  if (!cleaned) return null
  try {
    const url = new URL(cleaned, FAKE_ORIGIN)
    if (!SAFE_IMAGE_PROTOCOLS.has(url.protocol)) return null
    return cleaned
  } catch {
    return null
  }
}

// ---------------------------------------------------------------------------
// Replicate the ExpandableImage resolution logic (the useEffect body)
// ---------------------------------------------------------------------------

/**
 * Simulates ExpandableImage's async resolution for one href.
 *
 * @param {string} href            - Raw href from the markdown image token.
 * @param {Function} mockMediaToken - Mock for mediaTokenParam(chatId) → Promise<string>.
 * @param {string} [ownerToken]    - The owner JWT (should NEVER appear in output).
 * @returns {Promise<string|null>} - The resolved src (or null if invalid).
 */
async function resolveExpandableImageSrc(href, mockMediaToken, ownerToken = 'OWNER_JWT') {
  const BASE = ''  // root-mounted; same as real client.js default

  const rawSrc = safeUrl(href)
  if (!rawSrc) return null

  const mediaChatId = getMediaChatId(rawSrc)

  if (mediaChatId) {
    // Media path: fetch a short-lived media token, never the owner JWT in URL.
    const param = await mockMediaToken(mediaChatId)
    return `${BASE}${new URL(rawSrc, FAKE_ORIGIN).pathname}${param}`
  } else {
    // Non-media API path or external URL: resolve statically.
    // For non-API external URLs, return src as-is.
    if (rawSrc.startsWith('/api/') || rawSrc.startsWith(BASE + '/api/')) {
      const url = new URL(rawSrc, FAKE_ORIGIN)
      url.searchParams.set('token', ownerToken)
      return url.pathname + url.search
    }
    return rawSrc
  }
}

// ---------------------------------------------------------------------------
// 1. MEDIA_PATH_RE shape tests
// ---------------------------------------------------------------------------

describe('MEDIA_PATH_RE regex', () => {
  test('matches a root-relative /api/chats/<id>/uploads/ path', () => {
    const src = '/api/chats/abc-123/uploads/file.jpg'
    assert.ok(MEDIA_PATH_RE.test(src), 'root-relative uploads path must match')
  })

  test('matches a root-relative /api/chats/<id>/media/ path', () => {
    const src = '/api/chats/abc-123/media/shot.png'
    assert.ok(MEDIA_PATH_RE.test(src), 'root-relative media path must match')
  })

  test('matches an absolute https://host/api/chats/<id>/media/ path', () => {
    const src = 'https://mobius.example.com/api/chats/abc-123/media/img.png'
    assert.ok(MEDIA_PATH_RE.test(src), 'absolute media path must match')
  })

  test('matches an absolute https://host/api/chats/<id>/uploads/ path', () => {
    const src = 'https://mobius.example.com/api/chats/abc-123/uploads/img.png'
    assert.ok(MEDIA_PATH_RE.test(src), 'absolute uploads path must match')
  })

  test('does NOT match an external https URL with no /api/chats/ segment', () => {
    const src = 'https://example.com/image.png'
    assert.equal(MEDIA_PATH_RE.test(src), false, 'external URL must not match')
  })

  test('does NOT match a path to a different API segment', () => {
    const src = '/api/apps/123/module'
    assert.equal(MEDIA_PATH_RE.test(src), false, '/api/apps/ must not match')
  })

  test('does NOT match /api/chats/<id>/messages/ (different segment)', () => {
    const src = '/api/chats/abc-123/messages'
    assert.equal(MEDIA_PATH_RE.test(src), false, 'messages segment must not match')
  })
})

// ---------------------------------------------------------------------------
// 2. getMediaChatId extraction tests
// ---------------------------------------------------------------------------

describe('getMediaChatId', () => {
  test('extracts a plain chat ID from a root-relative path', () => {
    const id = getMediaChatId('/api/chats/mychat/media/img.png')
    assert.equal(id, 'mychat')
  })

  test('extracts a UUID4 chat ID (with hyphens) from a root-relative path', () => {
    const uuid = 'f47ac10b-58cc-4372-a567-0e02b2c3d479'
    const id = getMediaChatId(`/api/chats/${uuid}/media/shot.png`)
    assert.equal(id, uuid, 'UUID with hyphens must be extracted intact')
  })

  test('extracts chat ID from an absolute URL', () => {
    const uuid = 'f47ac10b-58cc-4372-a567-0e02b2c3d479'
    const id = getMediaChatId(`https://mobius.example.com/api/chats/${uuid}/uploads/file.jpg`)
    assert.equal(id, uuid)
  })

  test('returns null for an external URL with no media path', () => {
    assert.equal(getMediaChatId('https://example.com/img.png'), null)
  })

  test('returns null for a non-media API path', () => {
    assert.equal(getMediaChatId('/api/apps/123/module'), null)
  })

  test('extracts the correct chat ID even when filename contains hyphens', () => {
    const uuid = 'aaaabbbb-cccc-4ddd-8eee-ffffffffffff'
    const id = getMediaChatId(`/api/chats/${uuid}/media/mind-after-fix-v2.png`)
    assert.equal(id, uuid, 'filename hyphens must not bleed into chat ID')
  })
})

describe('previewSrcForChatMedia', () => {
  test('adds the preview flag without replacing the scoped media token', () => {
    assert.equal(
      previewSrcForChatMedia('/api/chats/abc/media/shot.png?token=MEDIA'),
      '/api/chats/abc/media/shot.png?token=MEDIA&preview=true',
    )
  })

  test('keeps the original URL for the lightbox contract', () => {
    const full = '/api/chats/abc/media/shot.png?token=MEDIA'
    const inline = previewSrcForChatMedia(full)
    assert.notEqual(inline, full)
    assert.equal(full.includes('preview='), false)
  })

  test('requests derivatives for uploads but leaves external images alone', () => {
    const upload = '/api/chats/abc/uploads/photo.jpg?token=MEDIA'
    const external = 'https://example.com/photo.jpg'
    assert.equal(
      previewSrcForChatMedia(upload),
      '/api/chats/abc/uploads/photo.jpg?token=MEDIA&preview=true',
    )
    assert.equal(previewSrcForChatMedia(external), external)
  })

  test('preserves absolute URLs and existing query parameters', () => {
    assert.equal(
      previewSrcForChatMedia(
        'https://mobius.example/api/chats/abc/media/x.png?w=800&token=T',
      ),
      'https://mobius.example/api/chats/abc/media/x.png?w=800&token=T&preview=true',
    )
  })
})

// ---------------------------------------------------------------------------
// 3. ExpandableImage async resolution — the KEY end-to-end flow
// ---------------------------------------------------------------------------

describe('ExpandableImage resolution for media paths', () => {
  test('fetches a media token and builds a token-bearing URL for a root-relative media path', async () => {
    const href = '/api/chats/f47ac10b-58cc-4372-a567-0e02b2c3d479/media/shot.png'
    let capturedChatId = null

    const mockMediaToken = async (chatId) => {
      capturedChatId = chatId
      return '?token=MEDIA_TOKEN_abc123'
    }

    const src = await resolveExpandableImageSrc(href, mockMediaToken, 'OWNER_JWT')

    // (a) A src is produced — the <img> will render.
    assert.ok(src, 'resolvedSrc must be non-null for a valid media path')

    // (b) The correct chat ID was passed to the token fetcher.
    assert.equal(capturedChatId, 'f47ac10b-58cc-4372-a567-0e02b2c3d479',
      'media token must be fetched for the correct chat ID')

    // (c) The result URL contains the media token.
    assert.ok(src.includes('?token=MEDIA_TOKEN_abc123'),
      'media token must be appended as ?token= query param')

    // (d) The owner JWT must NOT appear in the URL.
    assert.ok(!src.includes('OWNER_JWT'),
      'owner JWT must never appear in the image URL')
  })

  test('fetches a media token for a root-relative uploads path', async () => {
    const chatId = 'f47ac10b-58cc-4372-a567-0e02b2c3d479'
    const href = `/api/chats/${chatId}/uploads/attachment.jpg`
    let capturedChatId = null

    const mockMediaToken = async (id) => {
      capturedChatId = id
      return '?token=MEDIA_TOKEN_uploads'
    }

    const src = await resolveExpandableImageSrc(href, mockMediaToken, 'OWNER_JWT')

    assert.ok(src, 'resolvedSrc must be non-null for uploads path')
    assert.equal(capturedChatId, chatId)
    assert.ok(src.includes('?token=MEDIA_TOKEN_uploads'))
    assert.ok(!src.includes('OWNER_JWT'))
  })

  test('produces a URL with the correct pathname (no hash/query leakage from href)', async () => {
    const chatId = 'f47ac10b-58cc-4372-a567-0e02b2c3d479'
    const href = `/api/chats/${chatId}/media/shot.png`

    const mockMediaToken = async () => '?token=TOK'
    const src = await resolveExpandableImageSrc(href, mockMediaToken)

    // Pathname must be exactly /api/chats/{id}/media/shot.png
    assert.equal(
      src,
      `/api/chats/${chatId}/media/shot.png?token=TOK`,
      'resolved src must be pathname + ?token= (no extra fragments or query leakage)',
    )
  })

  test('handles token-fetch failure gracefully: returns path with empty param', async () => {
    const href = '/api/chats/abc-123/media/shot.png'
    // Simulate mediaTokenParam returning '' on failure
    const mockMediaToken = async () => ''

    const src = await resolveExpandableImageSrc(href, mockMediaToken)

    // The src is produced (non-null); the <img> will 401 server-side but
    // the page won't crash. This matches the mediaTokenParam contract:
    // "Returns '' if token fetch fails — image just won't render".
    assert.equal(src, '/api/chats/abc-123/media/shot.png',
      'on token-fetch failure, src is produced without token (server returns 401, no crash)')
  })
})

// ---------------------------------------------------------------------------
// 4. External URLs render without any token
// ---------------------------------------------------------------------------

describe('ExpandableImage resolution for external URLs', () => {
  test('external https URL is returned as-is (no media token, no owner token)', async () => {
    const href = 'https://upload.wikimedia.org/wikipedia/commons/thumb/4/4f/Wikipedia_logo.png'
    let mediaTokenCalled = false

    const mockMediaToken = async () => {
      mediaTokenCalled = true
      return '?token=SHOULD_NOT_BE_CALLED'
    }

    const src = await resolveExpandableImageSrc(href, mockMediaToken, 'OWNER_JWT')

    assert.equal(src, href, 'external URL must be passed through unchanged')
    assert.equal(mediaTokenCalled, false, 'mediaTokenParam must NOT be called for external URLs')
    assert.ok(!src.includes('OWNER_JWT'), 'owner JWT must not appear in external image URL')
  })

  test('external http URL is accepted (http: is in SAFE_IMAGE_PROTOCOLS)', async () => {
    const href = 'http://example.com/img.png'
    const mockMediaToken = async () => ''
    const src = await resolveExpandableImageSrc(href, mockMediaToken)
    assert.equal(src, href)
  })

  test('javascript: URL is rejected (not in SAFE_IMAGE_PROTOCOLS) — returns null', async () => {
    const href = 'javascript:alert(1)'
    const src = await resolveExpandableImageSrc(href, async () => '')
    assert.equal(src, null, 'javascript: href must be rejected by safeUrl')
  })

  test('data: URL is rejected — returns null', async () => {
    const href = 'data:image/png;base64,AAAA'
    const src = await resolveExpandableImageSrc(href, async () => '')
    assert.equal(src, null, 'data: href must be rejected by safeUrl')
  })

  test('empty href produces null (no image rendered)', async () => {
    const src = await resolveExpandableImageSrc('', async () => '')
    assert.equal(src, null)
  })
})

// ---------------------------------------------------------------------------
// 5. Non-media /api/ paths get the owner token (static path)
// ---------------------------------------------------------------------------

describe('resolveStaticImageSrc for non-media /api/ paths', () => {
  // A hypothetical /api/ image path that is NOT uploads/media — rare
  // but the code falls through to the static resolution branch, appending
  // the owner JWT. This confirms the asymmetry: media routes use media tokens,
  // everything else uses the owner token via the HEADER path in practice
  // (these are served via Authorization header, not ?token=).
  test('a non-media /api/ path gets the owner token appended', async () => {
    const href = '/api/some-other-image-endpoint/photo.png'
    const ownerToken = 'OWNER_JWT_abc'
    const mockMediaToken = async () => { throw new Error('should not be called') }

    const src = await resolveExpandableImageSrc(href, mockMediaToken, ownerToken)

    assert.ok(src, 'non-media /api/ path must produce a src')
    assert.ok(src.includes(`token=${ownerToken}`),
      'non-media /api/ path must have owner token in URL')
  })
})

// ---------------------------------------------------------------------------
// 6. Verify the regex and extraction stay in sync (no regex drift)
// ---------------------------------------------------------------------------

describe('regex and extraction consistency', () => {
  const CASES = [
    ['/api/chats/abc/uploads/file.pdf', 'abc'],
    ['/api/chats/abc/media/shot.png', 'abc'],
    ['https://h.example.com/api/chats/uuid-here/media/x.png', 'uuid-here'],
    ['https://h.example.com/api/chats/uuid-here/uploads/x.png', 'uuid-here'],
  ]

  for (const [path, expectedId] of CASES) {
    test(`getMediaChatId("${path.slice(0, 60)}") === "${expectedId}"`, () => {
      assert.equal(getMediaChatId(path), expectedId)
    })
  }

  const NON_MEDIA = [
    'https://example.com/img.png',
    '/api/apps/1/module',
    '/api/chats/abc/messages',
    '/api/chats/abc/stream',
  ]

  for (const path of NON_MEDIA) {
    test(`getMediaChatId("${path}") === null (non-media path)`, () => {
      assert.equal(getMediaChatId(path), null)
    })
  }
})

// ---------------------------------------------------------------------------
// 7. Intrinsic dimensions projected from the owning media path
//
// Chat detail carries a pathname-keyed dimensions map. The resource URL does
// not carry layout state; auth and preview query parameters are ignored.
// ---------------------------------------------------------------------------

describe('imageDimensionsForHref', () => {
  const dimensions = {
    '/api/chats/abc/media/shot.png': { width: 412, height: 915 },
  }

  test('looks up dimensions by canonical pathname', () => {
    const dims = imageDimensionsForHref(
      '/api/chats/abc/media/shot.png',
      dimensions,
    )
    assert.deepEqual(dims, { width: 412, height: 915 })
  })

  test('ignores the origin, auth token, and preview query', () => {
    const dims = imageDimensionsForHref(
      'https://host.example/api/chats/abc/media/shot.png?preview=true&token=secret',
      dimensions,
    )
    assert.deepEqual(dims, { width: 412, height: 915 })
  })

  test('does not read dimensions from the URL query', () => {
    assert.equal(
      imageDimensionsForHref('/api/chats/abc/media/other.png?w=800&h=600', dimensions),
      null,
    )
  })

  test('rejects missing or invalid response metadata', () => {
    assert.equal(imageDimensionsForHref('/x.png', { '/x.png': { width: 0, height: 100 } }), null)
    assert.equal(imageDimensionsForHref('/x.png', { '/x.png': { width: 100.5, height: 100 } }), null)
    assert.equal(imageDimensionsForHref('/x.png', { '/x.png': { width: 100 } }), null)
  })

  test('returns null for empty/invalid input', () => {
    assert.equal(imageDimensionsForHref('', dimensions), null)
    assert.equal(imageDimensionsForHref(null, dimensions), null)
    assert.equal(imageDimensionsForHref(undefined, dimensions), null)
  })
})

describe('imageVarsFromDims — server dimensions fix the first layout', () => {
  test('sets an exact aspect-ratio custom property', () => {
    const vars = imageVarsFromDims(800, 600, 900)
    assert.equal(vars['--md-image-ratio'], '800 / 600')
  })

  test('portrait dims produce a fit-width narrower than the 520px cap (no gray letterbox)', () => {
    // A tall phone screenshot: cappedH * ratio is small, so fit-width shrinks.
    const vars = imageVarsFromDims(412, 915, 900)
    const fit = Number.parseInt(vars['--md-image-fit-width'], 10)
    assert.ok(fit < 520, 'portrait frame width shrinks below the max so the frame hugs the image')
    assert.ok(fit >= 120, 'but never below the min width')
  })

  test('falls back to a default viewport when none is given', () => {
    assert.ok(imageVarsFromDims(800, 600), 'produces vars even without a viewport height')
    assert.equal(imageVarsFromDims(0, 100), null, 'invalid dims still yield null')
  })
})

test('generated-file embeds take the media-scoped auth path and preview disposition', async () => {
  const href = '/api/chats/generated-chat/generated-files/art.png?preview=true'
  let called = null
  const resolved = await resolveExpandableImageSrc(href, async chat => {
    called = chat
    return '?token=MEDIA_ONLY'
  }, 'OWNER_SECRET')
  assert.equal(called, 'generated-chat')
  assert.equal(getMediaChatId(href), 'generated-chat')
  assert.equal(previewSrcForChatMedia(resolved),
    '/api/chats/generated-chat/generated-files/art.png?token=MEDIA_ONLY&preview=true')
  assert.ok(!resolved.includes('OWNER_SECRET'))
})

// ---------------------------------------------------------------------------
// The rendered ExpandableImage keeps its media token usable over time
// ---------------------------------------------------------------------------

describe('ExpandableImage media token lifetime', async () => {
  const hooksPath = '/src/components/ChatView/hooks/__tests__/react-hook-shim.mjs'
  const vite = await createSsrRenderServer({
    noExternal: ['dompurify'],
    plugins: [{
      name: 'expandable-image-hooks', enforce: 'pre',
      transform(source, id) {
        if (/\/(InlineContent|ImageGallery|PaneHost|useHistoryDismiss)\.jsx$/.test(id)) {
          return source.replaceAll("from 'react'", "from 'expandable-image-hooks'")
        }
      },
      resolveId(id) {
        if (id === 'expandable-image-hooks') return '\0expandable-image-hooks'
        if (id === 'dompurify') return '\0dompurify-stub'
      },
      load(id) {
        if (id === '\0expandable-image-hooks') {
          return `export * from '${hooksPath}';
            export const useContext = () => null;
            export const createContext = () => ({ Provider: () => null });`
        }
        if (id === '\0dompurify-stub') return 'export default { sanitize: value => String(value) }'
      },
    }],
  })
  after(() => vite.close())
  const { renderHook } = await vite.ssrLoadModule(hooksPath)
  const { ExpandableImage, PrivateChatImageLink } = await vite.ssrLoadModule('/src/components/ChatView/markdown/InlineContent.jsx')
  const { default: ImageGallery } = await vite.ssrLoadModule('/src/components/ChatView/markdown/ImageGallery.jsx')
  const { default: ImageLightbox } = await vite.ssrLoadModule('/src/components/ChatView/markdown/ImageLightbox.jsx')
  const tick = () => new Promise(resolve => setImmediate(resolve))
  const nodes = node => !node || typeof node !== 'object' ? []
    : Array.isArray(node) ? node.flatMap(nodes) : [node, ...nodes(node.props?.children)]
  const TOKEN_LIFETIME = 16 * 60 * 1000

  // Each media-token request mints T1, T2, ... for the chat under test.
  function mockMediaTokens(t, chatId) {
    let minted = 0
    t.mock.method(globalThis, 'fetch', async url => {
      assert.match(String(url), new RegExp(`/chats/${chatId}/media-token$`))
      minted += 1
      return { ok: true, status: 200, json: async () => ({ token: `T${minted}` }) }
    })
    const clock = { now: 5_000_000 }
    t.mock.method(Date, 'now', () => clock.now)
    globalThis.location = { origin: 'http://localhost' }
    return clock
  }

  function render(component, props) {
    const hook = renderHook(component, props)
    const find = type => nodes(hook.result.current).filter(node => node.type === type)
    return { hook, find }
  }

  function mount(t, chatId, props = {}) {
    const clock = mockMediaTokens(t, chatId)
    const { hook, find } = render(ExpandableImage, {
      href: `/api/chats/${chatId}/media/shot.png`, alt: 'shot', imageIndex: 0, ...props,
    })
    return { hook, clock, find, img: () => find('img')[0], button: () => find('button')[0] }
  }

  test('plain link click opens the pane viewer with only a short-lived media token', async t => {
    const clock = mockMediaTokens(t, 'plain-link-chat')
    const path = '/api/chats/plain-link-chat/media/desktop.png'
    const { hook, find } = render(PrivateChatImageLink, {
      target: { chatId: 'plain-link-chat', path },
      token: { text: 'Desktop before', tokens: [{ type: 'text', text: 'Desktop before' }] },
    })
    try {
      const link = () => find('a')[0]
      assert.equal(link().props.href, path)
      assert.equal(link().props['aria-haspopup'], 'dialog')
      let prevented = false
      link().props.onClick({ button: 0, preventDefault() { prevented = true } })
      await tick()
      assert.equal(prevented, true)
      assert.equal(find(ImageLightbox)[0].props.src, `${path}?token=T1`)
      assert.equal(find(ImageLightbox)[0].props.alt, 'Desktop before')
      assert.equal(link().props.href, path, 'untrusted href never receives a token')
      find(ImageLightbox)[0].props.onClose()
      assert.equal(find(ImageLightbox).length, 0)
      clock.now += TOKEN_LIFETIME
      link().props.onClick({ button: 0, preventDefault() {} })
      await tick()
      assert.equal(find(ImageLightbox)[0].props.src, `${path}?token=T2`)
      let modifierPrevented = false
      link().props.onClick({ button: 0, ctrlKey: true, preventDefault() { modifierPrevented = true } })
      assert.equal(modifierPrevented, false)
    } finally { hook.unmount() }
  })

  test('opening the original after the token expired shows it under a fresh token', async t => {
    const { hook, clock, find, img, button } = mount(t, 'lightbox-chat')
    try {
      await tick()
      const preview = '/api/chats/lightbox-chat/media/shot.png?token=T1&preview=true'
      assert.equal(img().props.src, preview)
      img().props.onLoad()
      clock.now += TOKEN_LIFETIME
      button().props.onClick()
      await tick()
      assert.equal(find(ImageLightbox)[0].props.src, '/api/chats/lightbox-chat/media/shot.png?token=T2')
      // The already-loaded preview keeps its URL: no second download, no placeholder.
      assert.equal(img().props.src, preview)
      assert.equal(button().props['data-preview-state'], 'loaded')
    } finally { hook.unmount() }
  })

  test('a preview that fails after the token expired retries once with a fresh token', async t => {
    const { hook, clock, img, button } = mount(t, 'lazy-chat')
    try {
      await tick()
      clock.now += TOKEN_LIFETIME
      img().props.onError()
      await tick()
      assert.equal(img().props.src, '/api/chats/lazy-chat/media/shot.png?token=T2&preview=true')
      // The fresh URL failing too is final, not another retry.
      img().props.onError()
      await tick()
      assert.equal(img().props.src, '/api/chats/lazy-chat/media/shot.png?token=T2&preview=true')
      assert.equal(button().props['data-preview-state'], 'failed')
    } finally { hook.unmount() }
  })

  test('gallery viewer swipes to another image after expiry under a fresh token', async t => {
    const clock = mockMediaTokens(t, 'gallery-chat')
    const media = name => `/api/chats/gallery-chat/media/${name}`
    const { hook, find } = render(ImageGallery, {
      images: [{ href: media('a.png'), text: 'a' }, { href: media('b.png'), text: 'b' }],
    })
    try {
      // Both rail images registered the URLs they resolved at mount.
      const rail = find(ExpandableImage)
      rail.forEach(({ props }) => props.onResolved(props.imageIndex, {
        href: props.href, src: `${props.href}?token=T0`, alt: props.alt,
      }))
      clock.now += TOKEN_LIFETIME
      rail[0].props.onOpen(0, { href: media('a.png'), src: `${media('a.png')}?token=T0`, alt: 'a' })
      await tick()
      const viewer = () => find(ImageLightbox)[0].props
      assert.equal(viewer().src, `${media('a.png')}?token=T1`)

      viewer().onNavigate(1)
      await tick()
      assert.equal(viewer().index, 1)
      assert.equal(viewer().src, `${media('b.png')}?token=T1`)

      clock.now += TOKEN_LIFETIME
      viewer().onNavigate(0)
      await tick()
      assert.equal(viewer().src, `${media('a.png')}?token=T2`)
    } finally { hook.unmount() }
  })
})
