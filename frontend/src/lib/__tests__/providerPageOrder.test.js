/* A provider page decides its section order once, when it opens: a sign-in
   notice that clears (the owner just reconnected) must not move Connection
   out from under them, because moving a focused section in the DOM drops its
   focus. The chat model list and model sheet are stubbed; the order is the
   page's own decision. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { h, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer({ plugins: [{
  name: 'provider-page-order-fixture', enforce: 'pre',
  transform(_source, id) {
    if (id.endsWith('/SettingsView/ChatModelsList.jsx')) return 'export default function ChatModelsList() { return null }'
    if (id.endsWith('/ui/ModelSheet.jsx')) return 'export default function ModelSheet() { return null }'
  },
}] })
const { default: ProviderPage } = await vite.ssrLoadModule('/src/components/SettingsView/ProviderPage.jsx')
after(() => vite.close())
afterEach(unmountAll)

const NOTICE = { label: 'Reconnect soon', title: 'Ends tomorrow' }

function page(props) {
  return h(ProviderPage, {
    provider: 'claude',
    info: { label: 'Claude', efforts: [] },
    models: [{ id: 'claude-opus-5', label: 'Claude Opus 5' }],
    configured: true,
    enabled: true,
    model: 'claude-opus-5',
    effort: '',
    onModelChange() {},
    onEffortChange() {},
    connection: h('button', { type: 'button', className: 'reconnect' }, 'Reconnect'),
    ...props,
  })
}

const sectionOrder = container => container.querySelectorAll('h2').map(heading => heading.textContent)

test('a sign-in notice that clears leaves Connection, and its focus, where they were', () => {
  const view = mount(page({ signInNotice: NOTICE }))
  assert.deepEqual(sectionOrder(view.container), ['Connection', 'Background tasks', 'Chat models'])
  const reconnect = view.container.querySelector('.reconnect')
  reconnect.focus()

  view.rerender(page({ signInNotice: null }))

  assert.deepEqual(sectionOrder(view.container), ['Connection', 'Background tasks', 'Chat models'])
  assert.equal(view.container.querySelector('.reconnect'), reconnect, 'the same Connection stays mounted')
  assert.equal(document.activeElement, reconnect)
})

test('a notice that appears after the page opened does not move Connection up', () => {
  const view = mount(page({ signInNotice: null }))
  view.rerender(page({ signInNotice: NOTICE }))
  assert.deepEqual(sectionOrder(view.container), ['Background tasks', 'Chat models', 'Connection'])
})

test('opening another provider in the same page decides its order afresh', () => {
  const view = mount(page({ signInNotice: null }))
  view.rerender(page({ provider: 'codex', info: { label: 'Codex', efforts: [] }, signInNotice: NOTICE }))
  assert.deepEqual(sectionOrder(view.container), ['Connection', 'Background tasks', 'Chat models'])
})
