import { afterEach, beforeEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { QueryClient, QueryObserver } from '@tanstack/query-core'
import { renderHook, useSyncExternalStore } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'

const key = ['platform', 'auto-update']
const env = { client: null, api: { platform: {} } }
const refresh = async client => {
  await client.cancelQueries({ queryKey: key, exact: true })
  return client.invalidateQueries({ queryKey: key, exact: true })
}
const queries = { current: { key, refresh, useQuery: () => {
  const client = env.client
  const state = useSyncExternalStore(callback => client.getQueryCache().subscribe(callback), () => client.getQueryState(key))
  return {
    data: state?.data,
    isError: state?.status === 'error',
    isFetching: state?.fetchStatus === 'fetching',
    refetch: () => client.fetchQuery({ queryKey: key }),
  }
} } }
globalThis.__automaticUpdatesBoundary = { api: env.api, queries, useQueryClient: () => env.client }
const boundary = registerHooks({ resolve(specifier, context, nextResolve) {
  if (context.parentURL?.endsWith('/SettingsView/useAutomaticUpdates.js')) {
    const exported = {
      '../../api/client.js': ['api', 'api'],
      '../../hooks/queries.js': ['platformAutoUpdateQueries', 'queries'],
      '@tanstack/react-query': ['useQueryClient', 'useQueryClient'],
    }[specifier]
    if (exported) return {
      url: `data:text/javascript,export const ${exported[0]}=globalThis.__automaticUpdatesBoundary.${exported[1]}`,
      shortCircuit: true,
    }
  }
  return nextResolve(specifier, context)
} })
const { default: useAutomaticUpdates } = await import('../useAutomaticUpdates.js')
const { deviceTimeZone } = await import('../../../lib/platformAutoUpdate.js')
const zone = deviceTimeZone()
boundary.deregister()
delete globalThis.__automaticUpdatesBoundary

const original = {
  schedule: { enabled: true, frequency: 'weekly', weekday: 6, day_of_month: 1, time: '03:00', timezone: zone, future_policy: { keep: true } },
  next_run: '2026-12-19T14:00:00Z', last_run: { text: 'No update was available.' }, pending: null,
}
const json = (body, status = 200) => new Response(JSON.stringify(body), { status })
const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done }); return { promise, resolve } }
const tick = async () => { for (let i = 0; i < 4; i += 1) await new Promise(resolve => setTimeout(resolve, 0)) }
let server, writes, reads, hook
beforeEach(() => {
  server = structuredClone(original)
  writes = []
  reads = 0
  env.api.platform.autoUpdate = async () => { reads += 1; return json(server) }
  env.api.platform.saveAutoUpdate = async schedule => {
    writes.push(schedule)
    server = { ...server, schedule, next_run: '2026-12-20T15:00:00Z' }
    return json(server)
  }
  env.client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  env.client.setQueryDefaults(key, { queryFn: async () => (await env.api.platform.autoUpdate()).json() })
  env.client.setQueryData(key, structuredClone(original))
  hook = renderHook(useAutomaticUpdates, { active: true })
})
afterEach(() => { hook.unmount(); env.client.clear() })

test('editing every schedule choice and dismissing never writes or mutates persisted data', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ enabled: false, frequency: 'monthly', day_of_month: 31, weekday: 2, time: '04:15' })
  assert.equal(hook.result.current.draft.frequency, 'monthly')
  assert.equal(hook.result.current.dirty, true)
  assert.deepEqual(env.client.getQueryData(key), original)
  hook.result.current.dismiss()
  assert.equal(hook.result.current.draft, null)
  assert.equal(await hook.result.current.save(), false)
  assert.equal(writes.length, 0)
  assert.equal(reads, 0)
  hook.result.current.beginEdit()
  assert.deepEqual(hook.result.current.draft, original.schedule)
})

test('only explicit save writes; it refreshes unknown server fields and saves this device time zone, as before', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '04:15', timezone: 'UTC', future_policy: null })
  server.schedule = { ...server.schedule, timezone: 'Asia/Tokyo', future_policy: { keep: 'new' }, future_field: 42 }
  assert.equal(await hook.result.current.save(), true)
  assert.equal(reads, 1)
  assert.deepEqual(writes, [{ ...server.schedule, time: '04:15', timezone: zone }])
  assert.equal(env.client.getQueryData(key).next_run, '2026-12-20T15:00:00Z')
  assert.equal(hook.result.current.draft, null)
  assert.ok(hook.result.current.savedAt > 0)
})

test('turning updates off after clearing the time keeps the saved time, so Off can be saved', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '' })
  assert.equal(hook.result.current.draft.time, '')
  hook.result.current.change({ enabled: false })
  assert.equal(hook.result.current.draft.time, '03:00')
  assert.equal(hook.result.current.draft.enabled, false)
  assert.equal(hook.result.current.dirty, true)
  assert.equal(await hook.result.current.save(), true)
  assert.equal(writes[0].enabled, false)
  assert.equal(writes[0].time, '03:00')
})

test('a schedule changed elsewhere is shown for review instead of saving one the sheet never showed', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ weekday: 0 })
  server.schedule = { ...server.schedule, frequency: 'monthly', day_of_month: 15 }
  assert.equal(await hook.result.current.save(), false)
  assert.equal(writes.length, 0)
  assert.match(hook.result.current.error, /changed somewhere else/)
  assert.equal(hook.result.current.draft.frequency, 'monthly')
  assert.equal(hook.result.current.draft.day_of_month, 15)
  assert.equal(hook.result.current.draft.weekday, 0, 'the edit is kept for review')
  assert.equal(env.client.getQueryData(key).schedule.frequency, 'monthly')
  assert.equal(hook.result.current.saving, false)
  // Saving again writes exactly what the sheet now shows.
  assert.equal(await hook.result.current.save(), true)
  assert.equal(writes.length, 1)
  assert.equal(writes[0].frequency, 'monthly')
  assert.equal(writes[0].day_of_month, 15)
})

test('background refetch cannot overwrite an open draft or be mistaken for an implicit save', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '06:30' })
  server.schedule = { ...server.schedule, time: '23:00', future_field: 'retained' }
  await env.client.fetchQuery({ queryKey: key })
  assert.equal(hook.result.current.draft.time, '06:30')
  assert.equal(hook.result.current.view.schedule.time, '23:00')
  assert.equal(writes.length, 0)
  await hook.result.current.save()
  assert.equal(writes[0].time, '06:30')
  assert.equal(writes[0].future_field, 'retained')
})

test('save failure keeps the draft for retry without publishing a false next run', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ enabled: false })
  const persist = env.api.platform.saveAutoUpdate
  env.api.platform.saveAutoUpdate = async () => json({ detail: { message: 'Schedule unavailable' } }, 503)
  assert.equal(await hook.result.current.save(), false)
  assert.equal(hook.result.current.draft.enabled, false)
  assert.equal(hook.result.current.dirty, true)
  assert.match(hook.result.current.error, /Schedule unavailable/)
  assert.equal(hook.result.current.saving, false)
  assert.deepEqual(env.client.getQueryData(key), original)
  env.api.platform.saveAutoUpdate = persist
  assert.equal(await hook.result.current.save(), true)
  assert.equal(writes[0].enabled, false)
  assert.equal(hook.result.current.error, '')
})

test('failed refresh does not write from a stale cache, and retry retains edited choices', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ frequency: 'daily' })
  const read = env.api.platform.autoUpdate
  env.api.platform.autoUpdate = async () => json({ detail: 'Offline' }, 503)
  assert.equal(await hook.result.current.save(), false)
  assert.equal(writes.length, 0)
  assert.equal(hook.result.current.draft.frequency, 'daily')
  env.api.platform.autoUpdate = read
  await hook.result.current.save()
  assert.equal(writes[0].frequency, 'daily')
})

test('duplicate submissions are synchronously guarded and editing is disabled during a write', async () => {
  const gate = deferred()
  const persist = env.api.platform.saveAutoUpdate
  env.api.platform.saveAutoUpdate = async schedule => { await gate.promise; return persist(schedule) }
  hook.result.current.beginEdit()
  hook.result.current.change({ weekday: 0 })
  const first = hook.result.current.save()
  assert.equal(hook.result.current.saving, true)
  assert.equal(await hook.result.current.save(), false)
  hook.result.current.change({ weekday: 3 })
  assert.equal(hook.result.current.draft.weekday, 0)
  gate.resolve()
  assert.equal(await first, true)
  assert.equal(writes.length, 1)
  assert.equal(writes[0].weekday, 0)
})

test('reads already in flight and reads begun during PUT cannot replace the saved response', async () => {
  const oldRead = deferred()
  env.client.setQueryDefaults(key, { queryFn: () => oldRead.promise })
  const firstRead = env.client.fetchQuery({ queryKey: key }).catch(() => {})
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '05:00' })
  const write = deferred()
  const persist = env.api.platform.saveAutoUpdate
  env.api.platform.saveAutoUpdate = async schedule => { await write.promise; return persist(schedule) }
  const saving = hook.result.current.save()
  await tick()
  const secondRead = env.client.fetchQuery({ queryKey: key }).catch(() => {})
  write.resolve()
  await saving
  oldRead.resolve(original)
  await Promise.all([firstRead, secondRead])
  await tick()
  assert.equal(env.client.getQueryData(key).schedule.time, '05:00')
  assert.equal(env.client.getQueryData(key).next_run, '2026-12-20T15:00:00Z')
})

test('dismissing while saving does not resurrect a failed draft or error', async () => {
  const gate = deferred()
  env.api.platform.saveAutoUpdate = async () => { await gate.promise; return json({ detail: 'No' }, 500) }
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '05:00' })
  const saving = hook.result.current.save()
  await tick()
  hook.result.current.dismiss()
  gate.resolve()
  assert.equal(await saving, false)
  assert.equal(hook.result.current.draft, null)
  assert.equal(hook.result.current.error, '')
  assert.deepEqual(env.client.getQueryData(key), original)
})

test('unmounting an editor cannot race a newly mounted editor with its outstanding write', async () => {
  const gate = deferred()
  const persist = env.api.platform.saveAutoUpdate
  env.api.platform.saveAutoUpdate = async schedule => { await gate.promise; return persist(schedule) }
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '05:00' })
  const saving = hook.result.current.save()
  await tick()
  hook.unmount()
  hook = renderHook(useAutomaticUpdates, { active: true })
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '06:00' })
  assert.equal(await hook.result.current.save(), false)
  assert.match(hook.result.current.error, /still being saved/)
  gate.resolve()
  await saving
  assert.equal(env.client.getQueryData(key).schedule.time, '05:00')
  assert.equal(hook.result.current.draft.time, '06:00')
  assert.equal(await hook.result.current.save(), true)
  assert.equal(env.client.getQueryData(key).schedule.time, '06:00')
})

test('unchanged drafts cannot submit and leaving Settings discards unsaved choices', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '06:00' })
  hook.result.current.change({ time: original.schedule.time })
  assert.equal(hook.result.current.dirty, false)
  assert.equal(await hook.result.current.save(), false)
  hook.result.current.change({ weekday: 0 })
  hook.rerender({ active: false })
  assert.equal(hook.result.current.draft, null)
  assert.equal(writes.length, 0)
})

test('a schedule saved in another zone opens as a draft that adopts this device zone', async () => {
  env.client.setQueryData(key, { ...structuredClone(original), schedule: { ...original.schedule, timezone: 'Etc/GMT+12' === zone ? 'UTC' : 'Etc/GMT+12' } })
  hook.result.current.beginEdit()
  assert.equal(hook.result.current.draft.timezone, zone)
  assert.equal(hook.result.current.dirty, true)
  assert.equal(writes.length, 0)
})

test('a schedule refreshed from another zone keeps this device zone in the sheet and in the write', async () => {
  const elsewhere = zone === 'Asia/Tokyo' ? 'UTC' : 'Asia/Tokyo'
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '04:15' })
  server.schedule = { ...server.schedule, frequency: 'monthly', day_of_month: 15, timezone: elsewhere }
  assert.equal(await hook.result.current.save(), false)
  assert.equal(writes.length, 0)
  assert.equal(hook.result.current.draft.timezone, zone, 'the refreshed sheet shows the zone the next Save writes')
  assert.equal(hook.result.current.draft.time, '04:15')
  assert.equal(await hook.result.current.save(), true)
  assert.equal(writes.length, 1)
  assert.equal(writes[0].timezone, zone)
  assert.equal(writes[0].time, '04:15')
  assert.equal(writes[0].frequency, 'monthly')
})

test('retry after a lost reply does not write a schedule the server already holds', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ frequency: 'daily' })
  const persist = env.api.platform.saveAutoUpdate
  // The server stores the write, but the reply never arrives.
  env.api.platform.saveAutoUpdate = async schedule => { await persist(schedule); throw new Error('Network lost') }
  assert.equal(await hook.result.current.save(), false)
  assert.equal(writes.length, 1)
  assert.equal(hook.result.current.dirty, true)
  env.api.platform.saveAutoUpdate = persist
  assert.equal(await hook.result.current.save(), true, 'the fresh copy already matches, so Retry succeeds')
  assert.equal(writes.length, 1, 'no second write: it would move the last-handled mark past a due run')
  assert.equal(hook.result.current.draft, null)
  assert.equal(env.client.getQueryData(key).schedule.frequency, 'daily')
  assert.ok(hook.result.current.savedAt > 0)
})

test('a genuinely failed write stays retryable and writes once on retry', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ frequency: 'daily' })
  const persist = env.api.platform.saveAutoUpdate
  env.api.platform.saveAutoUpdate = async () => json({ detail: 'Unavailable' }, 503)
  assert.equal(await hook.result.current.save(), false)
  env.api.platform.saveAutoUpdate = persist
  assert.equal(await hook.result.current.save(), true)
  assert.equal(writes.length, 1)
  assert.equal(writes[0].frequency, 'daily')
})

test('a schedule changed elsewhere that already has the edits says so and leaves nothing to save', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '04:15' })
  server.schedule = { ...server.schedule, frequency: 'monthly', day_of_month: 15, time: '04:15' }
  assert.equal(await hook.result.current.save(), false)
  assert.equal(writes.length, 0)
  assert.equal(hook.result.current.dirty, false)
  assert.match(hook.result.current.error, /already includes your changes/)
  assert.equal(hook.result.current.draft.frequency, 'monthly')
})

test('retry after a lost reply does not rewrite a save that took in another tab\'s edit', async () => {
  hook.result.current.beginEdit()
  hook.result.current.change({ frequency: 'daily' })
  // Another tab changes the weekday (unused while daily) before this Save.
  server.schedule = { ...server.schedule, weekday: 2 }
  const persist = env.api.platform.saveAutoUpdate
  env.api.platform.saveAutoUpdate = async schedule => { await persist(schedule); throw new Error('Network lost') }
  assert.equal(await hook.result.current.save(), false)
  assert.equal(writes.length, 1)
  assert.equal(writes[0].weekday, 2, 'the first Save keeps the newer weekday')
  env.api.platform.saveAutoUpdate = persist
  assert.equal(await hook.result.current.save(), true)
  assert.equal(writes.length, 1, 'Retry reads back exactly what the first Save wrote, so it writes nothing')
  assert.equal(hook.result.current.draft, null)
})

// A run that finishes while an answer is on its way: the shell re-reads the view
// on the server's event, then the older answer arrives.
const finishRunDuring = method => {
  const call = env.api.platform[method]
  env.api.platform[method] = async (...args) => {
    const reply = await call(...args)
    env.api.platform[method] = call
    server = { ...server, needs_owner: true, last_run: { text: 'Review the update.' } }
    await env.client.fetchQuery({ queryKey: key })
    return reply
  }
}

for (const [name, method, edit, elsewhere] of [
  ['a saved schedule', 'saveAutoUpdate', { time: '05:00' }, {}],
  ['a schedule changed elsewhere', 'autoUpdate', { weekday: 0 }, { frequency: 'monthly', day_of_month: 15 }],
  ['a schedule already saved', 'autoUpdate', { time: '05:00' }, { time: '05:00' }],
]) {
  test(`${name} keeps the run state read while its answer was on the way`, async () => {
    hook.result.current.beginEdit()
    hook.result.current.change(edit)
    server.schedule = { ...server.schedule, ...elsewhere }
    finishRunDuring(method)
    await hook.result.current.save()
    const shown = env.client.getQueryData(key)
    assert.equal(shown.needs_owner, true, 'the dot stays on')
    assert.equal(shown.last_run.text, 'Review the update.')
    assert.deepEqual(shown.schedule, server.schedule)
    assert.equal(shown.next_run, server.next_run)
  })
}

test('a save re-reads run state the cancelled read would have shown, and a failed read does not fail the save', async t => {
  t.after(new QueryObserver(env.client, { queryKey: key, staleTime: Infinity }).subscribe(() => {}))
  const persist = env.api.platform.saveAutoUpdate
  env.api.platform.saveAutoUpdate = async schedule => {
    const reply = await persist(schedule)
    server = { ...server, needs_owner: true }
    return reply
  }
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '05:00' })
  assert.equal(await hook.result.current.save(), true)
  await tick()
  assert.equal(env.client.getQueryData(key).needs_owner, true)

  const read = env.api.platform.autoUpdate
  env.api.platform.saveAutoUpdate = async schedule => {
    env.api.platform.autoUpdate = async () => { throw new Error('Offline') }
    return persist(schedule)
  }
  hook.result.current.beginEdit()
  hook.result.current.change({ time: '06:00' })
  assert.equal(await hook.result.current.save(), true)
  await tick()
  env.api.platform.autoUpdate = read
  assert.equal(hook.result.current.error, '')
  assert.equal(env.client.getQueryData(key).schedule.time, '06:00')
})
