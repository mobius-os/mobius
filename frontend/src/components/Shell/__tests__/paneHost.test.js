/* An overlay opened inside a workspace pane belongs to that pane: it mounts in
   the pane's host, centres there, and inerts only that pane, so the panes
   beside it stay usable. Window scope is explicit. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { h, mount, unmountAll } from '../../ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { PaneHostProvider, usePaneHostRefs } = await vite.ssrLoadModule('/src/components/ui/PaneHost.jsx')
const { default: ModelSheet } = await vite.ssrLoadModule('/src/components/ui/ModelSheet.jsx')
const { default: AgentChooserDialog } = await vite.ssrLoadModule('/src/components/ui/AgentChooserDialog.jsx')
const { authQueries, modelQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
afterEach(unmountAll)
after(() => vite.close())

const groups = [{ key: 'claude', label: 'Claude Code', models: [{ id: 'opus', name: 'Opus' }] }]
const sheet = props => h(ModelSheet, { open: true, onClose() {}, groups, provider: 'claude', model: 'opus', onPick() {}, ...props })

function Workspace({ settingsOverlay = null }) {
  const paneHostRef = usePaneHostRefs()
  const pane = (kind, content) => h('div', { className: `shell__view shell__${kind}-view`, ref: paneHostRef(kind, kind) },
    h(PaneHostProvider, { hostRef: paneHostRef(kind, kind) }, h('div', { className: `${kind}-content` }, kind), content))
  return h('div', { className: 'shell' }, pane('chat', null), pane('settings', settingsOverlay))
}

const settle = () => React.act(async () => {})

test('a sheet opened in one pane mounts in that pane and inerts only that pane', async () => {
  const view = mount(h(Workspace, { settingsOverlay: sheet() }))
  await settle()
  const layer = view.container.querySelector('.model-sheet__backdrop')
  assert.equal(layer.parentNode.className, 'shell__view shell__settings-view', 'it belongs to the Settings pane')
  assert.ok(layer.className.includes('overlay-layer--pane'))
  assert.equal(!!view.container.querySelector('.settings-content').inert, true, 'its own pane goes inert')
  assert.equal(!!view.container.querySelector('.chat-content').inert, false, 'the chat beside it stays usable')
  view.rerender(h(Workspace, {}))
  assert.equal(!!view.container.querySelector('.settings-content').inert, false, 'closing releases the pane')
})

test('the update agent chooser opens in the Settings pane, not over the window', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(modelQueries.registry.key, { claude: [{ id: 'opus', label: 'Opus' }] })
  client.setQueryData(modelQueries.prefs.key, {
    hidden_ids: [], recent_ids: [], selected_agent: { provider: 'claude', model: 'opus' },
  })
  client.setQueryData(authQueries.provider.statuses.key, { claude: { configured: true, available: true } })
  const chooser = h(AgentChooserDialog, { title: 'Update agent', onChoose() {}, onCancel() {} })
  const view = mount(h(Workspace, { settingsOverlay: chooser }), {
    wrap: node => h(QueryClientProvider, { client }, node),
  })
  await settle()
  const layer = view.container.querySelector('.agent-chooser')
  assert.equal(layer.parentNode.className, 'shell__view shell__settings-view', 'it belongs to the Settings pane')
  assert.ok(layer.className.includes('overlay-layer--pane'))
  assert.equal(!!view.container.querySelector('.chat-content').inert, false, 'the chat beside it stays usable')
  view.unmount()
  client.clear()
})

test('outside every pane an overlay covers the page; inside one, the pane', async () => {
  const outside = mount(sheet())
  await settle()
  const layer = document.body.querySelector('.model-sheet__backdrop')
  assert.ok(layer, 'a page without panes is its own single pane')
  assert.equal(layer.parentNode, document.body)
  assert.ok(layer.className.includes('overlay-layer--window'))
  outside.unmount()
})

test('pane host refs are stable per pane', () => {
  let refs
  function Probe() {
    const paneHostRef = usePaneHostRefs()
    refs = [paneHostRef('app', 7), paneHostRef('app', 7), paneHostRef('app', 8), paneHostRef('chat', 7)]
    return null
  }
  mount(h(Probe))
  assert.equal(refs[0], refs[1])
  assert.notEqual(refs[0], refs[2])
  assert.notEqual(refs[0], refs[3], 'kinds never collide on a shared key')
})
