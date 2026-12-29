/* An app's models are managed in the app: it opens the shell's sheet, and Settings only says when its provider runs background tasks. */
import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { finishAppModelControls } from '../appModelControls.js'
import { connectedProvidersFirst, moveConnectedProvider } from '../backgroundProviderOrder.js'
import { retireStaleAppModelControls, serveAppModelControlsRequest } from '../../components/AppCanvas/appFrameProtocol.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: SettingsView } = await vite.ssrLoadModule('/src/components/SettingsView/SettingsView.jsx')
const { default: AppModelControls } = await vite.ssrLoadModule('/src/components/AppCanvas/AppModelControls.jsx')
const { authQueries, modelQueries, settingsQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
after(() => vite.close())

function host({ visible = true, ownerShell = true, providesModels = true } = {}) {
  const replies = []
  const frame = () => ({ postMessage: message => replies.push(message) })
  const live = frame()
  const buffered = frame()
  const pendingRef = { current: null }
  const setPending = () => {}
  return {
    live, buffered, replies, pendingRef,
    ask: (source, requestId = 'r1') => serveAppModelControlsRequest({
      message: { type: 'moebius:model-controls', requestId }, source, visible, ownerShell, providesModels,
      frames: new Map([[1, { contentWindow: live }], [2, { contentWindow: buffered }]]), liveVersion: 1, pendingRef, setPending,
    }),
    close: () => finishAppModelControls({ pendingRef, setPending, result: { ok: true } }),
    retire: (liveVersion) => retireStaleAppModelControls({ pendingRef, setPending, visible, liveVersion }),
  }
}

test('the visible app opens its model controls and hears when they close', () => {
  const shell = host()
  assert.equal(shell.ask(shell.live), true)
  assert.equal(shell.pendingRef.current.requestId, 'r1')
  shell.ask(shell.live, 'r2')
  assert.equal(shell.pendingRef.current.requestId, 'r1', 'a second request does not replace the open sheet')
  shell.close()
  assert.deepEqual(shell.replies.map(({ type, requestId, ok = false }) => [type, requestId, ok]), [
    ['moebius:model-controls-ack', 'r1', false],
    ['moebius:model-controls-result', 'r2', false],
    ['moebius:model-controls-result', 'r1', true],
  ])
})

test('only a visible live app that provides models, in the owner\'s own shell, may open the controls', () => {
  for (const options of [{ visible: false }, { ownerShell: false }, { providesModels: false }]) {
    const shell = host(options)
    shell.ask(shell.live)
    assert.equal(shell.pendingRef.current, null, JSON.stringify(options))
    assert.equal(shell.replies.length, 1)
    assert.equal(shell.replies[0].type, 'moebius:model-controls-result')
    assert.ok(shell.replies[0].cancelled || shell.replies[0].error)
  }
  const shell = host()
  shell.ask(shell.buffered)
  assert.equal(shell.pendingRef.current, null, 'a buffered frame is not the app on screen')
})

test('the controls close with the frame that opened them', () => {
  const shell = host()
  shell.ask(shell.live)
  shell.retire(1)
  assert.ok(shell.pendingRef.current)
  shell.retire(2)
  assert.equal(shell.pendingRef.current, null)
  assert.equal(shell.replies.at(-1).cancelled, true)
})

const row = (provider, enabled, model = null) => ({ provider, enabled, model, effort: enabled ? 'medium' : null })

function render(element, { background, connected = ['claude', 'codex', 'app-52'] }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, enabled: false } } })
  try {
    client.setQueryData(settingsQueries.owner.key, { provider: 'claude', background_agents: { providers: background } })
    client.setQueryData(authQueries.provider.statuses.key, Object.fromEntries(
      ['claude', 'codex', 'mobius', 'gemini', 'app-52'].map(id => [id, {
        name: id === 'app-52' ? 'Fireworks' : id, configured: connected.includes(id), authenticated: connected.includes(id), available: true,
      }])))
    client.setQueryData(modelQueries.registry.key, { providers: {
      claude: [{ id: 'claude-x', label: 'Claude X' }],
      'app-52': [{ id: 'glm', label: 'GLM' }, { id: 'tuned', label: 'My tuned model' }],
    } })
    client.setQueryData(modelQueries.prefs.key, { hidden_ids: ['tuned'] })
    return renderToStaticMarkup(createElement(QueryClientProvider, { client }, element))
  } finally {
    client.clear()
  }
}

const saved = [row('claude', true, 'claude-x'), row('app-52', true, 'glm'), row('codex', true, 'gpt-x')]

test('Settings lists the built-in providers and not an app\'s', () => {
  const html = render(createElement(SettingsView, { active: true }), { background: saved })
  assert.match(html, /aria-label="Claude Code provider settings"/)
  assert.doesNotMatch(html, /Fireworks provider settings|Move Fireworks/)
})

test('Settings says when an app runs background tasks, and numbers its own rows around it', () => {
  // Read as text around the app's name, which is a button.
  const settings = background => render(createElement(SettingsView, { active: true }), { background })
    .replace(/<button type="button" class="settings-link">Fireworks<\/button>/g, '[Fireworks]')
  const between = settings(saved)
  assert.match(between, /\[Fireworks\] also runs background tasks and is tried after Claude Code\. Change this in the app\. If you don’t see model settings there, update the app\./)
  assert.match(between, /aria-label="Claude Code background priority 1"/)
  assert.match(between, /aria-label="OpenAI Codex background priority 3"/)
  const first = settings([saved[1], saved[0], saved[2]])
  assert.match(first, /\[Fireworks\] also runs background tasks and is tried first\./)
  assert.match(first, /aria-label="Claude Code background priority 2"/)
  // With every listed provider set to None it is still named.
  assert.match(settings([row('claude', false), saved[1], row('codex', false)]), /\[Fireworks\] also runs background tasks and is tried first\./)
  // One that runs none is not in the order.
  const idle = settings([row('app-52', false), saved[0], saved[2]])
  assert.doesNotMatch(idle, /Fireworks/)
  assert.match(idle, /aria-label="Claude Code background priority 1"/)
})

test('reordering the listed providers leaves an app\'s place in the priority alone', () => {
  const listed = new Set(['claude', 'codex'])
  const next = moveConnectedProvider(saved, 1, 0, listed)
  assert.deepEqual(next.map(entry => entry.provider), ['codex', 'app-52', 'claude'])
  assert.deepEqual(connectedProvidersFirst(next, listed).map(entry => entry.provider), ['codex', 'claude', 'app-52'])
})

test('the app\'s controls show its models, their picker switches, and its background model and order', () => {
  const html = render(createElement(AppModelControls, { appId: 52, onClose() {} }), { background: saved })
  assert.match(html, /<h2[^>]*>Fireworks models</)
  assert.match(html, /GLM[\s\S]*role="switch"[^>]*aria-checked="true"/)
  assert.match(html, /My tuned model[\s\S]*role="switch"[^>]*aria-checked="false"/)
  assert.match(html, /Fireworks background model: GLM/)
  assert.match(html, /Tried after Claude Code/)
  assert.doesNotMatch(html, /Claude X/)
})

test('the order shows only while the app runs background tasks, and nothing is offered before it is connected', () => {
  const controls = createElement(AppModelControls, { appId: 52, onClose() {} })
  const off = render(controls, { background: [saved[0], row('app-52', false)] })
  assert.match(off, /Fireworks background model: None/)
  assert.doesNotMatch(off, /Use Fireworks earlier/)
  const disconnected = render(controls, { background: saved, connected: ['claude'] })
  assert.match(disconnected, /Connect Fireworks in this app first/)
  assert.doesNotMatch(disconnected, /role="switch"/)
})
