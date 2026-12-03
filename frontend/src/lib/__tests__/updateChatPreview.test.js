/* Drive the Settings repair preview in its own pane, without a real update. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement as h } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { click, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

Object.assign(window, { setTimeout, clearTimeout })
Object.assign(globalThis, { requestAnimationFrame: callback => setTimeout(callback, 0), cancelAnimationFrame: clearTimeout })

const vite = await createSsrRenderServer({ plugins: [{
  name: 'update-preview-transcript-fixture',
  transform(_source, id) {
    if (id.endsWith('/SettingsView/useUpdateAgentChoice.jsx')) return `
      let pendingChoice
      export function setPendingChoice(value) { pendingChoice = value }
      export default function useChoice() {
        return { chooseAgent: async () => pendingChoice || { model: 'example-model' } }
      }`
  },
}] })
const { PlatformUpdatesView } = await vite.ssrLoadModule('/src/components/SettingsView/PlatformUpdates.jsx')
await vite.ssrLoadModule('/src/components/SettingsView/UpdateChatPreview.jsx')
const { notifyChatRun, notifyChatRunsReopened } = await vite.ssrLoadModule('/src/lib/chatRunEvents.js')
const { default: usePlatformUpdates } = await vite.ssrLoadModule('/src/components/SettingsView/usePlatformUpdates.js')
const { platformStatusQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
const { setPendingChoice } = await vite.ssrLoadModule('/src/components/SettingsView/useUpdateAgentChoice.jsx')
const { writeErrorRecoveryAttempt } = await vite.ssrLoadModule('/src/lib/errorRecovery.js')
const { platformUpdateRepairEvidence, platformUpdateRepairFingerprint } = await vite.ssrLoadModule('/src/lib/platformUpdateRepair.js')
const originalFetch = globalThis.fetch
const originalSessionStorage = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
afterEach(() => {
  setPendingChoice(null)
  unmountAll()
  globalThis.fetch = originalFetch
  if (originalSessionStorage) Object.defineProperty(globalThis, 'sessionStorage', originalSessionStorage)
  else delete globalThis.sessionStorage
})
after(() => vite.close())

function fixture(width) {
  const opened = []
  const hostRef = { current: null }
  const update = {
    platform: { state: 'conflict', conflict_chat_id: 'repair-1' },
    phase: 'idle', resolve: async () => 'repair-1',
  }
  const settings = (active = true) => h(PlatformUpdatesView, {
    update, active, previewHostRef: hostRef, onOpenChat: id => opened.push(id),
  })
  const wrap = node => h('div', null,
    h('div', { className: 'other-pane' }),
    h('div', { ref: node => { if (node) node.clientWidth = width; hostRef.current = node } },
      h('div', { className: 'settings' }, node)))
  const view = mount(settings(), { wrap })
  return { view, opened, hostRef, settings,
    button: label => view.container.querySelectorAll('button').find(node => node.textContent === label) }
}

function useChatFetch(detail, status = 200) {
  globalThis.fetch = async (url, init) => {
    assert.match(String(url), /\/chats\/repair-[12]\?limit=20/)
    assert.ok(!init?.method || init.method === 'GET')
    return {
      ok: status === 200, status,
      json: async () => ({ title: 'Update repair', messages: [], offset: 0, total: 0, ...detail }),
    }
  }
}
async function find(view, text) {
  const panel = () => view.container.querySelector('[role="dialog"]')
  for (let i = 0; i < 40 && !panel()?.textContent.includes(text); i += 1) {
    await act(() => new Promise(resolve => setTimeout(resolve, 10)))
  }
  assert.ok(panel()?.textContent.includes(text), `preview reaches "${text}"`)
  return panel()
}

for (const [width, layout] of [[1400, 'dock'], [390, 'sheet']]) {
  test(`Finish in chat previews without navigating in a ${layout}`, async () => {
    useChatFetch(width === 390 ? { handoff: { kind: 'owner_input' } } : { pending_question_id: 'question' })
    const { view, opened, hostRef, button } = fixture(width)
    click(button('Finish in chat'))
    const panel = await find(view, 'Waiting for your answer')
    assert.match(panel.textContent, /Open chat to reply/)
    assert.doesNotMatch(panel.textContent, /\bKeep\b/)
    assert.equal(view.container.querySelector('textarea'), null)
    const layer = panel.closest('.integrated-chat-layer')
    assert.ok(layer.className.includes(`integrated-chat-layer--${layout}`))
    assert.equal(layer.parentNode, hostRef.current)
    assert.equal(!!view.container.querySelector('.settings').inert, layout === 'sheet')
    assert.equal(!!view.container.querySelector('.other-pane').inert, false)
    assert.deepEqual(opened, [])
    assert.equal(view.container.querySelector('.integrated-chat__open').getAttribute('href'),
      '/shell/?chat=repair-1&repair=1')
    click(view.container.querySelector('.integrated-chat__open'))
    assert.deepEqual(opened, ['repair-1'])
    assert.equal(view.container.querySelector('[role="dialog"]'), null)
  })
}

test('hiding Settings closes the preview and does not revive it when returning', async () => {
  useChatFetch({})
  const { view, opened, button, settings } = fixture(1400)
  click(button('Finish in chat'))
  await find(view, 'Update repair')
  view.rerender(settings(false))
  assert.equal(view.container.querySelector('[role="dialog"]'), null)
  view.rerender(settings())
  assert.equal(view.container.querySelector('[role="dialog"]'), null)
  assert.deepEqual(opened, [])
})

const reply = (body, status = 200) => ({ ok: status < 400, status, json: async () => body })
const reviewedTarget = 'b'.repeat(40)
function resolverFixtureStatus(status) {
  if (status.state !== 'conflict' || status.legacy_conflict) return status
  const unfinished = status.unfinished_update || { stage: 'resolve', action: 'restart', target_sha: status.checked_target_sha || reviewedTarget }
  return { ...status, unfinished_update: { resolver_episode: 'd'.repeat(64), resolver_target_sha: unfinished.target_sha, ...unfinished } }
}
function controllerFixture(initialPlatform, { activation = { level: 'live', required_actions: [] }, lostApply = false, lostApplyPlan = 'lost', applyAdmissionRefusal = false, chooseResolverAgent = async () => ({ model: 'example-model' }), missingResolverReply = false, previewTarget = null, overlaps = false, conflictApply = false, rollbackApply = false, finishRefusal = null } = {}) {
  let platform = { checked_target_sha: reviewedTarget, ...initialPlatform }
  let rebuild = { state: 'idle' }
  let holdStatus
  let holdCheck
  let holdCancel
  let holdRebuild
  let holdSend
  let holdCreate
  let holdResolver
  let holdProgress
  let holdPreview
  let holdPark
  let applySent = false
  const calls = []
  const opened = []
  const repairRequests = new Map()
  const sentRepairs = new Set()
  const prompts = []
  const missingChats = new Set()
  const sessionValues = new Map()
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: key => sessionValues.get(key) ?? null,
    setItem: (key, value) => sessionValues.set(key, value),
    removeItem: key => sessionValues.delete(key),
  } })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  globalThis.fetch = async (target, options) => {
    const path = String(target).split('/api').at(-1)
    calls.push(path)
    if (path === '/platform/status') {
      if (holdStatus) {
        const held = holdStatus
        holdStatus = null
        return held
      }
      return reply(resolverFixtureStatus(platform))
    }
    if (path.startsWith('/platform/unfinished-update?cancel_episode=')) {
      assert.equal(options.method, 'DELETE')
      assert.equal(path.split('=')[1], platform.unfinished_update.cancel_episode)
      platform = { state: 'up_to_date' }
      if (holdCancel) { const held = holdCancel; holdCancel = null; return held }
      return reply({}, 204)
    }
    if (path.startsWith('/platform/unfinished-update?legacy_episode=')) {
      assert.equal(options.method, 'DELETE')
      assert.equal(path.split('=')[1], platform.clearable_legacy_episode)
      platform = { state: 'up_to_date' }
      return reply({}, 204)
    }
    if (path === '/platform/conflict-resolver-chat') {
      const request = JSON.parse(options.body)
      assert.equal(request.agent?.model, 'example-model')
      assert.equal(request.resolver_episode, 'd'.repeat(64))
      assert.equal(request.target_sha, platform.unfinished_update?.target_sha || platform.checked_target_sha)
      if (missingResolverReply) {
        platform = { state: 'available', available: true, checked_target_sha: reviewedTarget }
        return reply({})
      }
      const id = missingChats.has('repair-1') ? 'repair-2' : 'repair-1'
      platform = { ...platform, conflict_chat_id: id }
      if (holdResolver) { const held = holdResolver; holdResolver = null; return held }
      return reply({ chat_id: id })
    }
    if (path === '/platform/check') {
      if (holdCheck) { const held = holdCheck; holdCheck = null; return held }
      return reply(platform.available || platform.unfinished_update ? platform : { state: 'up_to_date' })
    }
    if (path.startsWith('/platform/update-preview?')) {
      if (holdPreview) { const held = holdPreview; holdPreview = null; return held }
      return reply({
        actionable: true, plan_id: 'reviewed-plan', target_sha: previewTarget || platform.checked_target_sha || reviewedTarget,
        current_sha: 'a'.repeat(40), activation, conflict_paths: overlaps ? ['overlap.js'] : [],
      })
    }
    if (path === '/platform/park-for-agent') {
      platform = { ...platform, state: 'conflict', available: false,
        unfinished_update: { stage: 'resolve', action: 'restart', target_sha: reviewedTarget } }
      if (holdPark) { const held = holdPark; holdPark = null; return held }
      return reply(resolverFixtureStatus(platform).unfinished_update)
    }
    if (path === '/platform/apply') {
      assert.equal('preview' in JSON.parse(options.body), false, 'repair evidence never changes the Apply request')
      applySent = true
      if (applyAdmissionRefusal) return reply({ detail: {
        code: 'controller_unavailable', message: 'Deployment status is unavailable.', apply_not_started: true,
      } }, 503)
      if (rollbackApply) {
        const { target_sha } = JSON.parse(options.body)
        platform = { ...platform, state: 'rolled_back', rollback_target_sha: target_sha }
        return reply({ state: 'rolled_back', upstream_commit: target_sha, error: 'The previous source was restored.' })
      }
      if (conflictApply) {
        platform = { ...platform, state: 'conflict' }
        return reply({ state: 'conflict', upstream_commit: reviewedTarget, conflict_paths: ['overlap.js'],
          resolver_target_sha: reviewedTarget, resolver_episode: 'd'.repeat(64) })
      }
      return reply({ detail: 'Example apply error' }, lostApply ? 503 : 409)
    }
    if (path === '/platform/update-progress') {
      if (holdProgress) { const held = holdProgress; holdProgress = null; return held }
      return reply(lostApply && applySent
        ? { plan_id: lostApplyPlan, phase: 'failed', active: false, error: 'Conflict found', updated_at: 2 }
        : { updated_at: 1 })
    }
    if (path === '/health') return reply({ boot_id: 'before-restart' })
    if (path === '/admin/restart' || path.startsWith('/platform/restart?')) {
      return reply({ detail: finishRefusal || 'The prepared source cannot start.' }, 409)
    }
    if (path === '/admin/rebuild') {
      if (holdRebuild) { const held = holdRebuild; holdRebuild = null; return held }
      return reply(rebuild)
    }
    if (path === '/version') return reply({})
    if (path === '/chats' && options?.method === 'POST') {
      const { recovery_request_id: id, settings_update_repair: repair } = JSON.parse(options.body)
      assert.ok(id)
      assert.equal(repair, true)
      if (!repairRequests.has(id)) repairRequests.set(id, `agent-${repairRequests.size + 1}`)
      if (missingChats.has(repairRequests.get(id))) return reply({}, 409)
      if (holdCreate) { const held = holdCreate; holdCreate = null; return held }
      return reply({ id: repairRequests.get(id) })
    }
    if (/^\/chats\/agent-\d+\/messages$/.test(path)) {
      const { cid, content } = JSON.parse(options.body)
      sentRepairs.add(`${path}:${cid}`)
      prompts.push(content)
      if (holdSend) { const held = holdSend; holdSend = null; return held }
      return reply({})
    }
    const preview = path.match(/^\/chats\/(repair-[12]|agent-\d+)\?/)
    if (preview) {
      if (missingChats.has(preview[1])) return reply({}, 404)
      return reply({ title: `Update repair ${preview[1]}`, messages: [], offset: 0, total: 0 })
    }
    throw new Error(`Unexpected fixture request: ${path}`)
  }
  const hostRef = { current: null }
  let update
  function Controller({ active, refreshToken }) {
    update = usePlatformUpdates({ active, refreshToken, chooseAgent: chooseResolverAgent })
    return h(PlatformUpdatesView, { update, active, previewHostRef: hostRef, onOpenChat: id => opened.push(id) })
  }
  const settings = (shown, active = true, refreshToken) => h(QueryClientProvider, { client },
    h('div', { ref: node => { if (node) node.clientWidth = 1400; hostRef.current = node } },
      h('div', { className: 'settings' }, shown && h(Controller, { active, refreshToken }))))
  const view = mount(settings(true))
  return { view, settings, client, update: () => update, calls, opened, repairRequests, sentRepairs, prompts, missingChats,
    setPlatform: value => { platform = { checked_target_sha: reviewedTarget, ...value } },
    setRebuild: value => { rebuild = value },
    holdPreview: () => {
      let release
      holdPreview = new Promise(resolve => { release = resolve })
      return (body, status) => release(reply(body, status))
    },
    holdProgress: () => {
      let release
      holdProgress = new Promise(resolve => { release = resolve })
      return () => release(reply({ updated_at: 1 }))
    },
    holdPark: () => {
      let release
      holdPark = new Promise(resolve => { release = resolve })
      return (pending, status) => release(status
        ? reply(pending, status)
        : reply(resolverFixtureStatus({ state: 'conflict', unfinished_update: pending }).unfinished_update))
    },
    holdResolver: () => {
      let release
      holdResolver = new Promise(resolve => { release = resolve })
      return (id, status) => release(reply(id ? { chat_id: id } : { detail: 'Resolver temporarily unavailable.' }, status))
    },
    holdCreate: () => {
      let release
      holdCreate = new Promise(resolve => { release = resolve })
      return id => release(reply({ id }))
    },
    holdSend: () => {
      let release
      holdSend = new Promise(resolve => { release = resolve })
      return status => release(reply({}, status))
    },
    holdRebuild: () => {
      let release
      holdRebuild = new Promise(resolve => { release = resolve })
      return (body, status) => release(reply(body, status))
    },
    holdCancel: () => {
      let release
      holdCancel = new Promise(resolve => { release = resolve })
      return (response = reply({}, 204)) => release(response)
    },
    holdCheck: () => {
      let release
      holdCheck = new Promise(resolve => { release = resolve })
      return (body, status) => release(reply(resolverFixtureStatus(body), status))
    },
    holdStatus: () => {
      let release
      holdStatus = new Promise(resolve => { release = resolve })
      return (body, status) => release(reply(resolverFixtureStatus(body), status))
    },
    button: label => view.container.querySelectorAll('button').find(node => node.textContent === label) }
}

function preparedRestartStatus(episode) {
  return {
    state: 'up_to_date', release_discovery_unavailable: true,
    unfinished_update: {
      target_sha: reviewedTarget, stage: 'finish', action: 'restart', cancellable: true,
      cancel_episode: episode, restart_episode: episode,
    },
  }
}

test('an acknowledged Cancel retires the exact controls during a status outage', async () => {
  const selected = preparedRestartStatus('a'.repeat(64))
  const { view, settings, button, holdStatus, update } = controllerFixture(selected)
  await act(async () => {})
  const staleRead = holdStatus()
  view.rerender(settings(true, true, 'before-cancel'))
  await act(async () => {})
  const outage = holdStatus()
  assert.ok(button('Restart to finish'))
  click(button('Cancel update'))
  await act(async () => { outage({}, 503) })
  await act(async () => { staleRead(selected) })

  assert.ok(view.container.textContent.includes('Update status unavailable'))
  assert.equal(update().platform.unfinished_update, null)
  assert.equal(button('Cancel update'), undefined)
  assert.equal(button('Restart to finish'), undefined)
})

for (const status of [200, 202]) {
  test(`Cancel does not retire the preparation on an unexpected HTTP ${status}`, async () => {
    const episode = 'a'.repeat(64)
    const { button, calls, holdCancel, holdStatus, update } = controllerFixture(preparedRestartStatus(episode))
    await act(async () => {})
    const finishCancel = holdCancel()
    const failRead = holdStatus()
    let cancel
    await act(async () => {
      cancel = update().cancel(episode)
      finishCancel(status === 200
        ? new Response('<html>Unexpected page</html>', { status, headers: { 'Content-Type': 'text/html' } })
        : reply({}, status))
      failRead({}, 503)
      assert.equal(await cancel, false)
    })
    assert.equal(update().platform.unfinished_update.cancel_episode, episode)
    assert.ok(button('Cancel update'))
    assert.ok(button('Restart to finish'))
    assert.equal(calls.filter(path => path.startsWith('/platform/unfinished-update?')).length, 1)
  })
}

test('an older Cancel acknowledgment cannot remove a newer observed preparation', async () => {
  const selected = preparedRestartStatus('a'.repeat(64))
  const next = preparedRestartStatus('b'.repeat(64))
  const { view, settings, button, setPlatform, holdCancel, holdStatus, update } = controllerFixture(selected)
  await act(async () => {})
  const acknowledge = holdCancel()
  click(button('Cancel update'))
  setPlatform(next)
  view.rerender(settings(true, true, 'next-preparation'))
  await act(async () => {})
  assert.equal(update().platform.unfinished_update.cancel_episode, next.unfinished_update.cancel_episode)
  const outage = holdStatus()
  await act(async () => { acknowledge(); outage({}, 503) })
  assert.equal(update().platform.unfinished_update.cancel_episode, next.unfinished_update.cancel_episode)
})

for (const read of ['status', 'check']) {
  test(`a current ${read} failure no longer offers the previous release as available`, async () => {
    const { button, view, settings, holdStatus, holdCheck, update } = controllerFixture({
      state: 'available', available: true,
    })
    await act(async () => {})
    assert.ok(button('Review update'))
    if (read === 'check') {
      const failCheck = holdCheck()
      await act(async () => {
        const check = update().check()
        failCheck({}, 503)
        await check
      })
    } else {
      const failStatus = holdStatus()
      view.rerender(settings(true, true, 'failed-status'))
      await act(async () => { failStatus({}, 503) })
    }

    assert.equal(update().platform.status_unavailable, true)
    assert.equal(button('Review update'), undefined)
    assert.ok(view.container.textContent.includes('Update status unavailable'))
  })
}

for (const status of [200, 503]) {
  test(`an older Check response (${status}) cannot overwrite a newer resolver observation`, async () => {
    const initial = { state: 'conflict', conflict_chat_id: 'repair-1' }
    const current = preparedRestartStatus('b'.repeat(64))
    const { holdCheck, setPlatform, update } = controllerFixture(initial)
    await act(async () => {})
    const finishCheck = holdCheck()
    let check
    await act(async () => { check = update().check() })
    setPlatform(current)
    await act(async () => { notifyChatRun('repair-1') })
    assert.equal(update().platform.unfinished_update.restart_episode, current.unfinished_update.restart_episode)
    await act(async () => { finishCheck(initial, status); await check })

    assert.equal(update().platform.unfinished_update.restart_episode, current.unfinished_update.restart_episode)
    assert.notEqual(update().platform.status_unavailable, true)
    assert.equal(update().checkResult, '')
  })
}

test('an older resolver status response cannot overwrite a newer Check', async () => {
  const initial = { state: 'conflict', conflict_chat_id: 'repair-1' }
  const current = preparedRestartStatus('b'.repeat(64))
  const { holdStatus, setPlatform, update } = controllerFixture(initial)
  await act(async () => {})
  const finishRead = holdStatus()
  await act(async () => { notifyChatRun('repair-1') })
  setPlatform(current)
  await act(async () => { await update().check() })
  await act(async () => { finishRead(initial) })

  assert.equal(update().platform.unfinished_update.restart_episode, current.unfinished_update.restart_episode)
})

test('a newly created repair stays followed after its preview closes', async () => {
  const { view, button, calls, setPlatform } = controllerFixture({ state: 'conflict' })
  await act(async () => {})
  click(button('Finish update'))
  await find(view, 'Update repair')
  assert.equal(calls.filter(path => path === '/platform/conflict-resolver-chat').length, 1)
  assert.ok(button('Finish in chat'))
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await act(async () => {})
  const count = calls.filter(path => path === '/platform/status').length
  await act(async () => { notifyChatRun('another-chat') })
  assert.equal(calls.filter(path => path === '/platform/status').length, count)
  setPlatform({ state: 'up_to_date' })
  await act(async () => { notifyChatRun('repair-1'); notifyChatRunsReopened() })
  assert.equal(calls.filter(path => path === '/platform/status').length, count + 2)
  assert.equal(view.container.querySelector('[role="dialog"]'), null)
  assert.ok(button('Check for updates'), 'the completed repair replaces the conflict action')
})

test('a confirmed resolver reopens read-only before its binding appears in status', async () => {
  const { view, button, calls, holdStatus, setPlatform } = controllerFixture({ state: 'conflict' })
  await act(async () => {})
  const firstStatus = holdStatus()
  click(button('Finish update'))
  await find(view, 'Update repair repair-1')

  const afterClose = holdStatus()
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await act(async () => {})
  click(button('Finish in chat'))
  await find(view, 'Update repair repair-1')
  assert.equal(calls.filter(path => path === '/platform/conflict-resolver-chat').length, 1)
  assert.ok(calls.filter(path => path === '/platform/status').length >= 3)

  setPlatform({ state: 'up_to_date' })
  await act(async () => { notifyChatRun('repair-1') })
  assert.ok(button('Check for updates'), 'the confirmed resolver was followed while status lagged')
  await act(async () => { firstStatus({ state: 'conflict' }); afterClose({ state: 'conflict' }) })
  assert.ok(button('Check for updates'), 'older snapshots cannot restore the binding')
})

test('a status read started before Park cannot discard its confirmed resolver', async () => {
  const { view, update, button, calls, holdResolver, holdStatus } = controllerFixture({
    state: 'available', available: true,
  }, { overlaps: true })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const stale = holdStatus()
  await act(async () => { void update().refreshUpdateStatus() })
  const confirm = holdResolver()
  click(button('Fix with an agent'))
  await act(async () => {})
  assert.equal(calls.filter(path => path === '/platform/conflict-resolver-chat').length, 1)
  await act(async () => { stale({ state: 'available', available: true, checked_target_sha: reviewedTarget }); confirm('repair-1') })
  await find(view, 'Update repair repair-1')
})

test('Cancel uses the displayed candidate episode and does not retarget a stale selection', async () => {
  const old = '1'.repeat(64)
  const current = '2'.repeat(64)
  const status = episode => ({ state: 'conflict', unfinished_update: {
    stage: 'resolve', action: 'replace', target_sha: reviewedTarget,
    cancellable: true, cancel_episode: episode,
  } })
  const { button, calls, setPlatform, update } = controllerFixture(status(old))
  await act(async () => {})
  setPlatform(status(current))
  await act(async () => { await update().refreshUpdateStatus() })
  await act(async () => { assert.equal(await update().cancel(old), false) })
  assert.ok(!calls.some(path => path.startsWith('/platform/unfinished-update?')))
  click(button('Cancel update'))
  await act(async () => {})
  assert.deepEqual(calls.filter(path => path.startsWith('/platform/unfinished-update?')),
    [`/platform/unfinished-update?cancel_episode=${current}`])
})

for (const action of ['resolve', 'resume']) {
  test(`an old card’s ${action} cannot act on a newly read episode for the same release`, async () => {
    const status = (episode, chatId) => ({
      state: 'conflict', conflict_chat_id: chatId, unfinished_update: {
        stage: 'resolve', action: 'replace', target_sha: reviewedTarget,
        resolver_target_sha: reviewedTarget, resolver_episode: episode,
      },
    })
    const { update, calls, setPlatform } = controllerFixture(status('a'.repeat(64), action === 'resume' ? 'repair-1' : null))
    await act(async () => {})
    const oldAction = update()[action]
    setPlatform(status('d'.repeat(64), action === 'resume' ? 'repair-2' : null))
    await act(async () => {
      await update().refreshUpdateStatus()
      assert.equal(await oldAction(), null)
    })
    assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
  })
}

test('a targetless legacy record leaves the actual prepared update actionable', async () => {
  const { button, calls } = controllerFixture({
    state: 'conflict', legacy_conflict: true, unfinished_update: {
      stage: 'finish', action: 'replace', target_sha: reviewedTarget,
      cancellable: true, cancel_episode: 'e'.repeat(64),
    },
  })
  await act(async () => {})
  assert.equal(button('Clear old update record'), undefined)
  assert.ok(button('Cancel update'))
  click(button('Finish update'))
  await act(async () => {})
  assert.ok(calls.some(path => path.startsWith('/platform/update-preview?') && path.includes('intent=finish')))
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
})

test('a legacy conflict offers explicit marker recovery rather than starting an agent', async () => {
  const { button, calls } = controllerFixture({
    state: 'conflict', legacy_conflict: true, clearable_legacy_episode: 'e'.repeat(64),
  })
  await act(async () => {})
  assert.equal(button('Finish update'), undefined)
  click(button('Clear old update record'))
  await act(async () => {})
  assert.ok(calls.includes(`/platform/unfinished-update?legacy_episode=${'e'.repeat(64)}`))
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
  assert.ok(button('Check for updates'))
})

test('a stale Park refusal returns to Updates without opening a different resolver', async () => {
  const { view, button, calls, holdPark, setPlatform } = controllerFixture({
    state: 'available', available: true,
  }, { overlaps: true })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const refusePark = holdPark()
  click(button('Fix with an agent'))
  await act(async () => {})
  setPlatform({ state: 'conflict', unfinished_update: {
    stage: 'resolve', target_sha: reviewedTarget, resolver_episode: 'f'.repeat(64),
  } })
  await act(async () => {
    refusePark({ detail: { code: 'update_plan_stale', message: 'Review the current update.' } }, 409)
  })
  assert.match(view.container.textContent, /Review the current update/)
  assert.equal(button('Fix with an agent'), undefined)
  assert.ok(button('Back to Updates'))
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
})

test('a stale available read during Park triggers one exact reconciliation before resolver start', async () => {
  const { view, update, button, calls, holdPark, setPlatform } = controllerFixture({
    state: 'available', available: true,
  }, { overlaps: true })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const acceptPark = holdPark()
  click(button('Fix with an agent'))
  await act(async () => {})
  setPlatform({ state: 'available', available: true })
  await act(async () => { await update().refreshUpdateStatus() })
  const parked = { stage: 'resolve', action: 'restart', target_sha: reviewedTarget }
  setPlatform({ state: 'conflict', unfinished_update: parked })
  const start = calls.length
  await act(async () => { acceptPark(parked) })
  await find(view, 'Update repair repair-1')
  const after = calls.slice(start)
  const resolverAt = after.indexOf('/platform/conflict-resolver-chat')
  assert.ok(resolverAt >= 0)
  assert.deepEqual(after.slice(0, resolverAt), ['/platform/status'])
  assert.equal(calls.filter(path => path === '/platform/park-for-agent').length, 1)
})

test('a resolver picker cannot dispatch after deployment status goes offline', async () => {
  let choose
  const picker = new Promise(resolve => { choose = resolve })
  const { update, button, calls, holdRebuild } = controllerFixture({ state: 'conflict' }, {
    chooseResolverAgent: () => picker,
  })
  await act(async () => {})
  click(button('Finish update'))
  await act(async () => {})
  const failRead = holdRebuild()
  await act(async () => { await update().refreshUpdateStatus(); failRead({}, 503) })
  await act(async () => { choose({ model: 'example-model' }) })
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
  assert.ok(button('Recheck status'))
})

test('a successful Park with a refused resolver offers recheck and an exit, without repeating Park', async () => {
  const { view, button, calls, holdResolver, setPlatform } = controllerFixture({ state: 'available', available: true }, { overlaps: true })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const refuse = holdResolver()
  click(button('Fix with an agent'))
  await act(async () => {})
  await act(async () => { refuse(null, 409) })
  setPlatform({ state: 'conflict', unfinished_update: { stage: 'resolve', action: 'restart', target_sha: reviewedTarget } })
  assert.ok(button('Back to Updates'))
  click(button('Recheck status'))
  await act(async () => {})
  click(button('Back to Updates'))
  await act(async () => {})
  assert.equal(view.container.querySelector('[aria-labelledby="urm-title"]'), null)
  assert.ok(button('Finish update'))
  assert.equal(calls.filter(path => path === '/platform/park-for-agent').length, 1)
  assert.equal(calls.filter(path => path === '/platform/conflict-resolver-chat').length, 1)
})

test('Apply cannot dispatch if replacement recovery starts during its progress read', async () => {
  const { update, button, calls, setRebuild, holdProgress } = controllerFixture({ state: 'available', available: true })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const done = holdProgress()
  click(button('Apply update'))
  await act(async () => {})
  setRebuild({ state: 'needs_recovery', expected_sha: reviewedTarget, operation_id: 'recovery-job' })
  await act(async () => { await update().refreshUpdateStatus() })
  await act(async () => { done() })
  assert.ok(!calls.includes('/platform/apply'))
  assert.ok(button('Back to Updates'))
})

test('a Park picker from a previous Settings visit cannot write after returning', async () => {
  let choose
  const picker = new Promise(resolve => { choose = resolve })
  const { view, settings, button, calls } = controllerFixture({ state: 'available', available: true }, {
    overlaps: true, chooseResolverAgent: () => picker,
  })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await act(async () => {})
  await act(async () => { view.rerender(settings(true, false)) })
  await act(async () => { view.rerender(settings(true)) })
  await act(async () => { choose({ model: 'example-model' }) })
  assert.ok(!calls.includes('/platform/park-for-agent'))
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
})

test('a late Park reply cannot replace a newer parked release or start its resolver', async () => {
  const { update, button, calls, holdPark, setPlatform } = controllerFixture({
    state: 'available', available: true,
  }, { overlaps: true })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const acceptPark = holdPark()
  click(button('Fix with an agent'))
  await act(async () => {})
  assert.equal(calls.filter(path => path === '/platform/park-for-agent').length, 1)
  const target = 'c'.repeat(40)
  setPlatform({ state: 'conflict', unfinished_update: { stage: 'resolve', action: 'restart', target_sha: target } })
  await act(async () => { await update().refreshUpdateStatus() })
  await act(async () => { acceptPark({ stage: 'resolve', action: 'restart', target_sha: reviewedTarget }) })
  assert.equal(update().platform.unfinished_update.target_sha, target)
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
})

test('a known resolver stays openable but Resume rechecks after a status outage', async () => {
  const { view, update, button, calls, holdStatus } = controllerFixture({
    state: 'conflict', conflict_chat_id: 'repair-1', unfinished_update: {
      stage: 'resolve', action: 'restart', target_sha: reviewedTarget, stalled: { actions: ['resume'] },
    },
  })
  await act(async () => {})
  assert.ok(button('Resume'))
  const failRead = holdStatus()
  await act(async () => { void update().recheckRepairStatus() })
  await act(async () => { failRead({}, 503) })
  assert.ok(button('Finish in chat'))
  assert.equal(button('Resume'), undefined)
  const reads = calls.filter(path => path === '/platform/status').length
  click(button('Recheck status'))
  await act(async () => {})
  assert.equal(calls.filter(path => path === '/platform/status').length, reads + 1)
  assert.ok(button('Resume'))
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
  assert.equal(view.container.querySelector('[role=dialog]'), null)
})

for (const differentRelease of [true, false]) {
  test(`an Apply dialog cannot open a newer ${differentRelease ? 'release' : 'same-release episode'}`, async () => {
    const { view, update, button, calls, setPlatform } = controllerFixture({
      state: 'available', available: true,
    }, { conflictApply: true })
    await act(async () => {})
    click(button('Review update'))
    await act(async () => {})
    click(button('Apply update'))
    await act(async () => {})
    assert.ok(button('Resolve in chat'))
    const target = differentRelease ? 'c'.repeat(40) : reviewedTarget
    setPlatform({ state: 'conflict', conflict_chat_id: differentRelease ? 'repair-2' : null,
      unfinished_update: { stage: 'resolve', target_sha: target, resolver_target_sha: target, resolver_episode: 'e'.repeat(64) } })
    await act(async () => { await update().refreshUpdateStatus() })
    const dialog = view.container.querySelector('[aria-labelledby="urm-title"]')
    const recheck = dialog.querySelectorAll('button').find(node => node.textContent === 'Recheck status')
    assert.ok(recheck)
    click(recheck)
    await act(async () => {})
    assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
    assert.ok(!calls.some(path => path.startsWith('/chats/repair-2')))
  })
}

test('the conflict result dialog rechecks when it cannot verify a new resolver', async () => {
  const { view, button, calls, setPlatform, holdStatus } = controllerFixture({
    state: 'available', available: true,
  }, { conflictApply: true })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const failRead = holdStatus()
  click(button('Apply update'))
  await act(async () => { failRead({}, 503) })
  const dialog = view.container.querySelector('[aria-labelledby="urm-title"]')
  const recheck = dialog.querySelectorAll('button').find(node => node.textContent === 'Recheck status')
  assert.ok(recheck)
  setPlatform({ state: 'conflict' })
  click(recheck)
  await act(async () => {})
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
  assert.ok(button('Resolve in chat'))
})

test('a late resolver reply does not reopen a conflict already cleared by status', async () => {
  const { view, update, button, holdResolver, holdStatus, setPlatform } = controllerFixture({ state: 'conflict' })
  await act(async () => {})
  const acceptResolver = holdResolver()
  click(button('Finish update'))
  await act(async () => {})
  setPlatform({ state: 'up_to_date' })
  await act(async () => { await update().refreshUpdateStatus() })
  const followup = holdStatus()
  await act(async () => { acceptResolver('repair-1') })
  assert.equal(update().boundResolverId, undefined)
  assert.equal(view.container.querySelector('[role=dialog]'), null)
  assert.ok(button('Check for updates'))
  await act(async () => { followup({ state: 'up_to_date' }) })
})

test('Settings follows and releases the server-bound resolver without opening its preview', async () => {
  const { button, calls, setPlatform } = controllerFixture({ state: 'conflict', conflict_chat_id: 'repair-1' })
  await act(async () => {})
  assert.ok(button('Finish in chat'))
  const statusReads = () => calls.filter(path => path === '/platform/status').length
  const before = statusReads()
  setPlatform({ state: 'up_to_date' })
  await act(async () => { notifyChatRun('repair-1') })
  assert.equal(statusReads(), before + 1)
  assert.ok(button('Check for updates'))
  await act(async () => { notifyChatRun('repair-1') })
  assert.equal(statusReads(), before + 1, 'a resolver no longer bound is not followed')
})

test('a stalled rebuild read does not block resolver status or Check', async () => {
  const { button, calls, holdRebuild, setPlatform } = controllerFixture({ state: 'conflict', conflict_chat_id: 'repair-1' })
  await act(async () => {})
  const eventRebuild = holdRebuild()
  setPlatform({ state: 'up_to_date' })
  await act(async () => { notifyChatRun('repair-1') })
  assert.ok(button('Check for updates'), 'the independent source status already advanced')

  const manualRebuild = holdRebuild()
  click(button('Check for updates'))
  await act(async () => {})
  assert.equal(calls.filter(path => path === '/platform/check').length, 1)
  assert.ok(button('Check for updates'), 'Check finished without the rebuild reply')
  await act(async () => { eventRebuild({ state: 'idle' }); manualRebuild({ state: 'idle' }) })
})

test('an older repair-event status read cannot overwrite Check or its cached result', async () => {
  const { update, holdStatus, client } = controllerFixture({ state: 'conflict', conflict_chat_id: 'repair-1' })
  await act(async () => {})
  await act(async () => {
    const admission = update().beginRepairAdmission('resolver-fixture')
    admission.accept('repair-1')
    admission.finish()
  })
  const release = holdStatus()
  await act(async () => { notifyChatRun('repair-1') })
  await act(async () => { await update().check() })
  assert.equal(update().platform.state, 'up_to_date')
  await act(async () => { release({ state: 'conflict', conflict_chat_id: 'repair-1' }) })
  assert.equal(update().platform.state, 'up_to_date')
  assert.equal(client.getQueryData(platformStatusQueries.current.key).state, 'up_to_date')
})

test('the same error-only blocker reopens its chat and offers a visible recheck', async () => {
  const { view, update, button, repairRequests, sentRepairs } = controllerFixture({ state: 'ready' })
  await act(async () => { await update().execute({ plan_id: 'example' }, 'apply') })
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  assert.equal(update().error, 'Example apply error')
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  assert.equal(repairRequests.size, 1, 'reopening uses the same repair identity')
  assert.equal(sentRepairs.size, 1, 'reopening does not create a second message')
  click(button('Check again'))
  await act(async () => {})
  assert.equal(update().error, '')
  assert.ok(button('Check for updates'), 'a fresh successful check retires the error-only affordance')
})

for (const surface of ['review', 'card']) {
  test(`an unknown update status offers a read-only recheck from the ${surface}`, async () => {
    const { button, calls, holdStatus, repairRequests, sentRepairs } = controllerFixture({
      state: 'available', available: true, checked_target_sha: reviewedTarget,
    })
    await act(async () => {})
    click(button('Review update'))
    await act(async () => {})
    const failRead = holdStatus()
    click(button('Apply update'))
    await act(async () => { failRead({}, 503) })
    if (surface === 'card') click(button('Not now'))
    await act(async () => {})
    const recheck = button('Recheck status')
    assert.ok(recheck)
    const reads = calls.filter(path => path === '/platform/status').length
    click(recheck)
    await act(async () => {})
    assert.equal(calls.filter(path => path === '/platform/status').length, reads + 1)
    assert.equal(repairRequests.size, 0)
    assert.equal(sentRepairs.size, 0)
    assert.ok(button(surface === 'review' ? 'Fix with an agent' : 'Ask Möbius'))
  })
}

test('rechecking a rolled-back review never grants repair authority for another release', async () => {
  const { update, view, button, setPlatform, repairRequests, sentRepairs } = controllerFixture({
    state: 'available', available: true, checked_target_sha: reviewedTarget,
  }, { rollbackApply: true })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Apply update'))
  await act(async () => {})
  assert.match(view.container.querySelector('[role="dialog"]').textContent, /Update rolled back/)
  assert.ok(button('Fix with an agent'))
  setPlatform({ state: 'available', available: true, checked_target_sha: 'c'.repeat(40) })
  await act(async () => { await update().refreshUpdateStatus() })
  click(button('Recheck status'))
  await act(async () => {})
  assert.match(view.container.querySelector('[role="dialog"]').textContent, /A different release is now available/)
  assert.equal(button('Fix with an agent'), undefined)
  assert.equal(button('Apply update'), undefined)
  assert.equal(repairRequests.size, 0)
  assert.equal(sentRepairs.size, 0)
  click(button('Back to Updates'))
  click(button('Review update'))
  await act(async () => {})
  assert.ok(button('Apply update'), 'the different release has its own new review')
})

test('an older host-maintenance review cannot start a repair after the release completes', async () => {
  const { update, button, calls, setPlatform, repairRequests, sentRepairs } = controllerFixture({
    state: 'available', available: true, checked_target_sha: reviewedTarget,
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  assert.ok(button('Fix with an agent'))
  setPlatform({ state: 'up_to_date', installed_release_sha: reviewedTarget, contained_upstream_sha: reviewedTarget })
  await act(async () => { await update().refreshUpdateStatus() })
  assert.equal(button('Fix with an agent'), undefined)
  const reads = calls.filter(path => path === '/platform/status').length
  click(button('Recheck status'))
  await act(async () => {})
  assert.equal(calls.filter(path => path === '/platform/status').length, reads + 1)
  assert.equal(repairRequests.size, 0)
  assert.equal(sentRepairs.size, 0)
  assert.equal(button('Fix with an agent'), undefined)
})

test('a rollback arriving while the preview loads cannot show a repair action without a review', async () => {
  const { update, view, button, setPlatform, holdPreview, sentRepairs } = controllerFixture({
    state: 'available', available: true,
  })
  await act(async () => {})
  const finishPreview = holdPreview()
  click(button('Review update'))
  await act(async () => {})
  setPlatform({ state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget })
  await act(async () => { await update().refreshUpdateStatus() })
  assert.ok(view.container.querySelector('[role="dialog"]'))
  assert.equal(button('Fix with an agent'), undefined)
  await act(async () => { finishPreview({ detail: 'Preview unavailable' }, 503) })
  assert.equal(button('Fix with an agent'), undefined)
  assert.ok(button('Try again'))
  assert.equal(sentRepairs.size, 0)
})

test('a review for a different release offers reconciliation, not a dead repair button', async () => {
  const previewTarget = 'c'.repeat(40)
  const { button, calls, setPlatform, repairRequests, sentRepairs } = controllerFixture({
    state: 'available', available: true, checked_target_sha: reviewedTarget,
  }, { previewTarget, activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  assert.equal(button('Fix with an agent'), undefined)
  const recheck = button('Recheck status')
  assert.ok(recheck)
  const reads = calls.filter(path => path === '/platform/status').length
  setPlatform({ state: 'available', available: true, checked_target_sha: previewTarget })
  click(recheck)
  await act(async () => {})
  assert.equal(calls.filter(path => path === '/platform/status').length, reads + 1)
  assert.equal(repairRequests.size, 0)
  assert.equal(sentRepairs.size, 0)
  assert.ok(button('Fix with an agent'))
})

test('verified source status cannot authorize a repair while deployment status is unavailable', async () => {
  const { update, button, setRebuild, holdRebuild, repairRequests, sentRepairs } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  assert.ok(button('Ask Möbius'))
  const failRead = holdRebuild()
  setRebuild({ state: 'needs_recovery', expected_sha: reviewedTarget, operation_id: 'recovery-job' })
  await act(async () => { await update().refreshUpdateStatus(); failRead({}, 503) })
  assert.equal(button('Ask Möbius'), undefined)
  click(button('Recheck status'))
  await act(async () => {})
  assert.equal(update().rebuild.state, 'needs_recovery')
  assert.equal(repairRequests.size, 0)
  assert.equal(sentRepairs.size, 0)
})

test('exact replacement recovery stays available when only source status fails', async () => {
  const { update, view, button, setRebuild, holdStatus, sentRepairs, prompts } = controllerFixture({
    state: 'available', available: true, checked_target_sha: reviewedTarget,
  })
  const recoveryTarget = 'a'.repeat(40)
  setRebuild({ state: 'needs_recovery', expected_sha: recoveryTarget, operation_id: 'recovery-job' })
  const failRead = holdStatus()
  await act(async () => {
    const read = update().refreshUpdateStatus()
    failRead({}, 503)
    await read
  })
  assert.equal(update().platform.status_unavailable, true)
  assert.ok(button('Ask Möbius'))
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  assert.equal(sentRepairs.size, 1)
  assert.ok(prompts[0].includes('recovery-job'))
  assert.ok(prompts[0].includes(recoveryTarget))
  assert.ok(!prompts[0].includes(reviewedTarget))
})

test('cached replacement recovery cannot become a generic repair during a status outage', async () => {
  const { update, button, setRebuild, holdRebuild, repairRequests, sentRepairs } = controllerFixture({
    state: 'available', available: true, checked_target_sha: reviewedTarget,
  })
  setRebuild({ state: 'needs_recovery', expected_sha: reviewedTarget, operation_id: 'recovery-job' })
  await act(async () => { await update().refreshUpdateStatus() })
  const failed = holdRebuild()
  await act(async () => { await update().refreshUpdateStatus(); failed({}, 503) })
  assert.equal(button('Ask Möbius'), undefined)
  click(button('Recheck status'))
  await act(async () => {})
  assert.equal(repairRequests.size, 0)
  assert.equal(sentRepairs.size, 0)
  assert.ok(button('Ask Möbius'))
})

test('clearing an Apply error with Check revokes its repair without a release change', async () => {
  const { update, button, repairRequests, sentRepairs, holdCreate } = controllerFixture({
    state: 'available', available: true, checked_target_sha: reviewedTarget,
  })
  await act(async () => { await update().execute({ plan_id: 'example' }, 'apply') })
  const acceptCreate = holdCreate()
  click(button('Ask Möbius'))
  await act(async () => {})
  assert.equal(repairRequests.size, 1)
  click(button('Check again'))
  await act(async () => {})
  assert.equal(update().platform.checked_target_sha, reviewedTarget)
  assert.ok(button('Review update'))
  await act(async () => { acceptCreate('agent-1') })
  assert.equal(sentRepairs.size, 0)
})

test('checking the same rollback keeps its chat, even with an older release awaiting restart', async () => {
  const rollback = {
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
    rollback_error: 'Verification failed',
    installed_release_sha: 'a'.repeat(40),
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
  }
  const { view, update, button, setPlatform, repairRequests, sentRepairs } = controllerFixture(rollback)
  await act(async () => { await update().execute({ plan_id: 'example' }, 'apply') })
  assert.ok(button('Restart'), 'the older update still has its own restart action')
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  const closePreview = () => click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  closePreview()

  setPlatform({ ...rollback, checked_target_sha: 'c'.repeat(40) })
  click(button('Check again'))
  await act(async () => {})
  assert.equal(update().error, '', 'the transient request error cleared')
  assert.equal(button('Ask Möbius'), undefined)
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  closePreview()
  assert.equal(repairRequests.size, 1)
  assert.equal(sentRepairs.size, 1)

  setPlatform({ ...rollback, rollback_target_sha: 'c'.repeat(40) })
  click(button('Check again'))
  await act(async () => {})
  assert.equal(button('Open chat'), undefined, 'a different rolled-back release cannot reopen the previous repair')
  assert.ok(button('Ask Möbius'))
})

test('a different update target asks for a new repair instead of opening the old chat', async () => {
  const { view, update, button, setPlatform, repairRequests, sentRepairs } = controllerFixture({
    state: 'ready', unfinished_update: { target_sha: 'first-target' },
  })
  await act(async () => { await update().execute({ plan_id: 'example' }, 'apply') })
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  setPlatform({ state: 'ready', unfinished_update: { target_sha: 'second-target' } })
  await act(async () => { notifyChatRun('agent-1') })
  assert.equal(button('Open chat'), undefined)
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-2')
  assert.equal(repairRequests.size, 2)
  assert.equal(sentRepairs.size, 2)
})

test('a failed Apply and Settings share the reviewed repair until its target is current', async () => {
  const { view, update, button, setPlatform, repairRequests, sentRepairs } = controllerFixture({
    state: 'ready', available: true, contained_upstream_sha: 'a'.repeat(40),
  })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Apply update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  const closePreview = () => click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await find(view, 'Update repair agent-1')
  closePreview()
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  closePreview()
  assert.equal(repairRequests.size, 1)
  assert.equal(sentRepairs.size, 1)

  setPlatform({ state: 'up_to_date', contained_upstream_sha: 'c'.repeat(40) })
  await act(async () => { notifyChatRun('agent-1') })
  assert.equal(update().error, 'Example apply error', 'a different installed revision is not proof')
  assert.ok(button('Check again'))

  setPlatform({ state: 'up_to_date', contained_upstream_sha: reviewedTarget })
  await act(async () => { notifyChatRun('agent-1') })
  assert.equal(update().error, '')
  assert.ok(button('Check for updates'), 'the reviewed target no longer offers the previous repair')
})

test('closing a review while repair is pending leaves one shared retry on the card', async () => {
  const { view, button, holdSend, repairRequests, sentRepairs } = controllerFixture({
    state: 'available', available: true, contained_upstream_sha: 'a'.repeat(40),
  })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Apply update'))
  await act(async () => {})
  const refuseSend = holdSend()
  click(button('Fix with an agent'))
  await act(async () => {})
  assert.equal(sentRepairs.size, 1)
  click(view.container.querySelector('.urm__close'))
  assert.ok(button('Opening chat…').hasAttribute('disabled'))
  assert.equal(button('Ask Möbius'), undefined)
  assert.equal(repairRequests.size, 1)

  await act(async () => { refuseSend(503) })
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  assert.equal(repairRequests.size, 1, 'card retries the modal’s request')
  assert.equal(sentRepairs.size, 1, 'card uses the same message identity')
})

test('a pending restart does not hide a repair for a newer Apply failure', async () => {
  const { view, button, sentRepairs } = controllerFixture({
    state: 'restart_needed', available: true, installed_release_sha: 'a'.repeat(40),
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
  })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Apply update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-1')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  assert.ok(button('Restart'))
  assert.ok(button('Check again'))
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(sentRepairs.size, 1)
})

test('the preview restores focus to its secondary opener, falling back only when it disappears', async () => {
  const { view, button, setPlatform } = controllerFixture({
    state: 'available', available: true, installed_release_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-1')
  const closePreview = () => click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  closePreview()

  const opener = button('Open chat')
  click(opener)
  await find(view, 'Update repair agent-1')
  closePreview()
  assert.equal(document.activeElement, opener)

  click(opener)
  await find(view, 'Update repair agent-1')
  setPlatform({ state: 'available', available: true, checked_target_sha: 'c'.repeat(40) })
  await act(async () => { notifyChatRun('agent-1') })
  assert.equal(button('Open chat'), undefined)
  closePreview()
  await act(() => new Promise(resolve => setTimeout(resolve, 30)))
  assert.equal(document.activeElement, button('Review update'))
})

test('a repair started before Apply remains the one read-only chat Settings can open', async () => {
  const { view, button, calls, sentRepairs, missingChats } = controllerFixture({
    state: 'ready', available: true, contained_upstream_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  const closePreview = () => click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await find(view, 'Update repair agent-1')
  closePreview()
  assert.ok(!calls.includes('/platform/apply'))
  const creates = () => calls.filter(path => path === '/chats').length
  assert.equal(creates(), 1)

  missingChats.add('agent-1')
  click(button('Open chat'))
  await find(view, 'This update chat is no longer available.')
  closePreview()
  assert.equal(creates(), 1, 'opening a missing chat must not send anything')
  assert.equal(sentRepairs.size, 1)

  assert.equal(button('Open chat'), undefined)
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-2')
  assert.equal(sentRepairs.size, 2, 'only a fresh review and deliberate repair start a replacement')
})

test('returning to Settings can reopen the confirmed repair for the same release without sending again', async () => {
  const { view, settings, button, setPlatform, holdStatus, calls, sentRepairs } = controllerFixture({
    state: 'available', available: true, installed_release_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-1')
  click(view.container.querySelector('.integrated-chat__open'))
  view.rerender(settings(false))
  const resumeStatus = holdStatus()
  view.rerender(settings(true))
  assert.equal(button('Open chat'), undefined, 'the query cache alone must not revive the link')
  await act(async () => {
    resumeStatus({ state: 'available', available: true, checked_target_sha: reviewedTarget })
  })
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(calls.filter(path => path === '/chats').length, 1)
  assert.equal(sentRepairs.size, 1)

  view.rerender(settings(false))
  setPlatform({ state: 'available', available: true, checked_target_sha: 'c'.repeat(40) })
  view.rerender(settings(true))
  await act(async () => {})
  assert.equal(button('Open chat'), undefined, 'a different release must not revive the link')
  assert.ok(button('Review update'))
})

test('a status outage hides the saved link but stream reconnection can refresh it', async () => {
  const { view, button, holdStatus, calls } = controllerFixture({
    state: 'available', available: true, installed_release_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-1')

  const failRead = holdStatus()
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await act(async () => { failRead({}, 503) })
  assert.equal(button('Open chat'), undefined)
  const statusReads = () => calls.filter(path => path === '/platform/status').length
  const before = statusReads()
  await act(async () => { notifyChatRunsReopened() })
  assert.equal(statusReads(), before + 1)
  assert.ok(button('Open chat'))
})

test('a card-started rollback still has its confirmed chat after the repair ledger expires', async t => {
  const { view, settings, button, sentRepairs } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  view.rerender(settings(false))
  const now = Date.now()
  t.mock.method(Date, 'now', () => now + 11 * 60 * 1000)
  view.rerender(settings(true))
  await act(async () => {})
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(sentRepairs.size, 1)
})

test('a saved replacement repair still requires matching rebuild completion after returning', async () => {
  const { view, settings, update, setPlatform, setRebuild } = controllerFixture({
    state: 'activation_needed', installed_release_sha: reviewedTarget,
    unfinished_update: { stage: 'finish', action: 'replace', target_sha: reviewedTarget },
  })
  await act(async () => {})
  await act(async () => {
    const admission = update().beginRepairAdmission('replacement-fixture', {
      targetSha: reviewedTarget, operation: 'finish', kind: 'rebuild',
    })
    admission.accept('agent-1', 'confirmed-replacement')
    admission.finish()
  })
  view.rerender(settings(false))
  setPlatform({ state: 'up_to_date', installed_release_sha: reviewedTarget, contained_upstream_sha: reviewedTarget })
  view.rerender(settings(true))
  await act(async () => {})
  assert.equal(update().repair?.chatId, 'agent-1', 'code status alone does not prove replacement')
  setRebuild({ state: 'succeeded', expected_sha: reviewedTarget })
  await act(async () => { notifyChatRun('agent-1') })
  assert.equal(update().repair, null)
})

test('a blocked replacement cannot retarget the repair from a different open review', async () => {
  const replacementTarget = 'a'.repeat(40)
  const { view, update, button, setRebuild, prompts, calls } = controllerFixture({
    state: 'available', available: true, installed_release_sha: replacementTarget,
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  assert.ok(button('Fix with an agent'))
  setRebuild({ state: 'needs_recovery', expected_sha: replacementTarget, operation_id: 'recovery-a' })
  await act(async () => { await update().refreshUpdateStatus() })
  const modal = view.container.querySelector('.urm')
  assert.match(modal.textContent, /previous container replacement needs recovery/)
  assert.equal(button('Fix with an agent'), undefined)
  assert.equal(update().beginRepairAdmission('stale-review', { targetSha: reviewedTarget }), null)
  assert.equal(calls.filter(path => path === '/chats').length, 0)
  click(button('Back to Updates'))
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  assert.equal(prompts.length, 1)
  assert.ok(prompts[0].includes(replacementTarget))
  assert.ok(!prompts[0].includes(reviewedTarget))
})

test('a failed source update cannot send its repair to the earlier installed release', async () => {
  const installed = 'a'.repeat(40)
  const { view, button, prompts } = controllerFixture({
    state: 'rolled_back', available: true, contained_upstream_sha: installed,
    rollback_target_sha: reviewedTarget, checked_target_sha: reviewedTarget,
  })
  await act(async () => {})
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  assert.equal(prompts.length, 1)
  assert.ok(prompts[0].includes(`Release to diagnose: ${reviewedTarget}.`))
  assert.ok(!prompts[0].includes(`Release to diagnose: ${installed}.`))
  assert.match(prompts[0], /Settings → Updates to review the current attempt and confirm/)
  assert.doesNotMatch(prompts[0], /update-preview\?intent=/)
})

test('a blocked replacement uses its own release, not a different release’s failed Apply', async () => {
  const replacementTarget = 'a'.repeat(40)
  const { view, settings, update, button, setRebuild, sentRepairs, prompts } = controllerFixture({
    state: 'available', available: true, installed_release_sha: replacementTarget,
  })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Apply update'))
  await act(async () => {})
  click(view.container.querySelector('.urm__close'))
  assert.match(update().error, /Example apply error/)

  setRebuild({ state: 'needs_recovery', expected_sha: replacementTarget, operation_id: 'recovery-a' })
  await act(async () => { update().refreshUpdateStatus() })
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  assert.equal(update().repair?.targetSha, replacementTarget)
  assert.equal(update().repair?.operation, 'replacement')
  assert.ok(prompts[0].includes(replacementTarget))
  assert.ok(!prompts[0].includes(reviewedTarget))
  assert.ok(!prompts[0].includes('Example apply error'))

  view.rerender(settings(false))
  view.rerender(settings(true))
  await act(async () => {})
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(sentRepairs.size, 1)
})

test('a repair confirmed while another pane is active is recorded without opening its preview', async () => {
  const { view, settings, button, holdSend, sentRepairs } = controllerFixture({
    state: 'available', available: true, installed_release_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const acceptSend = holdSend()
  click(button('Fix with an agent'))
  await act(async () => {})
  assert.equal(sentRepairs.size, 1)
  view.rerender(settings(true, false))
  await act(async () => { acceptSend() })
  assert.equal(view.container.querySelector('.integrated-chat-layer'), null)

  view.rerender(settings(true))
  await act(async () => {})
  assert.equal(view.container.querySelector('[role=dialog]'), null)
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(sentRepairs.size, 1)
})

test('repair admission can finish after Settings unmounts without opening a preview', async () => {
  const { view, settings, button, holdSend, sentRepairs } = controllerFixture({
    state: 'available', available: true, installed_release_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const acceptSend = holdSend()
  click(button('Fix with an agent'))
  await act(async () => {})
  assert.equal(sentRepairs.size, 1)
  view.rerender(settings(false))
  view.rerender(settings(true))
  await act(async () => {})
  assert.equal(view.container.querySelector('[role=dialog]'), null)
  await act(async () => { acceptSend() })
  assert.equal(view.container.querySelector('[role=dialog]'), null)
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(sentRepairs.size, 1)
})

test('a resolver response cannot navigate after its Settings pane unmounts', async () => {
  const { view, settings, button, holdResolver, calls, opened } = controllerFixture({ state: 'conflict' })
  await act(async () => {})
  const acceptResolver = holdResolver()
  click(button('Finish update'))
  await act(async () => {})
  assert.equal(calls.filter(path => path === '/platform/conflict-resolver-chat').length, 1)
  view.rerender(settings(false))
  await act(async () => { acceptResolver('repair-1') })
  assert.deepEqual(opened, [])
  view.rerender(settings(true))
  await act(async () => {})
  assert.ok(button('Finish in chat'))
  assert.equal(view.container.querySelector('[role=dialog]'), null)
})

test('a picker for an older rollback cannot create a chat or send a goal after status changes', async () => {
  const { update, button, setPlatform, repairRequests, sentRepairs } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  let choose
  setPendingChoice(new Promise(resolve => { choose = resolve }))
  click(button('Ask Möbius'))
  await act(async () => {})
  setPlatform({ state: 'rolled_back', available: true, rollback_target_sha: 'c'.repeat(40) })
  await act(async () => { await update().check() })
  await act(async () => { choose({ model: 'example-model' }) })
  assert.equal(repairRequests.size, 0)
  assert.equal(sentRepairs.size, 0)
  assert.ok(button('Ask Möbius'))
})

test('a rollback repair cannot send its goal after a container replacement starts', async () => {
  const { update, button, setRebuild, repairRequests, sentRepairs, holdCreate } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  const acceptCreate = holdCreate()
  click(button('Ask Möbius'))
  await act(async () => {})
  assert.equal(repairRequests.size, 1)
  setRebuild({ state: 'replacing', expected_sha: reviewedTarget, operation_id: 'replacement-1' })
  await act(async () => { await update().refreshUpdateStatus() })
  assert.ok(update().busy)
  await act(async () => { acceptCreate('agent-1') })
  assert.equal(sentRepairs.size, 0)
})

test('a chat created for a rollback does not send its goal after the blocker changes', async () => {
  const { update, button, setPlatform, repairRequests, sentRepairs, holdCreate } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  const acceptCreate = holdCreate()
  click(button('Ask Möbius'))
  await act(async () => {})
  assert.equal(repairRequests.size, 1)
  setPlatform({ state: 'rolled_back', available: true, rollback_target_sha: 'c'.repeat(40) })
  await act(async () => { await update().check() })
  await act(async () => { acceptCreate('agent-1') })
  assert.equal(sentRepairs.size, 0)
  assert.ok(button('Ask Möbius'))
})

test('an unmounted controller cannot send a goal after its pending chat creation returns', async () => {
  const { view, settings, button, setPlatform, repairRequests, sentRepairs, holdCreate } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  const acceptCreate = holdCreate()
  click(button('Ask Möbius'))
  await act(async () => {})
  assert.equal(repairRequests.size, 1)
  view.rerender(settings(false))
  setPlatform({ state: 'rolled_back', available: true, rollback_target_sha: 'c'.repeat(40) })
  view.rerender(settings(true))
  await act(async () => {})
  await act(async () => { acceptCreate('agent-1') })
  assert.equal(sentRepairs.size, 0)
  assert.ok(button('Ask Möbius'))
})

test('returning to Settings cannot start a repair before its fresh status arrives', async () => {
  const { view, settings, button, repairRequests, sentRepairs, holdStatus, setPlatform } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  await act(async () => { view.rerender(settings(true, false)) })
  const target = 'c'.repeat(40)
  setPlatform({ state: 'rolled_back', available: true, rollback_target_sha: target })
  const fresh = holdStatus()
  await act(async () => { view.rerender(settings(true)) })
  assert.equal(button('Ask Möbius'), undefined)
  assert.ok(button('Recheck status'))
  assert.equal(repairRequests.size, 0)
  assert.equal(sentRepairs.size, 0)
  await act(async () => { fresh({ state: 'rolled_back', available: true, rollback_target_sha: target }) })
  assert.ok(button('Ask Möbius'))
})

test('hiding the retained Settings pane revokes an unsent repair even after returning', async () => {
  const { view, settings, button, repairRequests, sentRepairs, holdCreate } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  const acceptCreate = holdCreate()
  click(button('Ask Möbius'))
  await act(async () => {})
  assert.equal(repairRequests.size, 1)
  await act(async () => { view.rerender(settings(true, false)) })
  await act(async () => { view.rerender(settings(true)) })
  await act(async () => { acceptCreate('agent-1') })
  assert.equal(sentRepairs.size, 0)
})

test('advancing the same release to restart revokes the previous blocker’s unsent repair', async () => {
  const { update, button, setPlatform, repairRequests, sentRepairs, holdCreate } = controllerFixture({
    state: 'available', available: true, contained_upstream_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const acceptCreate = holdCreate()
  click(button('Fix with an agent'))
  await act(async () => {})
  assert.equal(repairRequests.size, 1)
  setPlatform({
    state: 'restart_needed', available: true,
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
    unfinished_update: { stage: 'finish', action: 'restart', target_sha: reviewedTarget, restart_episode: '9'.repeat(64) },
  })
  await act(async () => { await update().refreshUpdateStatus() })
  await act(async () => { acceptCreate('agent-1') })
  assert.equal(sentRepairs.size, 0)
})

for (const outcome of ['succeeded', 'different-operation']) {
  test(`a replacement that is ${outcome} cannot receive an older repair goal`, async () => {
    const { update, button, setPlatform, setRebuild, repairRequests, sentRepairs, holdCreate } = controllerFixture({
      state: 'activation_needed', installed_release_sha: reviewedTarget,
      activation: { level: 'image_rebuild', required_actions: ['image_rebuild'] },
      unfinished_update: { stage: 'finish', action: 'replace', target_sha: reviewedTarget },
    })
    setRebuild({ state: 'failed', expected_sha: reviewedTarget, operation_id: 'operation-first' })
    await act(async () => { await update().refreshUpdateStatus() })
    const acceptCreate = holdCreate()
    click(button('Ask Möbius'))
    await act(async () => {})
    assert.equal(repairRequests.size, 1)

    if (outcome === 'succeeded') {
      setPlatform({ state: 'up_to_date', installed_release_sha: reviewedTarget, contained_upstream_sha: reviewedTarget })
      setRebuild({ state: 'succeeded', expected_sha: reviewedTarget, operation_id: 'operation-first' })
    } else {
      setRebuild({ state: 'failed', expected_sha: reviewedTarget, operation_id: 'operation-second' })
    }
    await act(async () => { await update().refreshUpdateStatus() })
    await act(async () => { acceptCreate('agent-1') })
    assert.equal(sentRepairs.size, 0)
  })
}

test('a repair chosen from the review cannot outlive its replacement operation', async () => {
  const { update, button, setRebuild, repairRequests, sentRepairs, holdCreate } = controllerFixture({
    state: 'available', available: true, checked_target_sha: reviewedTarget,
  })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Apply update'))
  await act(async () => {})
  setRebuild({ state: 'failed', expected_sha: reviewedTarget, operation_id: 'replacement-a' })
  await act(async () => { await update().refreshUpdateStatus() })
  const acceptCreate = holdCreate()
  click(button('Fix with an agent'))
  await act(async () => {})
  assert.equal(repairRequests.size, 1)
  setRebuild({ state: 'failed', expected_sha: reviewedTarget, operation_id: 'replacement-b' })
  await act(async () => { await update().refreshUpdateStatus() })
  await act(async () => { acceptCreate('agent-1') })
  assert.equal(sentRepairs.size, 0)
  click(button('Fix with an agent'))
  await act(async () => {})
  assert.equal(repairRequests.size, 2)
  assert.equal(sentRepairs.size, 1)
})

test('the same rollback can reopen a legacy retry without creating another chat', async () => {
  const platform = { state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
    unfinished_update: { stage: 'finish', action: 'replace', target_sha: reviewedTarget },
    contained_upstream_sha: 'a'.repeat(40), rollback_error: 'Verification failed' }
  const { view, button, calls, sentRepairs } = controllerFixture(platform)
  writeErrorRecoveryAttempt({
    surfaceKey: 'platform-update',
    fingerprint: platformUpdateRepairFingerprint(platformUpdateRepairEvidence({ platform })),
    phase: 'agent-directed', chatId: 'agent-1', repairRequestId: 'legacy', messageCid: 'legacy-cid',
  })
  await act(async () => {})
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(calls.filter(path => path === '/chats').length, 0)
  assert.equal(sentRepairs.size, 0)
})

test('an ambiguous legacy rollback attempt is not treated as this release’s confirmed repair', async () => {
  const platform = { state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
    contained_upstream_sha: 'a'.repeat(40) }
  const { button, calls } = controllerFixture(platform)
  writeErrorRecoveryAttempt({
    surfaceKey: 'platform-update',
    fingerprint: platformUpdateRepairFingerprint(platformUpdateRepairEvidence({ platform })),
    phase: 'agent-directed', chatId: 'legacy-other-release',
  })
  await act(async () => {})
  assert.equal(button('Open chat'), undefined)
  assert.ok(button('Ask Möbius'))
  assert.equal(calls.filter(path => path === '/chats').length, 0)
})

test('a late repair confirmation is retained but does not open over another rollback', async () => {
  const { view, update, button, holdSend, sentRepairs, setPlatform } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  const acceptSend = holdSend()
  click(button('Ask Möbius'))
  await act(async () => {})
  assert.equal(sentRepairs.size, 1)
  setPlatform({ state: 'rolled_back', available: true, rollback_target_sha: 'c'.repeat(40) })
  await act(async () => { await update().check() })
  await act(async () => { acceptSend() })
  assert.equal(view.container.querySelector('[role=dialog]'), null)
  assert.ok(button('Ask Möbius'), 'the current release still owns its action')

  setPlatform({ state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget })
  await act(async () => { await update().check() })
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(sentRepairs.size, 1)
})

test('an older delayed admission cannot overwrite or reopen a newer confirmed repair', async () => {
  const { view, settings, update, button, holdSend, sentRepairs, setPlatform } = controllerFixture({
    state: 'available', available: true, installed_release_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const acceptOlder = holdSend()
  click(button('Fix with an agent'))
  await act(async () => {})
  assert.equal(sentRepairs.size, 1)
  click(view.container.querySelector('.urm__close'))

  const targetB = 'c'.repeat(40)
  setPlatform({ state: 'available', available: true, checked_target_sha: targetB })
  await act(async () => { await update().check() })
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-2')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await act(async () => { acceptOlder() })
  assert.equal(view.container.querySelector('[role=dialog]'), null)
  assert.equal(update().repair?.targetSha, targetB)

  view.rerender(settings(false))
  view.rerender(settings(true))
  await act(async () => {})
  click(button('Open chat'))
  await find(view, 'Update repair agent-2')
  assert.equal(sentRepairs.size, 2)
})

test('viewing a blocked release does not erase another release’s uncertain send identity', async () => {
  const { view, update, button, holdSend, sentRepairs, repairRequests, setPlatform } = controllerFixture({
    state: 'available', available: true, checked_target_sha: reviewedTarget,
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  const openReview = async () => {
    click(button('Review update'))
    await act(async () => {})
  }
  const closeReview = () => click(view.container.querySelector('.urm__close'))
  await openReview()
  const refuseSend = holdSend()
  click(button('Fix with an agent'))
  await act(async () => {})
  await act(async () => { refuseSend(503) })
  closeReview()

  setPlatform({ state: 'available', available: true, checked_target_sha: 'c'.repeat(40) })
  await act(async () => { await update().check() })
  await openReview()
  assert.ok(button('Fix with an agent'))
  closeReview()

  setPlatform({ state: 'available', available: true, checked_target_sha: reviewedTarget })
  await act(async () => { await update().check() })
  await openReview()
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-1')
  assert.equal(repairRequests.size, 1)
  assert.equal(sentRepairs.size, 1)
})

test('card-started host maintenance reopens the installed release after retry expiry', async t => {
  const installed = 'a'.repeat(40)
  const { view, settings, update, button, sentRepairs, setRebuild } = controllerFixture({
    state: 'activation_needed', available: true, checked_target_sha: reviewedTarget,
    installed_release_sha: installed, contained_upstream_sha: installed,
    activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] },
  })
  setRebuild({ state: 'succeeded', expected_sha: installed })
  await act(async () => { await update().refreshUpdateStatus() })
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  assert.equal(update().repair?.targetSha, installed)
  assert.equal(update().repair?.operation, 'activation', 'an old replacement is not the current blocker')
  view.rerender(settings(false))
  const now = Date.now()
  t.mock.method(Date, 'now', () => now + 11 * 60 * 1000)
  view.rerender(settings(true))
  await act(async () => {})
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(sentRepairs.size, 1)
})

test('a late detached reply cannot replace the newer failed attempt’s retry identity', async () => {
  const { view, update, button, holdSend, sentRepairs, repairRequests, setPlatform } = controllerFixture({
    state: 'available', available: true, installed_release_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  const openReview = async () => {
    click(button('Review update'))
    await act(async () => {})
  }
  const closeReview = () => click(view.container.querySelector('.urm__close'))
  await openReview()
  const acceptOlder = holdSend()
  click(button('Fix with an agent'))
  await act(async () => {})
  closeReview()

  setPlatform({ state: 'available', available: true, checked_target_sha: 'c'.repeat(40) })
  await act(async () => { await update().check() })
  await openReview()
  const refuseNewer = holdSend()
  click(button('Fix with an agent'))
  await act(async () => {})
  await act(async () => { refuseNewer(503) })
  assert.match(view.container.textContent, /the same request will be reused/)
  closeReview()
  await act(async () => { acceptOlder() })

  await openReview()
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-2')
  assert.equal(repairRequests.size, 2, 'retry reuses the already created chat')
  assert.equal(sentRepairs.size, 2, 'retry reuses the newer message identity')
})

test('a deleted chat remembered only by the retry ledger offers a deliberate replacement', async () => {
  const { view, settings, button, missingChats, sentRepairs } = controllerFixture({
    state: 'rolled_back', available: true, rollback_target_sha: reviewedTarget,
  })
  await act(async () => {})
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  view.rerender(settings(false))
  sessionStorage.removeItem('mobius:platform-update-repair-link')
  missingChats.add('agent-1')
  view.rerender(settings(true))
  await act(async () => {})
  click(button('Open chat'))
  await find(view, 'This update chat is no longer available.')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  assert.equal(sentRepairs.size, 1)
  assert.equal(button('Open chat'), undefined)
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-2')
  assert.equal(sentRepairs.size, 2)
})

test('repairing an ordinary restart does not approve the available release', async () => {
  const installed = 'a'.repeat(40)
  const { view, button, calls, prompts } = controllerFixture({
    state: 'available', available: true, checked_target_sha: reviewedTarget,
    contained_upstream_sha: installed, installed_release_sha: installed,
  })
  await act(async () => {})
  assert.ok(button('Review update'))
  click(button('Restart'))
  await act(() => new Promise(resolve => setTimeout(resolve, 530)))
  click(button('Confirm restart'))
  await act(async () => {})
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  assert.ok(calls.includes('/admin/restart'))
  assert.match(prompts[0], /No exact release was confirmed.*Do not select one for the owner/)
  assert.doesNotMatch(prompts[0], /Release to diagnose|\/api\/platform\/(apply|rebuild)/)
})

test('an exact Finish refusal returns to current Updates without waiting for a boot', async () => {
  const prior = '9'.repeat(64)
  const next = '8'.repeat(64)
  const finish = restart_episode => ({
    state: 'restart_needed', installed_release_sha: reviewedTarget,
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
    unfinished_update: { stage: 'finish', action: 'restart', target_sha: reviewedTarget, restart_episode },
  })
  const { update, button, calls, setPlatform } = controllerFixture(finish(prior), {
    finishRefusal: { code: 'update_plan_stale', message: 'Review the current update.' },
  })
  await act(async () => {})
  click(button('Restart to finish'))
  await act(() => new Promise(resolve => setTimeout(resolve, 530)))
  setPlatform(finish(next)) // The last rendered confirmation still belongs to the old preparation.
  click(button('Confirm restart'))
  await act(async () => {})
  assert.equal(update().reconnecting, false)
  assert.equal(update().error, 'Review the current update.')
  assert.equal(update().platform.unfinished_update.restart_episode, next)
  assert.ok(button('Restart to finish'))
  assert.deepEqual(calls.filter(path => path.includes('/restart')), [`/platform/restart?restart_episode=${prior}`])
})

test('a refused update restart cannot hide a new preparation of the same release', async () => {
  const prior = '9'.repeat(64)
  const next = '8'.repeat(64)
  const finish = restart_episode => ({
    state: 'restart_needed', installed_release_sha: reviewedTarget,
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
    unfinished_update: { stage: 'finish', action: 'restart', target_sha: reviewedTarget, restart_episode },
  })
  const { update, button, setPlatform } = controllerFixture(finish(prior))
  await act(async () => {})
  click(button('Restart to finish'))
  await act(() => new Promise(resolve => setTimeout(resolve, 530)))
  click(button('Confirm restart'))
  await act(async () => {})
  assert.ok(button('Ask Möbius'))
  assert.ok(update().restartRefused)
  setPlatform(finish(next))
  await act(async () => { await update().refreshUpdateStatus() })
  assert.ok(button('Restart to finish'))
  assert.equal(button('Ask Möbius'), undefined)
  assert.equal(update().restartRefused, false)
})

test('a pinned restart refusal offers scoped repair rather than hiding the new error', async () => {
  const { view, settings, button, calls, sentRepairs, setPlatform } = controllerFixture({
    state: 'restart_needed', installed_release_sha: reviewedTarget,
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
    unfinished_update: { stage: 'finish', action: 'restart', target_sha: reviewedTarget, restart_episode: '9'.repeat(64) },
  })
  await act(async () => {})
  click(button('Restart to finish'))
  await act(() => new Promise(resolve => setTimeout(resolve, 530)))
  click(button('Confirm restart'))
  await act(async () => {})
  const finishPath = `/platform/restart?restart_episode=${'9'.repeat(64)}`
  assert.ok(calls.includes(finishPath))
  assert.match(view.container.textContent, /The prepared source cannot start/)
  click(button('Restart'))
  assert.ok(button('Confirm restart'))
  assert.ok(button('Ask Möbius'))
  assert.match(view.container.textContent, /The prepared source cannot start/)
  assert.equal(calls.filter(path => path === finishPath).length, 1)
  assert.equal(calls.filter(path => path === '/admin/restart').length, 0)
  click(button('Check again'))
  await act(async () => {})
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-1')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  assert.ok(button('Open chat'))
  setPlatform({
    state: 'restart_needed', installed_release_sha: reviewedTarget, restart_blocker: null,
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
    unfinished_update: { stage: 'finish', action: 'restart', target_sha: reviewedTarget, restart_episode: '9'.repeat(64) },
  })
  click(button('Check again'))
  await act(async () => {})
  assert.ok(button('Restart to finish'))
  assert.doesNotMatch(view.container.textContent, /The prepared source cannot start/)
  view.rerender(settings(false))
  view.rerender(settings(true))
  await act(async () => {})
  assert.ok(button('Restart to finish'))
  click(button('Open chat'))
  await find(view, 'Update repair agent-1')
  assert.equal(sentRepairs.size, 1)
})

test('a late-edit restart refused while deployment status is delayed does not reconnect or repair', async () => {
  const episode = '7'.repeat(64)
  const { view, button, update, holdRebuild, calls } = controllerFixture({
    state: 'restart_needed', installed_release_sha: reviewedTarget,
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
    unfinished_update: { stage: 'finish', action: 'restart', target_sha: reviewedTarget, restart_episode: episode },
  }, { finishRefusal: {
    code: 'update_replacement_unconfirmed',
    message: 'The container replacement is not confirmed yet.',
  } })
  await act(async () => {})
  const deliverOldRead = holdRebuild()
  await act(async () => { await update().refreshUpdateStatus() })
  click(button('Restart to finish'))
  await act(() => new Promise(resolve => setTimeout(resolve, 530)))
  const deliverRecheck = holdRebuild()
  click(button('Confirm restart'))
  await act(async () => {})
  assert.equal(update().reconnecting, false)
  assert.equal(button('Ask Möbius'), undefined)
  assert.match(view.container.textContent, /The container replacement is not confirmed yet/)
  assert.deepEqual(calls.filter(path => path.includes('/restart')), [`/platform/restart?restart_episode=${episode}`])
  await act(async () => {
    deliverOldRead({ state: 'verifying', expected_sha: reviewedTarget })
    deliverRecheck({ state: 'succeeded', expected_sha: reviewedTarget })
  })
  assert.ok(button('Restart to finish'))
})

test('a bound replay offers exact restart instead of waiting for the replacement', async () => {
  const episode = '6'.repeat(64)
  const { view, button, update, setRebuild, calls } = controllerFixture({
    state: 'restart_needed', installed_release_sha: reviewedTarget,
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
    unfinished_update: {
      stage: 'finish', action: 'restart', target_sha: reviewedTarget, restart_episode: episode,
      cancellable: false,
    },
  })
  const replacement = { expected_sha: reviewedTarget, operation_id: 'bound-replacement' }
  setRebuild({ ...replacement, state: 'verifying' })
  await act(async () => { await update().refreshUpdateStatus() })
  assert.equal(button('Restart to finish'), undefined, 'do not restart while the replacement is still verifying')
  assert.deepEqual(calls.filter(path => path.includes('/restart')), [])

  setRebuild({ ...replacement, state: 'succeeded' })
  await act(async () => { await update().refreshUpdateStatus() })
  assert.match(view.container.textContent, /Restart to finish the update/)
  assert.equal(button('Check again'), undefined)
  assert.equal(button('Keep this version'), undefined)
  click(button('Restart to finish'))
  await act(() => new Promise(resolve => setTimeout(resolve, 530)))
  click(button('Confirm restart'))
  await act(async () => {})
  assert.deepEqual(calls.filter(path => path.includes('/restart')), [`/platform/restart?restart_episode=${episode}`])
})

test('a completed rebuild reconciles a settling snapshot taken before retirement', async () => {
  const { view, button, settings, setPlatform, holdRebuild, calls } = controllerFixture({ state: 'up_to_date' })
  await act(async () => {})
  view.rerender(settings(false))
  setPlatform({ state: 'activation_needed', unfinished_update: { stage: 'settling', target_sha: reviewedTarget } })
  const settleRebuild = holdRebuild()
  const statusReads = () => calls.filter(path => path === '/platform/status').length
  const before = statusReads()
  view.rerender(settings(true))
  await act(async () => {})
  assert.equal(statusReads(), before + 1)
  assert.match(view.container.textContent, /Confirming the new container/)
  setPlatform({ state: 'up_to_date' })
  await act(async () => { settleRebuild({ state: 'succeeded', expected_sha: reviewedTarget }) })
  assert.equal(statusReads(), before + 2)
  assert.ok(button('Check for updates'))
  assert.doesNotMatch(view.container.textContent, /Confirming the new container/)
})

test('a definite Apply admission refusal preserves its explanation without polling', async () => {
  const { update, calls } = controllerFixture({ state: 'available', available: true }, { applyAdmissionRefusal: true })
  await act(async () => {})
  await act(async () => { await update().execute({ plan_id: 'reviewed-plan', target_sha: reviewedTarget }, 'apply') })
  assert.equal(update().error, 'Deployment status is unavailable.')
  assert.equal(update().errorCode, 'controller_unavailable')
  assert.equal(calls.filter(path => path === '/platform/update-progress').length, 1)
  assert.equal(calls.filter(path => path === '/platform/apply').length, 1)
})

test('a lost Apply dialog without a conflict episode returns to Updates without a write', async () => {
  const { view, button, calls, holdStatus, setPlatform } = controllerFixture({ state: 'available', available: true }, {
    lostApply: true, lostApplyPlan: 'reviewed-plan',
  })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  const confirmStatus = holdStatus()
  click(button('Apply update'))
  await act(async () => {})
  const conflict = { state: 'conflict', checked_target_sha: reviewedTarget }
  setPlatform(conflict)
  await act(async () => { confirmStatus(conflict) })
  assert.ok(button('Back to Updates'))
  assert.equal(button('Resolve in chat'), undefined)
  click(button('Back to Updates'))
  await act(async () => {})
  assert.equal(view.container.querySelector('[aria-labelledby="urm-title"]'), null)
  assert.ok(button('Finish update'))
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
})

test('lost Apply recovery can use a successful status read superseded for display', async () => {
  const { update, holdStatus, calls } = controllerFixture({ state: 'ready' }, { lostApply: true })
  await act(async () => {})
  const release = holdStatus()
  let action
  await act(async () => { action = update().execute({ plan_id: 'lost' }, 'apply') })
  assert.equal(calls.filter(path => path === '/platform/status').length, 2, 'the recovery status read is in flight')
  await act(async () => { update().refreshUpdateStatus() })
  let result
  await act(async () => { release({ state: 'conflict' }); result = await action })
  assert.deepEqual(result, { ok: false, state: 'conflict' })
  assert.equal(update().platform.state, 'ready', 'only the newer status paints')
})

test('a parked repair stays reachable, but a newly selected release supersedes it once unparked', async () => {
  const parked = { stage: 'resolve', target_sha: reviewedTarget }
  const { view, update, button, setPlatform } = controllerFixture({
    state: 'available', available: true, contained_upstream_sha: 'a'.repeat(40), unfinished_update: parked,
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-1')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  const incoming = { state: 'available', available: true, checked_target_sha: 'c'.repeat(40), contained_upstream_sha: 'a'.repeat(40) }
  setPlatform({ ...incoming, unfinished_update: parked })
  await act(async () => { notifyChatRun('agent-1') })
  assert.ok(button('Open chat'), 'the parked release still owns its repair')
  setPlatform(incoming)
  await act(async () => { notifyChatRun('agent-1') })
  assert.equal(button('Open chat'), undefined)
  assert.ok(button('Review update'), 'the selected release now owns the primary action')
  await act(async () => { await update().check() })
  assert.ok(button('Review update'))
  assert.equal(button('Open chat'), undefined)
})

test('a same-release restart to finish takes precedence over the earlier blocker', async () => {
  const { view, button, setPlatform } = controllerFixture({
    state: 'available', available: true, contained_upstream_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-1')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  setPlatform({
    state: 'restart_needed', available: true,
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
    unfinished_update: { stage: 'finish', action: 'restart', target_sha: reviewedTarget, restart_episode: '9'.repeat(64) },
  })
  await act(async () => { notifyChatRun('agent-1') })
  assert.ok(button('Restart to finish'))
  assert.equal(button('Open chat'), undefined)
  assert.equal(button('Ask Möbius'), undefined)
})

test('an installed release can finish replacement after a failed Apply; a failed replacement still offers repair', async () => {
  const { view, update, button, setPlatform, setRebuild, prompts } = controllerFixture({
    state: 'available', available: true, installed_release_sha: 'a'.repeat(40),
  })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Apply update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-1')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))

  setPlatform({
    state: 'activation_needed', installed_release_sha: reviewedTarget, contained_upstream_sha: reviewedTarget,
    activation: { level: 'image_rebuild', required_actions: ['image_rebuild'] },
    unfinished_update: { stage: 'finish', action: 'replace', target_sha: reviewedTarget },
  })
  await act(async () => { notifyChatRun('agent-1') })
  assert.ok(button('Finish update'))
  assert.equal(button('Ask Möbius'), undefined)
  assert.doesNotMatch(view.container.textContent, /Example apply error/)

  setRebuild({ state: 'failed', expected_sha: reviewedTarget })
  await act(async () => { notifyChatRun('agent-1') })
  assert.equal(button('Finish update'), undefined)
  assert.ok(button('Ask Möbius'), 'the failure of the current replacement is still actionable')
  click(button('Ask Möbius'))
  await find(view, 'Update repair agent-2')
  assert.match(prompts[1], /"reviewed_release": null/)
  assert.equal(update().repair?.operation, 'replacement')
})

test('a same-release rebuild remains the primary action and review replaces an open dock', async () => {
  const { view, button, setPlatform } = controllerFixture({
    state: 'available', available: true, contained_upstream_sha: 'a'.repeat(40),
  }, { activation: { level: 'host_maintenance', required_actions: ['host_maintenance'] } })
  await act(async () => {})
  click(button('Review update'))
  await act(async () => {})
  click(button('Fix with an agent'))
  await find(view, 'Update repair agent-1')
  setPlatform({
    state: 'ready',
    activation: { level: 'image_rebuild', required_actions: ['image_rebuild'] },
    unfinished_update: { stage: 'finish', action: 'replace', target_sha: reviewedTarget },
  })
  await act(async () => { notifyChatRun('agent-1') })
  assert.ok(button('Finish update'))
  assert.equal(button('Ask Möbius'), undefined)
  click(button('Finish update'))
  assert.equal(view.container.querySelector('.integrated-chat-layer'), null)
  assert.equal(view.container.querySelectorAll('[role="dialog"]').length, 1)
  assert.ok(view.container.querySelector('.urm'))
})

test('a deleted resolver offers an explicit new chat instead of opening the same dead ID', async () => {
  const { view, button, calls, missingChats } = controllerFixture({
    state: 'conflict', conflict_chat_id: 'repair-1',
  })
  missingChats.add('repair-1')
  await act(async () => {})
  click(button('Finish in chat'))
  await find(view, 'This update chat is no longer available.')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
  click(button('Start a new chat'))
  await find(view, 'Update repair repair-2')
  assert.equal(calls.filter(path => path === '/platform/conflict-resolver-chat').length, 1)
})

test('an unavailable status after viewing a deleted resolver offers a read-only recheck', async () => {
  const { view, button, calls, missingChats, holdStatus } = controllerFixture({
    state: 'conflict', conflict_chat_id: 'repair-1',
  })
  missingChats.add('repair-1')
  await act(async () => {})
  click(button('Finish in chat'))
  await find(view, 'This update chat is no longer available.')
  const failRead = holdStatus()
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await act(async () => { failRead({}, 503) })
  const reads = calls.filter(path => path === '/platform/status').length
  assert.equal(button('Start a new chat'), undefined)
  click(button('Recheck status'))
  await act(async () => {})
  assert.equal(calls.filter(path => path === '/platform/status').length, reads + 1)
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'))
  assert.ok(button('Start a new chat'))
})

test('a replacement resolver opens even if an intervening status read still names the deleted chat', async () => {
  const prior = { state: 'conflict', conflict_chat_id: 'repair-1', checked_target_sha: reviewedTarget }
  const { view, update, button, calls, holdResolver, missingChats, setPlatform } = controllerFixture(prior)
  missingChats.add('repair-1')
  await act(async () => {})
  click(button('Finish in chat'))
  await find(view, 'This update chat is no longer available.')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await act(async () => {})
  const acceptResolver = holdResolver()
  click(button('Start a new chat'))
  await act(async () => {})
  setPlatform(prior)
  await act(async () => { await update().refreshUpdateStatus() })
  await act(async () => { acceptResolver('repair-2') })
  await find(view, 'Update repair repair-2')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await act(async () => {})
  assert.equal(update().boundResolverId, 'repair-2')
  click(button('Finish in chat'))
  await find(view, 'Update repair repair-2')
  assert.equal(calls.filter(path => path === '/platform/conflict-resolver-chat').length, 1)
})

test('a resolver reply without a chat still reconciles Settings without trying again', async () => {
  const { view, button, update, calls } = controllerFixture({ state: 'conflict' }, { missingResolverReply: true })
  await act(async () => {})
  click(button('Finish update'))
  await act(async () => {})
  assert.equal(update().platform.state, 'available')
  assert.equal(calls.filter(path => path === '/platform/conflict-resolver-chat').length, 1)
  assert.equal(view.container.querySelector('[role="dialog"]'), null)
})

test('an unrenderable preview leaves Settings available with a direct repair link', async () => {
  const message = { id: 'unrenderable', get role() { throw new Error('Unrenderable fixture message') } }
  useChatFetch({ messages: [message], total: 1 })
  const { view, button } = fixture(1400)
  click(button('Finish in chat'))
  for (let i = 0; i < 40 && !view.container.querySelector('[role="alert"]'); i += 1) {
    await act(() => new Promise(resolve => setTimeout(resolve, 10)))
  }
  assert.match(view.container.querySelector('[role="alert"]').textContent, /Couldn't open this panel/)
  assert.ok(button('Finish in chat'), 'the failure does not replace Settings')
  assert.equal(view.container.querySelector('.settings__update-chat-fallback').getAttribute('href'),
    '/shell/?chat=repair-1&repair=1')
  click(button('Close'))
  assert.equal(view.container.querySelector('[role="alert"]'), null)
})

test('a repair preview treats app blocks, app links and remote images as text', async () => {
  const appBlock = { app: 'example', title: 'Interactive card', intent: 'open:example', session: true }
  const body = ['Readable reply', '', '```mobius-app', JSON.stringify(appBlock), '```', '',
    '[Open saved page](/shell/?app=pages&intent=artifact:example)', '',
    '![External photo](https://media.example.test/preview.png)'].join('\n')
  useChatFetch({ messages: [
    { id: 'owner', role: 'user', content: 'Owner message\n<app_state>hidden context</app_state>' },
    { id: 'assistant', role: 'assistant', blocks: [{ type: 'text', content: body }] },
    { id: 'machine', role: 'assistant', kind: 'compaction', content: 'Machine briefing' },
  ], total: 3 })
  const { view, button } = fixture(1400)
  click(button('Finish in chat'))
  const panel = await find(view, 'Readable reply')
  assert.match(panel.textContent, /Owner message/)
  assert.doesNotMatch(panel.textContent, /hidden context|Machine briefing/)
  assert.match(panel.textContent, /Interactive card/)
  assert.match(panel.textContent, /Open saved page/)
  assert.match(panel.textContent, /External photo/)
  assert.equal(panel.querySelector('.md-app-block'), null)
  assert.equal(panel.querySelector('iframe'), null)
  assert.equal(panel.querySelector('img'), null)
  assert.deepEqual(panel.querySelectorAll('a').map(link => link.className), ['integrated-chat__open'])
})

test('a routine unpinned restart leaves Review update available for batching', async () => {
  const { button } = controllerFixture({
    state: 'restart_needed', available: true,
    activation: { level: 'server_restart', required_actions: ['server_restart'] },
  })
  await act(async () => {})
  assert.ok(button('Review update'))
  assert.ok(button('Restart'))
  assert.equal(button('Restart to finish'), undefined)
})

test('a removed repair chat is reported without a broken Open chat action', async () => {
  useChatFetch({}, 404)
  const { view, button } = fixture(1400)
  click(button('Finish in chat'))
  await find(view, 'This update chat is no longer available.')
  assert.equal(view.container.querySelector('.integrated-chat__open'), null)
})
