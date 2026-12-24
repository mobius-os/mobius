/* Image views read as one "Viewed N images" line whose thumbnails show
   without a tap, in a fixed-height strip. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { click, h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: ActivityStretch } = await vite.ssrLoadModule('/src/components/ChatView/ActivityStretch.jsx')
const { default: ViewedImages, viewedImagesLabel } = await vite.ssrLoadModule('/src/components/ChatView/ViewedImages.jsx')
const { default: ToolBlock } = await vite.ssrLoadModule('/src/components/ChatView/ToolBlock.jsx')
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

// Mounts `render` over a server whose picture files are all gone; `stored`
// answers the read of the step's own saved result.
const picture = 'data:image/png;base64,aGVsbG8='
const savedPicture = async () => new Response('{"type":"image","source":{"type":"base64","data":"aGVsbG8=","media_type":"image/png"}}')
const deletedView = {
  type: 'tool', tool: 'Read', status: 'done', tool_use_id: 'tu_1',
  input: '/data/agent-scratch/chat-1/test-failed-1.png',
  output_truncated: true, output: '{"type": "image", "source": {"type": "base64", "data": "aGV…',
}
const strip = item => h(ViewedImages, { entries: [{ item, idx: 0 }], chatId: 'chat-1', surfaceKey: 'm1' })
const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

async function withoutFiles(stored, run) {
  const requested = []
  const saved = { fetch: globalThis.fetch, Image: window.Image }
  globalThis.fetch = async (url, options) => {
    const path = String(url)
    requested.push(path)
    if (path.includes('/media-token')) return Response.json({ token: 'media' })
    if (path.includes('/chats/chat-1/tool-output/tu_1')) return stored(options)
    return new Response('', { status: 404 })
  }
  window.Image = class {
    async decode() {
      if (this.src !== picture) throw new Error('gone')
      Object.assign(this, { naturalWidth: 40, naturalHeight: 30, complete: true })
    }
  }
  try {
    await run(requested)
  } finally {
    unmountAll()
    globalThis.fetch = saved.fetch
    window.Image = saved.Image
  }
}
const shown = view => view.container.querySelector('img')?.getAttribute('src')
const tile = view => view.container.querySelector('.chat__viewed-thumb')?.getAttribute('aria-label')

for (const [name, input] of [
  ['whose file was deleted', deletedView.input],
  ['from another chat', '/data/chats/chat-2/uploads/other.png'],
]) test(`a picture ${name} still shows, from the step's own stored result`, () => withoutFiles(savedPicture, async requested => {
  const view = mount(strip({ ...deletedView, input }))
  await settle()
  assert.equal(shown(view), picture)
  assert.ok(!requested.some(path => path.includes('/chat-2/')), 'another chat is never asked')
}))

test('a picture whose stored result is gone too says it has expired, on its tile and in its step', () => (
  withoutFiles(async () => new Response('', { status: 404 }), async () => {
    const view = mount(strip(deletedView))
    await settle()
    assert.equal(shown(view), undefined)
    assert.equal(tile(view), 'test-failed-1.png, preview expired')
    assert.match(view.container.textContent, /Expired/)
    const step = mount(h(ToolBlock, { t: deletedView, chatId: 'chat-1', disclosureKey: 'expired-step' }))
    await act(async () => { click(step.container.querySelector('button')) })
    await settle()
    assert.match(step.container.textContent, /Preview expired/)
  })
))

test('a view whose file was already gone while it ran shows its picture once it is done', () => withoutFiles(savedPicture, async () => {
  const view = mount(strip({ ...deletedView, status: 'running', output: undefined, output_truncated: undefined }))
  await settle()
  assert.equal(shown(view), undefined)
  assert.equal(tile(view), 'test-failed-1.png, loading', 'the agent may still be writing the file')
  view.rerender(strip(deletedView))
  await settle()
  assert.equal(shown(view), picture)
}))

test('closing a step stops the download of its stored picture', async () => {
  let signal
  await withoutFiles(options => new Promise(() => { signal = options.signal }), async () => {
    mount(strip(deletedView))
    await settle()
    assert.equal(signal.aborted, false)
  })
  assert.equal(signal.aborted, true)
})

test('the opened step shows the stored picture too', () => withoutFiles(savedPicture, async () => {
  const view = mount(h(ToolBlock, { t: deletedView, chatId: 'chat-1', disclosureKey: 'step' }))
  await act(async () => { click(view.container.querySelector('button')) })
  await settle()
  assert.equal(shown(view), picture)
}))

test('a step keeps the picture the agent saw after a later step reuses its file name', () => withoutFiles(savedPicture, async requested => {
  // The path now holds another picture; asking for it would show the wrong one.
  const view = mount(strip(deletedView))
  await settle()
  assert.equal(shown(view), picture)
  assert.ok(!requested.some(path => path.includes('/media-token')), 'the replaced file is never asked for')
}))

test('opening the row lists exact paths and leaves the picture to its tile', () => withoutFiles(savedPicture, async () => {
  const failed = { ...deletedView, tool_use_id: 'tu_2', input: '/tmp/missing.png', output_exit_code: 1 }
  const view = mount(h(ViewedImages, {
    entries: [{ item: deletedView, idx: 0 }, { item: failed, idx: 1 }], chatId: 'chat-1', surfaceKey: 'paths',
  }))
  await settle()
  await act(async () => { click(view.container.querySelector('button')) })
  await settle()
  const paths = view.container.querySelectorAll('.chat__viewed-path').map(row => row.textContent)
  assert.deepEqual(paths, [deletedView.input, '/tmp/missing.png (could not be viewed)'])
  assert.equal(view.container.querySelectorAll('img').length, 1)
}))

test('opening the row leaves a picture that is still loading alone', async () => {
  let asked = 0
  let arrive
  const arriving = new Promise(resolve => { arrive = resolve })
  await withoutFiles(async () => { asked += 1; await arriving; return savedPicture() }, async () => {
    const view = mount(strip(deletedView))
    await settle()
    for (let i = 0; i < 2; i += 1) {
      await act(async () => { click(view.container.querySelector('button')) })
      await settle()
    }
    arrive()
    await settle()
    assert.equal(asked, 1)
    assert.equal(shown(view), picture)
  })
})

test('a picture that failed to load is tried again when its row or step is opened again', async () => {
  for (const row of [
    h(ViewedImages, { entries: [{ item: deletedView, idx: 0 }], chatId: 'chat-1', surfaceKey: 'retry-row' }),
    h(ToolBlock, { t: deletedView, chatId: 'chat-1', disclosureKey: 'retry-step' }),
  ]) {
    let up = false
    await withoutFiles(() => (up ? savedPicture() : new Response('', { status: 503 })), async () => {
      const view = mount(row)
      const toggle = async () => {
        await act(async () => { click(view.container.querySelector('button')) })
        await settle()
      }
      await toggle()
      assert.equal(shown(view), undefined)
      assert.doesNotMatch(view.container.innerHTML || view.container.textContent, /expired/i, 'a busy server is not an expired picture')
      up = true
      await toggle()
      await toggle()
      assert.equal(shown(view), picture)
    })
  }
})
