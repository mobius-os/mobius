/* Image views read as one "Viewed N images" line whose thumbnails show
   without a tap, in a fixed-height strip. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: ActivityStretch } = await vite.ssrLoadModule('/src/components/ChatView/ActivityStretch.jsx')
const { viewedImagesLabel } = await vite.ssrLoadModule('/src/components/ChatView/ViewedImages.jsx')

const view = (path, status = 'done', id = path) => ({
  item: { type: 'tool', tool: 'Read', input: path, status, tool_use_id: id },
})

function render(entries, live = false) {
  return renderToStaticMarkup(createElement(ActivityStretch, {
    entries, chatId: 'chat-1', surfaceKey: 'm1', live,
  }))
}

test('image views name their count, in the right tense', () => {
  const done = { status: 'done' }
  assert.equal(viewedImagesLabel([done], false), 'Viewed an image')
  assert.equal(viewedImagesLabel([done, done, done], false), 'Viewed 3 images')
  assert.equal(viewedImagesLabel([done, { status: 'running' }], false), 'Viewing 2 images')
})

test('a run of image views draws one line with one tile per picture, open by default', () => {
  const html = render([
    view('/data/chats/chat-1/uploads/a.png'),
    view('/data/chats/chat-1/media/b.png'),
    view('/tmp/elsewhere.png'),
  ])
  assert.match(html, /Viewed 3 images/)
  assert.equal(html.match(/class="chat__viewed-strip"/g)?.length, 1)
  assert.equal(html.match(/role="listitem"/g)?.length, 3)
  // A path this chat cannot serve still holds its place, marked unavailable.
  assert.match(html, /elsewhere\.png, preview unavailable/)
  // The exact steps stay behind the header until it is opened.
  assert.match(html, /class="chat__activity-timeline" hidden=""/)
})

test('a lone image view also shows its thumbnail rather than a bare path', () => {
  const html = render([view('/data/chats/chat-1/uploads/image.png')])
  assert.match(html, /Viewed an image/)
  assert.match(html, /chat__viewed-strip/)
  assert.doesNotMatch(html, /\/data\/chats/)
})
