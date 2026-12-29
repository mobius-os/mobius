/* One gallery for a whole chat: which pictures it lists and in what order, and
   how a tapped picture opens in it. The full-size viewer has its own tests;
   here it only records what it was given. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act, useContext } from 'react'
import { h, click, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

globalThis.location = { origin: 'http://localhost', href: 'http://localhost/shell' }
window.location = globalThis.location
let viewer = null
globalThis.__chatPictureViewer = props => { viewer = props }
const vite = await createSsrRenderServer({
  noExternal: ['dompurify'],
  plugins: [{
    name: 'chat-picture-stubs', enforce: 'pre',
    resolveId: id => id === 'dompurify' ? '\0dompurify-stub' : null,
    load: id => id === '\0dompurify-stub' ? 'export default { sanitize: value => String(value) }' : null,
    transform: (source, id) => (/\/markdown\/ImageLightbox\.jsx$/.test(id)
      ? 'export default function ImageLightbox(props) { globalThis.__chatPictureViewer(props); return null }'
      : null),
  }],
})
after(() => vite.close())
const { beginEphemeralAuth } = await vite.ssrLoadModule('/src/api/client.js')
const { chatPictures } = await vite.ssrLoadModule('/src/components/ChatView/chatPictures.js')
const { default: ChatPictures } = await vite.ssrLoadModule('/src/components/ChatView/ChatPictures.jsx')
const { OpenChatPictureContext } = await vite.ssrLoadModule('/src/components/ChatView/chatPicturesContext.js')
const { ChatSurfaceHiddenContext } = await vite.ssrLoadModule('/src/components/ChatView/chatSurfaceHiddenContext.js')
const { default: ViewedImages } = await vite.ssrLoadModule('/src/components/ChatView/ViewedImages.jsx')
const { ExpandableImage } = await vite.ssrLoadModule('/src/components/ChatView/markdown/InlineContent.jsx')
const { default: ImageGallery } = await vite.ssrLoadModule('/src/components/ChatView/markdown/ImageGallery.jsx')

const file = name => `/data/chats/c1/media/${name}`
const url = name => `/api/chats/c1/media/${name}`
const view = (name, extra) => ({ type: 'tool', tool: 'Read', status: 'done', tool_use_id: name, input: file(name), ...extra })
const say = content => ({ type: 'text', content })
const reply = (...blocks) => ({ role: 'assistant', blocks })
const names = pictures => pictures.map(picture => picture.key.split('/').pop())
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

afterEach(() => { unmountAll(); viewer = null })

test('a chat lists what its agent viewed and posted, once each and in order', () => {
  const pictures = chatPictures([
    { role: 'user', content: `![mine](${url('mine.png')})` },
    reply(view('a.png'), view('missing.png', { output_exit_code: 1 }), say(`Done: ![First](${url('b.png')}) ![Again](${url('a.png')})`)),
    { role: 'assistant', content: `![c](${url('c.png')})` },
    reply({ type: 'tool', tool: 'Bash', tool_use_id: 'make' }, view('d.png'), {
      type: 'generated_files',
      files: [{ name: 'made.png', mime_type: 'image/png', previewable: true, source_tool_use_id: 'make' }],
    }),
  ], 'c1')
  assert.deepEqual(names(pictures), ['a.png', 'b.png', 'c.png', 'made.png', 'd.png'])
})

test('a picture only its step kept has one name while it runs and once it is saved', () => {
  const live = { type: 'tool', tool: 'Read', status: 'done', tool_use_id: 't1', input: '/tmp/x.png' }
  const inline = { ...live, output: '{"type":"image","source":{"type":"base64","data":"aGVsbG8=","media_type":"image/png"}}' }
  const saved = { ...live, output_truncated: true }
  assert.equal(chatPictures([reply(inline), reply(saved)], 'c1').length, 1)
})

/** Serves the chat's messages and its picture files, all but `gone`. */
async function withChat({ messages, from = 0, gone = [], slow = false, token = 'T', output }, run) {
  const requested = []
  const images = []
  const saved = { fetch: globalThis.fetch, Image: window.Image }
  globalThis.fetch = async address => {
    const path = String(address)
    if (path.includes('/media-token')) return token ? Response.json({ token }) : new Response('', { status: 503 })
    if (path.includes('/tool-output/')) return output()
    requested.push(path)
    const before = Number(new URL(path, 'http://localhost').searchParams.get('before'))
    return Response.json({ messages: messages.slice(0, before), offset: 0, total: messages.length })
  }
  window.Image = class {
    constructor() { images.push(this) }
    async decode() {
      if (slow) await new Promise(() => {})
      if (gone.some(name => this.src.includes(name))) throw new Error('gone')
      Object.assign(this, { naturalWidth: 40, naturalHeight: 30, complete: true })
    }
  }
  const readTranscript = () => ({ messages: messages.slice(from), offset: from, end: messages.length, newer: false })
  const chat = children => mount(h(ChatPictures, { chatId: 'c1', readTranscript }, children))
  try {
    await run(chat, requested, images)
  } finally {
    unmountAll()
    globalThis.fetch = saved.fetch
    window.Image = saved.Image
  }
}
const shown = () => viewer.items.map(item => item.key.split('/').pop())

test('a viewed image opens among the whole chat, older messages included', () => {
  const messages = [reply(view('old.png')), reply(say(`![Posted](${url('posted.png')})`)), reply(view('now.png'))]
  return withChat({ messages, from: 2 }, async (chat, requested) => {
    const page = chat(h(ViewedImages, { entries: [{ item: messages[2].blocks[0], idx: 0 }], chatId: 'c1', surfaceKey: 's' }))
    await settle()
    const open = () => act(async () => { click(page.container.querySelector('.chat__viewed-thumb-button')) })
    await open()
    await settle()
    assert.deepEqual(shown(), ['old.png', 'posted.png', 'now.png'])
    assert.equal(viewer.index, 2)
    assert.ok(viewer.items.every(item => item.src), 'its neighbours are ready to step to')

    await act(async () => { viewer.onNavigate(1) })
    assert.equal(viewer.alt, 'Posted')
    assert.match(viewer.src, /posted\.png\?token=T/)

    await act(async () => { viewer.onClose() })
    await open()
    await settle()
    assert.equal(shown().length, 3)
    assert.equal(requested.length, 1, 'older messages are read once')
  })
})

test('a posted image opens in the same gallery, which leaves out a picture that is gone', () => {
  const images = ['one.png', 'two.png'].map(name => ({ href: url(name), text: name }))
  const messages = [reply(view('deleted.png'), say(images.map(image => `![${image.text}](${image.href})`).join('\n\n')))]
  return withChat({ messages, gone: ['deleted.png'] }, async chat => {
    const page = chat(h(ImageGallery, { images }))
    await settle()
    await act(async () => { click(page.container.querySelectorAll('.md-image-frame')[1]) })
    await settle()
    assert.deepEqual(shown(), ['one.png', 'two.png'])
    assert.equal(viewer.index, 1)
  })
})

test('a picture still loading when its chat goes off screen never opens', () => {
  const messages = [reply({ ...view('/tmp/late.png'), input: '/tmp/late.png', output_truncated: true })]
  let deliver
  const output = () => new Promise(resolve => {
    deliver = () => resolve(new Response('{"type":"image","source":{"type":"base64","data":"aGVsbG8=","media_type":"image/png"}}'))
  })
  const [picture] = chatPictures(messages, 'c1')
  const Opener = () => {
    const open = useContext(OpenChatPictureContext)
    return h('button', { onClick: () => open(picture) })
  }
  return withChat({ messages, output }, async () => {
    const readTranscript = () => ({ messages, offset: 0, end: 1, newer: false })
    const chat = hidden => h(ChatSurfaceHiddenContext.Provider, { value: hidden },
      h(ChatPictures, { chatId: 'c1', readTranscript }, h(Opener)))
    for (const leaves of [false, true]) {
      viewer = null
      const page = mount(chat(false))
      await act(async () => { click(page.container.querySelector('button')) })
      await settle()
      assert.equal(viewer, null, 'nothing shows until the picture arrives')
      if (leaves) {
        page.rerender(chat(true))
        page.rerender(chat(false))
      }
      await act(async () => { deliver() })
      await settle()
      assert.equal(viewer === null, leaves)
      unmountAll()
    }
  })
})

test('a long chat keeps only the pictures around the one on show', () => {
  const messages = [reply(...Array.from({ length: 30 }, (_, i) => view(`p${i}.png`)))]
  return withChat({ messages }, async chat => {
    const page = chat(h(ViewedImages, { entries: [{ item: messages[0].blocks[0], idx: 0 }], chatId: 'c1', surfaceKey: 's' }))
    await settle()
    await act(async () => { click(page.container.querySelector('.chat__viewed-thumb-button')) })
    await settle()
    for (let i = 1; i <= 10; i += 1) {
      await act(async () => { viewer.onNavigate(i) })
      await settle()
    }
    assert.equal(viewer.items.length, 30)
    assert.deepEqual(viewer.items.flatMap((item, i) => item.src ? [i] : []), [7, 8, 9, 10, 11, 12, 13])
  })
})

test('the next picture can be stepped to before it has finished loading', () => {
  const images = ['one.png', 'two.png'].map(name => ({ href: url(name), text: name }))
  const messages = [reply(say(images.map(image => `![${image.text}](${image.href})`).join('\n\n')))]
  return withChat({ messages, slow: true }, async chat => {
    const page = chat(h(ImageGallery, { images }))
    await settle()
    await act(async () => { click(page.container.querySelector('.md-image-frame')) })
    await settle()
    assert.ok(viewer.items[1].src)
  })
})

test('stepping and loading do not read the messages again', () => {
  let reads = 0
  const blocks = Array.from({ length: 12 }, (_, i) => view(`p${i}.png`))
  const counted = { role: 'assistant', get blocks() { reads += 1; return blocks } }
  return withChat({ messages: [counted] }, async chat => {
    const page = chat(h(ViewedImages, { entries: [{ item: blocks[0], idx: 0 }], chatId: 'c1', surfaceKey: 's' }))
    await settle()
    await act(async () => { click(page.container.querySelector('.chat__viewed-thumb-button')) })
    await settle()
    const opening = reads
    for (let i = 1; i <= 5; i += 1) {
      await act(async () => { viewer.onNavigate(i) })
      await settle()
    }
    assert.equal(reads, opening)
  })
})

test('the latest tap wins while an earlier picture is still on its way', () => {
  const kept = { ...view('kept'), input: '/tmp/kept.png', output_truncated: true }
  const messages = [reply(kept, say(`![Posted](${url('posted.png')})`))]
  return withChat({ messages, output: () => new Promise(() => {}) }, async chat => {
    const open = {}
    const Opener = () => { open.picture = useContext(OpenChatPictureContext); return null }
    chat(h(Opener))
    const [slow, posted] = chatPictures(messages, 'c1')
    await act(async () => { open.picture(slow) })
    await settle()
    assert.equal(viewer, null)
    await act(async () => { open.picture(posted) })
    await settle()
    assert.equal(viewer.alt, 'Posted')
  })
})

test('a picture already on screen opens even when no fresh address can be had', () => (
  withChat({ messages: [], token: '' }, async chat => {
    const open = {}
    const Opener = () => { open.picture = useContext(OpenChatPictureContext); return null }
    chat(h(Opener))
    const [picture] = chatPictures([reply(say(`![Shown](/api/chats/c2/media/x.png)`))], 'c1')
    await act(async () => { open.picture({ ...picture, renderedSrc: '/shown.png' }) })
    await settle()
    assert.equal(viewer.src, '/shown.png')
  })
))

test('pictures stepped past stop loading', () => {
  const messages = [reply(...Array.from({ length: 20 }, (_, i) => view(`p${i}.png`)))]
  return withChat({ messages, slow: true }, async (chat, requested, images) => {
    const open = {}
    const Opener = () => { open.picture = useContext(OpenChatPictureContext); return null }
    chat(h(Opener))
    await act(async () => { open.picture(chatPictures(messages, 'c1')[0]) })
    await settle()
    for (let i = 1; i <= 8; i += 1) {
      await act(async () => { viewer.onNavigate(i) })
      await settle()
    }
    const loading = images.map(image => image.src).filter(Boolean).map(src => src.match(/p(\d+)\.png/)[1])
    assert.deepEqual(loading, ['5', '6', '7', '8', '9', '10', '11'])
  })
})

test('a picture outside the list opens alone', () => (
  withChat({ messages: [reply(view('a.png'))] }, async chat => {
    const page = chat(h(ImageGallery, { images: [{ href: url('note.png'), text: 'Note' }] }))
    await settle()
    await act(async () => { click(page.container.querySelector('.md-image-frame')) })
    await settle()
    assert.deepEqual(shown(), ['note.png'])
  })
))

/** Serves pictures by their path under /data, the way the owner's file reader
 * does, and returns the paths asked for. */
async function withDataFiles(files, run) {
  const saved = { fetch: globalThis.fetch, FileReader: globalThis.FileReader }
  const asked = []
  globalThis.fetch = async address => {
    const url = new URL(address, 'http://localhost')
    if (url.pathname.endsWith('/fs/tree')) return Response.json({ root: '/data' })
    if (!url.pathname.endsWith('/fs/read')) return saved.fetch(address)
    const path = `/data/${url.searchParams.get('path')}`
    asked.push(path)
    if (!files[path]) return new Response('', { status: 404 })
    if (url.searchParams.has('meta')) return Response.json({ mime_type: 'image/png', is_binary: true, downloadable: true })
    return new Response(files[path], { headers: { 'Content-Type': 'image/png' } })
  }
  globalThis.FileReader = class {
    async readAsDataURL(blob) {
      this.result = `data:${blob.type};base64,${Buffer.from(await blob.arrayBuffer()).toString('base64')}`
      this.onload()
    }
  }
  try {
    await run(asked)
  } finally {
    Object.assign(globalThis, saved)
  }
}
const posted = path => ({ href: path, text: 'Before' })
/** The reader is loaded on first use, so its pictures settle in their own time. */
async function until(ready) {
  for (let tries = 0; tries < 250 && !ready(); tries += 1) await settle()
}
const bytes = text => `data:image/png;base64,${Buffer.from(text).toString('base64')}`

test('a picture posted by its path under /data shows, and opens in the gallery', () => {
  const path = '/data/contrib/my change/before.png'
  const messages = [reply(say(`![Before](<${path}>)\n\n![After](${url('after.png')})`))]
  return withChat({ messages }, chat => withDataFiles({ [path]: 'pixels' }, async () => {
    const page = chat(h(ImageGallery, { images: [posted(encodeURI(path))] }))
    const image = () => page.container.querySelector('.md-image')
    await until(image)
    assert.equal(image().getAttribute('src'), bytes('pixels'))

    await act(async () => { click(page.container.querySelector('.md-image-frame')) })
    await until(() => viewer?.items.every(item => item.src))
    assert.deepEqual(shown(), ['before.png', 'after.png'])
    assert.equal(viewer.index, 0)
    assert.equal(viewer.src, bytes('pixels'))
    assert.deepEqual(viewer.items[0].reference, { kind: 'file', src: path })
  }))
})

test('a posted path whose picture is gone says so in its frame, with no broken image', () => (
  withDataFiles({}, async () => {
    const page = mount(h(ImageGallery, { images: [posted('/data/contrib/gone.png')] }))
    const frame = page.container.querySelector('.md-image-frame')
    await until(() => frame.getAttribute('data-preview-state') === 'failed')
    assert.match(frame.textContent, /Preview unavailable/)
    assert.equal(frame.querySelector('.md-image'), null)
  })
))

test('a picture that replaces one whose file is gone starts as loading, not as unavailable', () => (
  withDataFiles({}, async () => {
    const page = mount(h(ExpandableImage, { href: '/data/contrib/gone.png', alt: 'Gone' }))
    const text = () => page.container.querySelector('.md-image-frame').textContent
    await until(() => /Preview unavailable/.test(text()))
    globalThis.fetch = () => new Promise(() => {})
    page.rerender(h(ExpandableImage, { href: url('next.png'), alt: 'Next' }))
    assert.equal(text(), 'Loading image…')
  })
))

test('only the owner’s own session asks for a file under /data', () => (
  withDataFiles({ '/data/private.png': 'pixels' }, async asked => {
    const refused = async () => {
      const page = mount(h(ImageGallery, { images: [posted('/data/private.png')] }))
      const text = () => page.container.querySelector('.md-image-frame').textContent
      await until(() => text() !== 'Loading image…')
      assert.match(text(), /Preview unavailable/)
      assert.deepEqual(asked, [])
    }
    globalThis.location.pathname = '/shell/shared'
    try { await refused() } finally { delete globalThis.location.pathname }

    // An embedded chat, such as a remote project's. Its page never signs in as
    // the owner again, so this stays the file's last check.
    beginEphemeralAuth()
    await refused()
  })
))
