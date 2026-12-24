/* Drive the real picker through failed saves, popover remount and provider Retry. */
import assert from 'node:assert/strict'
import { act, createElement, useRef, useState, useSyncExternalStore } from 'react'
import { after, afterEach, test } from 'node:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { click, mount, unmountAll } from './mountedRender.js'

const vite = await createSsrRenderServer({ configFile: false })
const { default: ChatSettingsPanel } = await vite.ssrLoadModule('/src/components/ChatView/ChatSettingsPanel.jsx')
const { modelQueries, authQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
const { clearProviderSwitch, getProviderSwitchState, subscribeProviderSwitch } =
  await vite.ssrLoadModule('/src/components/ChatView/providerSwitch.js')
after(() => vite.close())

const originalFetch = globalThis.fetch
let nextChat = 0
afterEach(() => {
  unmountAll()
  globalThis.fetch = originalFetch
})

const registry = {
  claude: [
    { id: 'claude-old', label: 'Claude Old' },
    { id: 'claude-new', label: 'Claude New' },
    { id: 'claude-no-effort', label: 'Claude No Effort', effort_levels: [] },
  ],
  codex: [{ id: 'codex-new', label: 'Codex New' }],
}
const initialEffective = {
  model: 'claude-old', effort: 'medium', effort_by_provider: { claude: 'medium' },
}
const configured = {
  claude: { configured: true, available: true },
  codex: { configured: true, available: true },
}

function button(container, label) {
  const found = container.querySelectorAll('button').find(node => node.textContent.includes(label))
  assert.ok(found, `missing button: ${label}`)
  return found
}

function selectedModel(container) {
  return container.querySelectorAll('.model-option__button')
    .find(node => node.getAttribute('aria-pressed') === 'true')?.textContent || ''
}

async function settle() {
  await act(async () => {
    await Promise.resolve()
    await new Promise(resolve => setImmediate(resolve))
  })
}

function setup(patchStatuses, { hasTurns = true, onNewChatChoice = null, picksHeld = false, answerPrefs = false } = {}) {
  const chatId = `settings-render-${++nextChat}`
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(modelQueries.registry.key, registry)
  client.setQueryData(modelQueries.prefs.key, { hidden_ids: [], recent_ids: [] })
  client.setQueryData(authQueries.provider.statuses.key, configured)
  const requests = []
  let patchIndex = 0
  let prefsReads = 0
  globalThis.fetch = async (url, options = {}) => {
    const path = new URL(url, 'https://fixture.test').pathname
    // Elsewhere a preferences read fails, which leaves the seeded ones in place.
    if (path === '/api/owner/model-prefs' && answerPrefs) {
      prefsReads += 1
      return Response.json(client.getQueryData(modelQueries.prefs.key))
    }
    if (path === `/api/chats/${chatId}` && options.method === 'PATCH') {
      const body = JSON.parse(options.body)
      requests.push({ kind: 'PATCH', body })
      const status = patchStatuses[patchIndex++] ?? 200
      return status === 200
        ? Response.json({ provider: 'claude', agent_settings_json: body.agent_settings_json,
          effective: { ...initialEffective, ...body.agent_settings_json,
            effort: body.agent_settings_json.effort ?? initialEffective.effort } })
        : Response.json({ detail: 'unavailable' }, { status })
    }
    if (path === `/api/chats/${chatId}/provider-switch` && options.method === 'POST') {
      const body = JSON.parse(options.body)
      requests.push({ kind: 'POST', body })
      return Response.json({ protocol: 'provider-switch-v1', provider: body.provider,
        switch_id: body.switch_id })
    }
    throw new Error(`unexpected request: ${options.method || 'GET'} ${path}`)
  }

  function Harness() {
    const [open, setOpen] = useState(true)
    const [turns, setTurns] = useState(hasTurns)
    const [accepted, setAccepted] = useState({ provider: 'claude', effective: initialEffective })
    const tail = useRef(Promise.resolve())
    const switchState = useSyncExternalStore(
      listener => subscribeProviderSwitch(chatId, listener),
      () => getProviderSwitchState(chatId),
    )
    return createElement('div', null,
      createElement('button', { onClick: () => setOpen(value => !value) },
        open ? 'Close picker' : 'Open picker'),
      createElement('button', { onClick: () => setTurns(true) }, 'Reply lands'),
      open && createElement(ChatSettingsPanel, {
        chatId, chat: {}, provider: accepted.provider, effective: accepted.effective,
        hasAssistantTurns: turns, settingsSaveTailRef: tail,
        providerSwitchState: switchState, onNewChatChoice, picksHeld,
        onChange: change => setAccepted(previous => ({ ...previous, ...change })),
      }),
    )
  }
  const view = mount(createElement(Harness), {
    wrap: node => createElement(QueryClientProvider, { client }, node),
  })
  return {
    chatId, client, requests, view,
    prefsReads: () => prefsReads,
    close: () => click(button(view.container, 'Close picker')),
    open: () => click(button(view.container, 'Open picker')),
    pick: label => click(button(view.container, label)),
    reply: () => click(button(view.container, 'Reply lands')),
    confirm: () => click(button(view.container, 'Switch provider')),
    retry: () => click(button(view.container, 'Switch provider')),
    finish: () => { view.unmount(); clearProviderSwitch(chatId); client.clear() },
  }
}

test('failed routine save blocks handoff, restores failed draft on reopen, then Retry saves before POST', async () => {
  const f = setup([500, 200])
  try {
    f.pick('Claude New')
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH'])
    f.close()
    f.open()
    await settle()
    assert.match(selectedModel(f.view.container), /Claude New/)
    assert.match(f.view.container.querySelector('[role="alert"]').textContent, /Could not save/)

    f.pick('Codex New')
    f.confirm()
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH'], 'failed source save cannot hand off')
    assert.match(f.view.container.querySelector('[role="alert"]').textContent, /Retry to save/)
    const switchId = getProviderSwitchState(f.chatId).request.switchId
    f.retry()
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH', 'PATCH', 'POST'])
    assert.equal(f.requests[1].body.agent_settings_json.model, 'claude-new')
    assert.equal(f.requests[2].body.switch_id, switchId)
    await settle()
    assert.equal(f.requests.length, 3, 'a successful Retry writes and hands off exactly once')
    assert.equal(getProviderSwitchState(f.chatId).status, 'success')
  } finally { f.finish() }
})

test('a failed explicit Retry stays announced and cannot POST until another successful retry', async () => {
  const f = setup([500, 500, 200])
  try {
    f.pick('Claude New')
    await settle()
    f.pick('Codex New')
    f.confirm()
    await settle()
    f.retry()
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH', 'PATCH'])
    assert.match(f.view.container.querySelector('[role="alert"]').textContent, /Retry to save/)
    f.retry()
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH', 'PATCH', 'PATCH', 'POST'])
  } finally { f.finish() }
})

test('a newer complete picker edit supersedes an old failed draft before reopening', async () => {
  const f = setup([500, 200])
  try {
    f.pick('Claude New')
    await settle()
    f.pick('Claude Old')
    await settle()
    f.close()
    f.open()
    await settle()
    assert.match(selectedModel(f.view.container), /Claude Old/)
    assert.equal(f.view.container.querySelector('[role="alert"]'), null)
    f.pick('Codex New')
    f.confirm()
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH', 'PATCH', 'POST'])
  } finally { f.finish() }
})

test('a failed no-effort model choice retains null through reopen and explicit retry', async () => {
  const f = setup([500, 200])
  try {
    f.pick('Claude No Effort')
    await settle()
    const choice = f.requests[0].body.agent_settings_json
    assert.equal(choice.effort, null)
    assert.equal(Object.hasOwn(choice.effort_by_provider, 'claude'), false)
    f.close()
    f.open()
    await settle()
    assert.match(selectedModel(f.view.container), /Claude No Effort/)
    f.pick('Codex New')
    f.confirm()
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH'])
    f.retry()
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH', 'PATCH', 'POST'])
    assert.deepEqual(f.requests[1].body.agent_settings_json, choice)
  } finally { f.finish() }
})

test('a failed other-provider choice is released once the chat has replies on its own provider', async () => {
  const f = setup([500, 200], { hasTurns: false })
  try {
    f.pick('Codex New')
    await settle()
    assert.equal(f.requests[0].body.provider, 'codex')
    assert.match(selectedModel(f.view.container), /Codex New/)
    f.reply()
    await settle()
    assert.match(selectedModel(f.view.container), /Claude Old/)
    assert.equal(f.view.container.querySelector('[role="alert"]'), null)
    f.close()
    f.open()
    await settle()
    assert.match(selectedModel(f.view.container), /Claude Old/, 'reopen does not restore the released choice')
    f.pick('Claude New')
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH', 'PATCH'])
    assert.equal(f.requests[1].body.agent_settings_json.model, 'claude-new')
    assert.equal(getProviderSwitchState(f.chatId)?.request ?? null, null)
    assert.match(selectedModel(f.view.container), /Claude New/)
  } finally { f.finish() }
})

test('a failed effort pick on a failed other-provider choice is released with it', async () => {
  const f = setup([500, 500, 200], { hasTurns: false })
  try {
    f.pick('Codex New')
    await settle()
    const other = f.view.container.querySelectorAll('button')
      .find(node => node.getAttribute('role') === 'radio' && node.getAttribute('aria-checked') !== 'true')
    assert.ok(other, 'an unselected effort step')
    click(other)
    await settle()
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH', 'PATCH'])
    assert.equal(f.requests[1].body.provider, 'codex')
    assert.equal(f.requests[1].body.agent_settings_json.model, 'codex-new')
    f.reply()
    await settle()
    assert.match(selectedModel(f.view.container), /Claude Old/)
    assert.equal(f.view.container.querySelector('[role="alert"]'), null)
    f.pick('Claude New')
    await settle()
    assert.equal(getProviderSwitchState(f.chatId)?.request ?? null, null)
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH', 'PATCH', 'PATCH'])
  } finally { f.finish() }
})

test('cancelling a staged switch keeps a held failed choice and its error', async () => {
  const f = setup([500])
  try {
    f.pick('Claude New')
    await settle()
    f.pick('Codex New')
    await settle()
    click(button(f.view.container, 'Cancel'))
    await settle()
    assert.match(selectedModel(f.view.container), /Claude New/)
    assert.match(f.view.container.querySelector('[role="alert"]').textContent, /Could not save/)
    assert.deepEqual(f.requests.map(request => request.kind), ['PATCH'])
  } finally { f.finish() }
})

function rowOrder({ view }) {
  return view.container.querySelectorAll('.model-option__title').map(node => node.textContent)
}

test('rows keep the order they opened in when a newer order arrives, until the next opening', async () => {
  const f = setup([])
  try {
    const opened = rowOrder(f)
    await act(async () => f.client.setQueryData(modelQueries.prefs.key, { hidden_ids: [], recent_ids: ['claude-new'] }))
    assert.notEqual(opened[0], 'Claude New')
    assert.deepEqual(rowOrder(f), opened)
    f.close()
    f.open()
    assert.equal(rowOrder(f)[0], 'Claude New')
  } finally { f.finish() }
})

test('a saved pick refreshes the default agent the next New Chat shows', async () => {
  const f = setup([200], { hasTurns: false, answerPrefs: true })
  try {
    await settle()
    const before = f.prefsReads()
    f.pick('Claude New')
    await settle()
    assert.ok(f.prefsReads() > before)
  } finally { f.finish() }
})

test('a chat still loading shows its models but takes no model or effort pick', async () => {
  const f = setup([], { picksHeld: true })
  try {
    const rows = f.view.container.querySelectorAll('.model-option__button')
    const steps = f.view.container.querySelectorAll('button')
      .filter(node => node.getAttribute('role') === 'radio')
    assert.ok(rows.length && steps.length)
    for (const control of [...rows, ...steps]) assert.ok(control.hasAttribute('disabled'))
  } finally { f.finish() }
})

test('a pick in a chat with no row yet goes to its creation, not to the server', async () => {
  const choices = []
  const f = setup([], { hasTurns: false, onNewChatChoice: choice => choices.push(choice) })
  try {
    f.pick('Codex New')
    await settle()
    assert.deepEqual(f.requests, [])
    assert.equal(choices.length, 1)
    assert.equal(choices[0].provider, 'codex')
    assert.equal(choices[0].agent_settings_json.model, 'codex-new')
    assert.match(selectedModel(f.view.container), /Codex New/)
  } finally { f.finish() }
})
