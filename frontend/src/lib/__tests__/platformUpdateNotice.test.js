/* An Apply refused because another update action is running says so in the
   Updates row. That message must go once the owner moves on: opening a review
   (clearError) or checking for updates. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { h, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

// The mounted DOM's window has no timers.
window.setTimeout ??= setTimeout
window.clearTimeout ??= clearTimeout

const vite = await createSsrRenderServer()
const { default: usePlatformUpdates } = await vite.ssrLoadModule('/src/components/SettingsView/usePlatformUpdates.js')
after(() => vite.close())

const realFetch = globalThis.fetch
let client
afterEach(() => { unmountAll(); client?.clear(); globalThis.fetch = realFetch })

const PLAN = { plan_id: 'p'.repeat(64), current_sha: 'a'.repeat(40), target_sha: 'b'.repeat(40) }

async function until(ready) {
  const deadline = Date.now() + 5000
  while (!ready() && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 5))
  assert.ok(ready(), 'the expected step never happened')
}

// Two presses: the first update runs until the test ends it, the second is refused.
async function refusedApply() {
  let finishApply
  globalThis.fetch = (url, { method = 'GET' } = {}) => (
    String(url).endsWith('/platform/apply') && method === 'POST'
      ? new Promise(resolve => { finishApply = () => resolve(Response.json({ state: 'up_to_date' })) })
      : Promise.resolve(Response.json({ state: 'up_to_date' }))
  )
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  let update
  const Probe = () => { update = usePlatformUpdates({ active: false }); return null }
  mount(h(QueryClientProvider, { client }, h(Probe)))
  const first = update.execute(PLAN, 'apply')
  await until(() => finishApply)
  assert.deepEqual(await update.execute(PLAN, 'apply'), { ok: false })
  await until(() => /did not start/.test(update.notice))
  finishApply()
  await first
  await until(() => !update.busy)
  assert.match(update.notice, /did not start/, 'the message outlives the other action until the owner moves on')
  return () => update
}

test('opening a review clears the message that an update did not start', async () => {
  const current = await refusedApply()
  current().clearError()
  await until(() => current().notice === '')
})

test('checking for updates clears the message that an update did not start', async () => {
  const current = await refusedApply()
  void current().check()
  await until(() => current().notice === '')
})
