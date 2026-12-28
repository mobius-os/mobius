/* An Apply's error describes the state it ran against. Settings' Updates row
   shows it under the repair reason, so it stays while the update stays in that
   state, however often it is read, and goes once other work moved the update
   on. Checking for updates drops its code with it. */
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

// `apply` answers POST /platform/apply; reads report `status()`, or fail when
// it returns null.
function serve(apply, status = () => 'available') {
  globalThis.fetch = (url, { method = 'GET' } = {}) => {
    const path = String(url)
    if (path.endsWith('/platform/apply') && method === 'POST') return Promise.resolve(apply())
    if (path.endsWith('/admin/rebuild')) return Promise.resolve(Response.json({ supported: true, state: 'idle' }))
    const state = status()
    return state ? Promise.resolve(Response.json({ state, available: true }))
      : Promise.reject(new TypeError('Failed to fetch'))
  }
}

function mountHook(props) {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  let update
  const Probe = next => { update = usePlatformUpdates(next); return null }
  const view = mount(h(QueryClientProvider, { client }, h(Probe, props)))
  return {
    current: () => update,
    rerender: next => view.rerender(h(QueryClientProvider, { client }, h(Probe, next))),
  }
}

test('an attempt\'s error lasts until the update leaves the state it failed in', async () => {
  let state = 'available'
  let reads = 0
  serve(() => new Response('{', { status: 200, headers: { 'Content-Type': 'application/json' } }),
    () => { reads += 1; return state })
  const hook = mountHook({ active: true, refreshToken: 0 })
  await until(() => hook.current().platform?.state === 'available')
  // Read again the way an agent's finished shell change does.
  let token = 0
  const readAgain = async () => {
    const before = reads
    hook.rerender({ active: true, refreshToken: ++token })
    await until(() => reads > before)
    await new Promise(resolve => setTimeout(resolve, 30))
  }

  // It fails while another surface covers Settings, so nobody has read it yet.
  const applying = hook.current().execute(PLAN, 'apply')
  hook.rerender({ active: false, refreshToken: 0 })
  await applying
  await until(() => /unexpected result/.test(hook.current().error) && !hook.current().busy)
  hook.rerender({ active: true, refreshToken: 0 })
  await new Promise(resolve => setTimeout(resolve, 30))
  assert.match(hook.current().error, /unexpected result/, 'showing Settings again keeps it')

  await readAgain()
  assert.match(hook.current().error, /unexpected result/, 'unrelated work changed nothing here')
  state = null
  await readAgain()
  assert.match(hook.current().error, /unexpected result/, 'an unreadable status proves nothing')

  state = 'restart_needed'
  await readAgain()
  assert.equal(hook.current().error, '', 'an agent finished the update')
})

test('checking for updates drops an attempt\'s error code with its message', async () => {
  serve(() => Response.json({ detail: { code: 'update_plan_stale', message: 'The reviewed plan is stale.' } }, { status: 409 }))
  const hook = mountHook({ active: false })

  await hook.current().execute(PLAN, 'apply')
  await until(() => hook.current().errorCode === 'update_plan_stale')
  assert.equal(hook.current().error, 'The reviewed plan is stale.')

  await hook.current().check()
  // A stale code would otherwise keep deciding whether repair is offered.
  await until(() => hook.current().phase === 'idle' && hook.current().error === '' && hook.current().errorCode === '')
})
