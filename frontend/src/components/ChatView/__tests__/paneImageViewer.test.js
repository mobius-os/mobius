/* One pane presents one image viewer. Mounted with react-dom so several
   viewer openers share a pane, as in a reply: two plain links to chat images
   clicked before the shared media-token request settles, a pending link
   followed by an immediate preview, and an image used as a link's label. The
   viewer itself is a stub; what matters is how many open and which. */
import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement as h } from 'react'
import { mount, fire, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

globalThis.location = { origin: 'http://localhost', href: 'http://localhost/shell' }
window.location = globalThis.location
window.innerHeight = 800

const vite = await createSsrRenderServer({
  noExternal: ['dompurify'],
  plugins: [{
    name: 'pane-viewer-stubs', enforce: 'pre',
    resolveId: id => id === 'dompurify' ? '\0dompurify-stub' : null,
    load: id => id === '\0dompurify-stub' ? 'export default { sanitize: value => String(value) }' : null,
    transform(source, id) {
      if (!/\/markdown\/ImageLightbox\.jsx$/.test(id)) return null
      return `import { createElement } from 'react'
        export default function ImageLightbox({ src, onClose }) {
          return createElement('div', { 'data-viewer': src, onClick: onClose })
        }`
    },
  }],
})
const { default: InlineContent, ExpandableImage, PrivateChatImageLink } = await vite.ssrLoadModule(
  '/src/components/ChatView/markdown/InlineContent.jsx',
)
const { default: ImagePreviewButton } = await vite.ssrLoadModule(
  '/src/components/ChatView/ImagePreviewButton.jsx',
)

const tick = () => new Promise(resolve => setImmediate(resolve))
const media = (chat, name) => `/api/chats/${chat}/media/${name}`

// Each chat's media-token request waits until the test releases it.
function gatedMediaTokens(t) {
  const gates = []
  t.mock.method(globalThis, 'fetch', url => new Promise(resolve => {
    assert.match(String(url), /\/media-token$/)
    gates.push(() => resolve({ ok: true, status: 200, json: async () => ({ token: 'T1' }) }))
  }))
  return {
    pending: () => gates.length,
    release: () => act(async () => {
      gates.splice(0).forEach(open => open())
      await tick()
      await tick()
    }),
  }
}

function linkTo(chat, name, label) {
  return h(PrivateChatImageLink, {
    target: { chatId: chat, path: media(chat, name) },
    token: { text: label, tokens: [{ type: 'text', text: label }] },
  })
}

const viewers = () => document.body.querySelectorAll('[data-viewer]')
  .map(node => node.getAttribute('data-viewer'))
const leftClick = { button: 0, preventDefault() {} }

afterEach(() => unmountAll())

test('two plain image links clicked before the token arrives present only the latest', async t => {
  const tokens = gatedMediaTokens(t)
  const chat = 'two-links-chat'
  const view = mount(h('p', null, linkTo(chat, 'a.png', 'First'), ' ', linkTo(chat, 'b.png', 'Second')))
  const [first, second] = view.container.querySelectorAll('a')
  fire(first, 'onClick', leftClick)
  fire(second, 'onClick', leftClick)
  assert.equal(tokens.pending(), 1, 'both clicks share one media-token request')
  await tokens.release()
  assert.deepEqual(viewers(), [`${media(chat, 'b.png')}?token=T1`])
})

test('a link still waiting for its token never lands on a preview opened meanwhile', async t => {
  const tokens = gatedMediaTokens(t)
  const chat = 'link-then-preview-chat'
  const view = mount(h('div', null,
    linkTo(chat, 'a.png', 'Linked'),
    h(ImagePreviewButton, { src: '/attachment.png', alt: 'Attachment' }),
  ))
  fire(view.container.querySelector('a'), 'onClick', leftClick)
  fire(view.container.querySelector('button'), 'onClick', leftClick)
  assert.deepEqual(viewers(), ['/attachment.png'])
  await tokens.release()
  assert.deepEqual(viewers(), ['/attachment.png'])
})

test('an inline image whose token is being refreshed yields to a preview opened meanwhile', async t => {
  const tokens = gatedMediaTokens(t)
  const clock = { now: 9_000_000 }
  t.mock.method(Date, 'now', () => clock.now)
  const chat = 'refresh-then-preview-chat'
  const view = mount(h('div', null,
    h(ExpandableImage, { href: media(chat, 'shot.png'), alt: 'Shot' }),
    h(ImagePreviewButton, { src: '/attachment.png', alt: 'Attachment' }),
  ))
  await tokens.release()
  clock.now += 16 * 60 * 1000
  const [inlineImage, attachment] = view.container.querySelectorAll('button')
  fire(inlineImage, 'onClick', leftClick)
  assert.equal(tokens.pending(), 1, 'the expired token is being refreshed')
  fire(attachment, 'onClick', leftClick)
  await tokens.release()
  assert.deepEqual(viewers(), ['/attachment.png'])
})

test('clicking an inline image twice while its token refreshes still opens its viewer once', async t => {
  const tokens = gatedMediaTokens(t)
  const clock = { now: 12_000_000 }
  t.mock.method(Date, 'now', () => clock.now)
  const chat = 'double-click-chat'
  const view = mount(h(ExpandableImage, { href: media(chat, 'shot.png'), alt: 'Shot' }))
  await tokens.release()
  clock.now += 16 * 60 * 1000
  const image = view.container.querySelector('button')
  fire(image, 'onClick', leftClick)
  fire(image, 'onClick', leftClick)
  await tokens.release()
  assert.deepEqual(viewers(), [`${media(chat, 'shot.png')}?token=T1`])
})

test('an image used as a link label is part of the link, so one click opens one viewer', async t => {
  const tokens = gatedMediaTokens(t)
  const chat = 'linked-thumb-chat'
  const linkedThumb = {
    type: 'link', href: media(chat, 'full.png'), text: 'thumb',
    tokens: [{ type: 'image', href: media(chat, 'thumb.png'), text: 'Thumbnail' }],
  }
  const external = {
    type: 'link', href: 'https://example.com/build', text: 'badge',
    tokens: [{ type: 'image', href: 'https://example.com/badge.png', text: 'Build badge' }],
  }
  const view = mount(h('p', null, h(InlineContent, { tokens: [linkedThumb, external] })))
  const links = view.container.querySelectorAll('a')
  assert.equal(links.length, 2)
  for (const link of links) {
    assert.equal(link.querySelectorAll('button').length, 0, 'no second control inside a link')
    assert.equal(link.querySelectorAll('.md-image-frame').length, 1, 'the thumbnail still shows')
  }
  await tokens.release()
  fire(links[0], 'onClick', leftClick)
  await tokens.release()
  assert.deepEqual(viewers(), [`${media(chat, 'full.png')}?token=T1`])
  fire(document.body.querySelector('[data-viewer]'), 'onClick', {})
  assert.deepEqual(viewers(), [], 'one dismissal closes it')
})

test('an image used as a workspace file link label opens the file, never a viewer', () => {
  const linkedFile = {
    type: 'link', href: '/shell/?file=%2Fdata%2Freport.pdf', text: 'report',
    tokens: [{ type: 'image', href: 'https://example.com/cover.png', text: 'Cover' }],
  }
  const opened = []
  const view = mount(h('p', null, h(InlineContent, {
    tokens: [linkedFile], onInternalNav: url => opened.push(url.searchParams.get('file')),
  })))
  const link = view.container.querySelector('a')
  assert.equal(link.querySelectorAll('button').length, 0, 'no second control inside the link')
  assert.equal(link.querySelectorAll('.md-image-frame').length, 1, 'the image still shows')
  fire(link, 'onClick', leftClick)
  assert.deepEqual(opened, ['/data/report.pdf'])
  assert.deepEqual(viewers(), [])
})
