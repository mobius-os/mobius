import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { attachmentThumbFit, markAttachmentThumbFit } from '../attachmentThumbFit.js'

// Render the composer and transcript tiles on the existing hook harness, so a
// test can fire the thumbnail's real load handler without a DOM. Children stay
// React elements; only these modules run their hooks.
const hooksPath = '/src/components/ChatView/hooks/__tests__/react-hook-shim.mjs'
const vite = await createSsrRenderServer({
  plugins: [{
    name: 'attachment-thumb-hooks', enforce: 'pre',
    transform(source, id) {
      if (/\/(FileChips|ImagePreviewButton|Attachments|PaneHost|useHistoryDismiss)\.jsx$/.test(id)) {
        return source.replaceAll("from 'react'", "from 'attachment-thumb-hooks'")
      }
    },
    resolveId(id) {
      if (id === 'attachment-thumb-hooks') return '\0attachment-thumb-hooks'
    },
    load(id) {
      if (id === '\0attachment-thumb-hooks') {
        return `export * from '${hooksPath}';
          let context;
          export const setPreviewContext = value => { context = value };
          export const useContext = () => context;
          export const createContext = () => ({ Provider: () => null });`
      }
    },
  }],
})
const { renderHook } = await vite.ssrLoadModule(hooksPath)
const { setPreviewContext } = await vite.ssrLoadModule('attachment-thumb-hooks')
const { createSentAttachmentPreviews } = await vite.ssrLoadModule(
  '/src/components/ChatView/sentAttachmentPreviews.js',
)
const { default: FileChips } = await vite.ssrLoadModule('/src/components/ChatView/FileChips.jsx')
const { default: Attachments } = await vite.ssrLoadModule('/src/components/ChatView/Attachments.jsx')
const { default: ImagePreviewButton } = await vite.ssrLoadModule(
  '/src/components/ChatView/ImagePreviewButton.jsx',
)
after(() => vite.close())

function elements(node) {
  if (!node || typeof node !== 'object') return []
  if (Array.isArray(node)) return node.flatMap(elements)
  return [node, ...elements(node.props?.children)]
}
function find(tree, predicate, what) {
  const element = elements(tree).find(predicate)
  assert.ok(element, `expected ${what}`)
  return element
}
const tick = () => new Promise(resolve => setImmediate(resolve))

/** The image element a load event reports, with its decoded size. */
function loadedImage(naturalWidth, naturalHeight) {
  return { naturalWidth, naturalHeight, dataset: {} }
}

test('a wide strip fits whole instead of a blank centre crop', () => {
  // A wide header strip's centre is often empty background; fit it whole.
  assert.equal(attachmentThumbFit(1080, 298), 'contain')
  assert.equal(attachmentThumbFit(251, 100), 'contain')
})

test('a very tall capture crops from its top instead of fitting to a sliver', () => {
  // Fitted whole, a full-page capture would be ~14px wide in the square; its
  // header is what identifies it.
  assert.equal(attachmentThumbFit(1170, 8000), 'top')
  assert.equal(attachmentThumbFit(298, 1080), 'top')
  assert.equal(attachmentThumbFit(100, 251), 'top')
})

test('photos and ordinary phone screenshots keep the centre crop', () => {
  assert.equal(attachmentThumbFit(250, 100), 'cover')
  assert.equal(attachmentThumbFit(100, 250), 'cover')
  assert.equal(attachmentThumbFit(1080, 1080), 'cover')
  assert.equal(attachmentThumbFit(4032, 3024), 'cover')
  assert.equal(attachmentThumbFit(1080, 2340), 'cover')
  assert.equal(attachmentThumbFit(1080, 2700), 'cover')
})

test('a thumbnail load records the measured fit for the stylesheet to read', () => {
  const banner = loadedImage(1080, 298)
  markAttachmentThumbFit({ currentTarget: banner })
  assert.equal(banner.dataset.fit, 'contain')

  const page = loadedImage(1170, 8000)
  markAttachmentThumbFit({ currentTarget: page })
  assert.equal(page.dataset.fit, 'top')

  const photo = loadedImage(4032, 3024)
  markAttachmentThumbFit({ currentTarget: photo })
  assert.equal(photo.dataset.fit, 'cover')
})

test('an image without a usable decoded size keeps the square crop', () => {
  for (const [width, height] of [[0, 0], [1080, 0], [Number.NaN, 298], [undefined, undefined]]) {
    const img = loadedImage(width, height)
    markAttachmentThumbFit({ currentTarget: img })
    assert.equal(img.dataset.fit, 'cover', `${width}x${height}`)
  }
})

test('a thumbnail that loads a different source re-measures instead of keeping the old fit', () => {
  // React reuses the <img> when its src changes; the next load must overwrite
  // the previous image's fit in both directions.
  const img = loadedImage(1080, 298)
  markAttachmentThumbFit({ currentTarget: img })
  assert.equal(img.dataset.fit, 'contain')

  img.naturalWidth = 1080
  img.naturalHeight = 1080
  markAttachmentThumbFit({ currentTarget: img })
  assert.equal(img.dataset.fit, 'cover')

  img.naturalHeight = 4000
  markAttachmentThumbFit({ currentTarget: img })
  assert.equal(img.dataset.fit, 'top')

  img.naturalHeight = 298
  markAttachmentThumbFit({ currentTarget: img })
  assert.equal(img.dataset.fit, 'contain')
})

test('a pending composer image fits a wide banner whole once it loads', () => {
  const chips = renderHook(FileChips, {
    files: [{ id: 'banner', name: 'banner.png', mime_type: 'image/png', objectUrl: 'blob:banner' }],
    onRemove: () => {},
    chatId: 'thumb-chat',
  })
  try {
    const thumb = find(
      chips.result.current,
      node => node.type === 'img' && node.props.className === 'chat__attach-card-thumb',
      'composer thumbnail',
    )
    const img = loadedImage(1080, 298)
    thumb.props.onLoad({ currentTarget: img })
    assert.equal(img.dataset.fit, 'contain')
  } finally { chips.unmount() }
})

test('a sent full-page capture crops from its top once it loads', async () => {
  const originalFetch = globalThis.fetch
  globalThis.fetch = async url => {
    assert.match(String(url), /\/chats\/thumb-chat\/media-token$/)
    return { ok: true, status: 200, json: async () => ({ token: 'media-token' }) }
  }
  let previewProps
  let frame
  const message = renderHook(Attachments, {
    attachments: [{ name: 'page.png', mime_type: 'image/png' }],
    chatId: 'thumb-chat',
  })
  try {
    await tick()
    const tile = find(
      message.result.current,
      node => typeof node.type === 'function' && node.props?.alt === 'page.png',
      'sent image tile',
    )
    // The tile is a plain frame around the shared preview button.
    frame = renderHook(tile.type, tile.props)
    const preview = find(
      frame.result.current,
      node => node.type === ImagePreviewButton,
      'sent image preview button',
    )
    previewProps = preview.props
  } finally {
    frame?.unmount()
    message.unmount()
    globalThis.fetch = originalFetch
  }

  const button = renderHook(ImagePreviewButton, previewProps)
  try {
    const thumb = find(
      button.result.current,
      node => node.type === 'img' && node.props.className === 'chat__attach-thumb',
      'sent thumbnail',
    )
    const img = loadedImage(1170, 8000)
    thumb.props.onLoad({ currentTarget: img })
    assert.equal(img.dataset.fit, 'top')
  } finally { button.unmount() }
})

test('a late thumbnail re-asks for the media token instead of reusing an expired one', async t => {
  let minted = 0
  t.mock.method(globalThis, 'fetch', async url => {
    assert.match(String(url), /\/chats\/stale-token-chat\/media-token$/)
    minted += 1
    return { ok: true, status: 200, json: async () => ({ token: `T${minted}` }) }
  })
  let now = 1_000_000
  t.mock.method(Date, 'now', () => now)
  const message = renderHook(Attachments, {
    attachments: [{ name: 'late.png', mime_type: 'image/png' }],
    chatId: 'stale-token-chat',
  })
  const tile = () => find(
    message.result.current,
    node => typeof node.type === 'function' && node.props?.alt === 'late.png',
    'sent image tile',
  )
  try {
    await tick()
    assert.match(tile().props.src, /late\.png\?token=T1$/)

    // A lazy thumbnail that first loads after the 15-minute token lifetime
    // fails once, then retries with a fresh token.
    now += 16 * 60 * 1000
    tile().props.onError()
    await tick()
    assert.match(tile().props.src, /late\.png\?token=T2$/)
  } finally {
    message.unmount()
  }
})

const uploadedImage = (name, objectUrl, size = 123) => ({
  name, size, objectUrl, status: 'done', mime_type: 'image/png',
})

test('the first sent render uses the exact composer preview without waiting for media authorization', t => {
  t.mock.method(globalThis, 'fetch', () => new Promise(() => {}))
  const previews = createSentAttachmentPreviews()
  const file = uploadedImage('wide.png', 'blob:composer-wide')
  previews.stage('sent-cid', [file])
  setPreviewContext(previews)
  const { name, size, mime_type } = file
  const message = renderHook(Attachments, {
    attachments: [{ name, size, mime_type }], chatId: 'handoff-chat', messageCid: 'sent-cid',
  })
  let frame
  try {
    const tile = find(message.result.current, node => node.props?.alt === name, 'sent image tile')
    assert.equal(tile.props.src, '')
    frame = renderHook(tile.type, tile.props)
    const preview = find(frame.result.current, node => node.type === ImagePreviewButton, 'preview')
    assert.equal(preview.props.src, file.objectUrl)
    assert.equal(preview.props.imageLoading, 'eager')
  } finally {
    frame?.unmount()
    message.unmount()
    setPreviewContext(null)
  }
})

test('another message never borrows a preview staged for a different cid', t => {
  t.mock.method(globalThis, 'fetch', () => new Promise(() => {}))
  const previews = createSentAttachmentPreviews()
  const file = uploadedImage('same.png', 'blob:composer-same')
  previews.stage('sent-cid', [file])
  setPreviewContext(previews)
  const { name, size, mime_type } = file
  const message = renderHook(Attachments, {
    attachments: [{ name, size, mime_type }], chatId: 'handoff-chat', messageCid: 'other-cid',
  })
  try {
    const tile = find(message.result.current, node => node.props?.alt === name, 'sent image tile')
    assert.equal(tile.props.localSrc, undefined)
  } finally {
    message.unmount()
    setPreviewContext(null)
  }
})

test('failed sends keep the draft URL, and accepted URLs belong to the pane until retired', t => {
  const revoked = []
  t.mock.method(URL, 'revokeObjectURL', url => revoked.push(url))
  const previews = createSentAttachmentPreviews()
  const first = uploadedImage('first.png', 'blob:first', 35 * 1024 * 1024)
  const second = uploadedImage('second.png', 'blob:second', first.size)
  previews.stage('first', [first])
  previews.reject('first')
  assert.equal(previews.get('first'), undefined)
  assert.deepEqual(revoked, [])

  previews.stage('first', [first])
  assert.deepEqual(previews.accept('first', [first]), [])
  previews.stage('second', [second])
  assert.equal(previews.get('first'), undefined)
  assert.deepEqual(revoked, ['blob:first'])

  assert.deepEqual(previews.accept('second', [second]), [])
  previews.clear()
  assert.deepEqual(revoked, ['blob:first', 'blob:second'])
  assert.deepEqual(previews.accept('late', [second]), [second])
})
