/* The transcript re-renders on every streamed frame. An owner row's time and
   Copy row takes only values that do not change with the stream (its time,
   its text, whether it is revealed), so it is memoised and must not
   re-render while an unrelated reply streams. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const copyButtonId = '\0meta-row-copy-button'
const vite = await createSsrRenderServer({
  configFile: false,
  plugins: [{
    name: 'count-meta-row-renders',
    enforce: 'pre',
    resolveId(id, importer) {
      if (id === './MessageCopyButton.jsx' && /MessageMetaRow\.jsx$/.test(importer || '')) return copyButtonId
    },
    load(id) {
      if (id === copyButtonId) return `
        export const renders = { count: 0, read: null };
        export default function MessageCopyButton({ read }) {
          renders.count += 1;
          renders.read = read;
          return null;
        }
      `
    },
  }],
})
after(() => vite.close())
afterEach(unmountAll)

const { default: MessageMetaRow } = await vite.ssrLoadModule('/src/components/ChatView/MessageMetaRow.jsx')
const { renders } = await vite.ssrLoadModule(copyButtonId)

function Transcript({ streamingText, visible = false }) {
  return h('ul', null,
    h('li', null, h(MessageMetaRow, { timestamp: '2026-01-02T03:04:05', copyText: 'Owner text', visible })),
    h('li', null, streamingText))
}

test('an owner row does not re-render while an unrelated reply streams', () => {
  renders.count = 0
  const view = mount(h(Transcript, { streamingText: 'A' }))
  assert.equal(renders.count, 1)
  for (const text of ['A reply', 'A reply grows', 'A reply grows longer']) {
    view.rerender(h(Transcript, { streamingText: text }))
  }
  assert.equal(renders.count, 1, 'streamed frames leave the row alone')

  view.rerender(h(Transcript, { streamingText: 'A reply grows longer', visible: true }))
  assert.equal(renders.count, 2, 'revealing the row still renders it')
})

test('copyText copies that plain text', () => {
  mount(h(Transcript, { streamingText: '' }))
  assert.deepEqual(renders.read(), { plainText: 'Owner text' })
})
