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
const { groupActivityRuns } = await vite.ssrLoadModule('/src/components/ChatView/activityGrouping.js')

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
  const failed = { status: 'done', output_exit_code: 1 }
  assert.equal(viewedImagesLabel([failed], false), 'Could not view an image')
  assert.equal(viewedImagesLabel([done, done, failed], false), 'Viewed 2 images, 1 failed')
})

test('a run of image views draws one line with one tile per picture, its steps closed', () => {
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

test('a picture from another chat is named as such, not loaded without a tap', () => {
  const html = render([view('/data/chats/chat-2/uploads/other.png')])
  assert.match(html, /other\.png, from another chat/)
  assert.doesNotMatch(html, /other\.png, loading/)
})

test('a failed view of a servable chat image shows no picture and is not counted as viewed', () => {
  // The path is a real chat upload, so only the failure can keep it from loading.
  const failed = { item: { type: 'tool', tool: 'Read', input: '/data/chats/chat-1/uploads/a.png', status: 'done', output_exit_code: 1, tool_use_id: 'f' } }
  const html = render([failed, view('/data/chats/chat-1/uploads/b.png')])
  assert.match(html, /Viewed an image, 1 failed/)
  assert.match(html, /a\.png, could not be viewed/)
  // No image reference: the tile is settled, not waiting on a load.
  assert.doesNotMatch(html, /a\.png, loading/)
  assert.match(html, /b\.png, loading/)
  assert.doesNotMatch(html, /<img/)
})

test('a settled Codex turn read back compactly keeps a tile for each of its views', () => {
  // The compact chat read keeps native views whole between folded commands
  // (chat_transcript._distinctive_activity), each with its own snapshot.
  const folded = { type: 'activity', tool_count: 2 }
  const views = [0, 1, 2].map(i => ({
    type: 'tool', tool: 'ViewImage', tool_use_id: `exec-${i}`, status: 'done',
    input: `/tmp/logo-${i}.png`, viewed_image_sha256: String(i).repeat(64),
    viewed_image_media: `viewed-${String(i).repeat(64)}.png`, raw_index: i + 2,
  }))
  const nodes = groupActivityRuns([folded, ...views, folded].map((item, idx) => ({ item, idx })))
  const strip = nodes.find(node => node.group)
  assert.equal(strip.group.length, 3)
  const html = render(strip.group)
  assert.match(html, /Viewed 3 images/)
  assert.equal(html.match(/role="listitem"/g)?.length, 3)
  for (const i of [0, 1, 2]) assert.match(html, new RegExp(`logo-${i}\\.png, loading`))
})
