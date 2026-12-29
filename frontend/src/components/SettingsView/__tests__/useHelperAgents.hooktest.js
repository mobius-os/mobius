import { test } from 'node:test'
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { renderHook } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'

const env = { save: null, refresh: null }
globalThis.__helperAgentsBoundary = {
  api: { settings: { save: body => env.save(body) } },
  queries: { owner: { invalidate: () => env.refresh?.() } },
}
const boundary = registerHooks({ resolve(specifier, context, nextResolve) {
  if (context.parentURL?.endsWith('/SettingsView/useHelperAgents.js')) {
    const exported = {
      '../../api/client.js': ['api', 'api'],
      '../../hooks/queries.js': ['settingsQueries', 'queries'],
    }[specifier]
    if (exported) return {
      url: `data:text/javascript,export const ${exported[0]}=globalThis.__helperAgentsBoundary.${exported[1]}`,
      shortCircuit: true,
    }
  }
  return nextResolve(specifier, context)
} })
const { default: useHelperAgents } = await import('../useHelperAgents.js')
boundary.deregister()

const on = { enabled: true, model: null, effort: null }
const off = { ...on, enabled: false }
const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done }); return { promise, resolve } }
const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise(resolve => setTimeout(resolve, 0)) }

test('a server without helper choices offers no section', () => {
  const hook = renderHook(() => useHelperAgents({ queryClient: {}, saved: undefined }))
  assert.equal(hook.result.current.forProvider('codex'), null)
  hook.unmount()
})

test('quick changes show at once and are saved in the order they were made', async () => {
  const server = { helper_agents: {} }
  const first = deferred()
  const writes = []
  env.save = async (body) => {
    writes.push(body.helper_agents.codex)
    if (writes.length === 1) await first.promise
    Object.assign(server.helper_agents, body.helper_agents)
    return { ok: true }
  }
  const hook = renderHook(() => useHelperAgents({ queryClient: {}, saved: server.helper_agents }))
  assert.deepEqual(hook.result.current.forProvider('codex').choice, on)
  hook.result.current.forProvider('codex').onChange(off)
  hook.result.current.forProvider('codex').onChange(on)
  await settle()
  assert.deepEqual(writes, [off])
  assert.deepEqual(hook.result.current.forProvider('codex').choice, on)
  first.resolve()
  await settle()
  assert.deepEqual(writes, [off, on])
  assert.deepEqual(server.helper_agents.codex, on)
  hook.unmount()
})

test('a change that was not saved goes back to the stored choice and says so', async () => {
  env.save = async () => ({ ok: false })
  const hook = renderHook(() => useHelperAgents({ queryClient: {}, saved: { claude: on } }))
  hook.result.current.forProvider('claude').onChange(off)
  await settle()
  const { choice, error } = hook.result.current.forProvider('claude')
  assert.deepEqual(choice, on)
  assert.match(error, /not saved/)
  hook.unmount()
})
