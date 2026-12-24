/* Opening an app, project or artifact moves it in Recents at once and records
   the opening on the server once per visit. */
import test from 'node:test'
import assert from 'node:assert/strict'
import { api, remoteProjectId } from '../../../api/client.js'
import { appSourceProjectId } from '../../../lib/appSourceProject.js'
import { renderHook } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'
import useRecencyMarks from '../useRecencyMarks.js'

const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve() }

// A query cache that keeps lists by key and logs every write and invalidation
// alongside the server calls, so the order between them is visible.
function fakeQueryClient(log, lists) {
  const cache = new Map(Object.entries(lists))
  return {
    read: key => cache.get(key),
    setQueryData(queryKey, update) {
      const key = queryKey.join('/')
      cache.set(key, update(cache.get(key)))
      log.push(`cache ${key}`)
    },
    invalidateQueries({ queryKey }) {
      log.push(`invalidate ${queryKey.join('/')}`)
      return Promise.resolve()
    },
  }
}

function setup(t, { reply = () => Promise.resolve({ ok: true }) } = {}) {
  const log = []
  const saves = []
  for (const [group, name] of [['apps', 'markOpened'], ['projects', 'markOpened'], ['projects', 'markArtifactOpened']]) {
    const original = api[group][name]
    t.after(() => { api[group][name] = original })
    api[group][name] = (...args) => {
      const call = `${group}.${name} ${args.join(' ')}`
      log.push(call)
      saves.push(call)
      return reply(call)
    }
  }
  const queryClient = fakeQueryClient(log, {
    apps: [{ id: 7, name: 'Kanban' }, { id: 8, name: 'Notes' }],
    projects: [
      { id: 'garden', artifacts: [{ id: 'plan' }, { id: 'map' }] },
      { id: 'shed', artifacts: [] },
    ],
  })
  const view = { activeView: 'chat', activeAppId: null, activeProjectId: null, activeArtifactRef: null }
  const hook = renderHook(() => useRecencyMarks({ ...view, queryClient }))
  t.after(() => hook.unmount())
  return {
    log,
    saves,
    queryClient,
    show: next => {
      Object.assign(view, { activeAppId: null, activeProjectId: null, activeArtifactRef: null }, next)
      hook.rerender()
    },
  }
}

test('opening an app promotes it in the cache before the save, and again once saved', async t => {
  const shell = setup(t)
  shell.show({ activeView: 'canvas', activeAppId: '7' })
  assert.deepEqual(shell.log, ['cache apps', 'apps.markOpened 7'])
  const promoted = shell.queryClient.read('apps')
  assert.ok(promoted[0].last_opened_at)
  assert.equal(promoted[1].last_opened_at, undefined)
  await flush()
  assert.deepEqual(shell.log, [
    'cache apps', 'apps.markOpened 7', 'cache apps', 'invalidate chat-app-artifacts',
  ])
})

test('opening a project or an artifact promotes that row only', async t => {
  const shell = setup(t)
  shell.show({ activeView: 'project', activeProjectId: 'garden' })
  assert.deepEqual(shell.log, ['cache projects', 'projects.markOpened garden'])
  let projects = shell.queryClient.read('projects')
  assert.ok(projects[0].last_opened_at)
  assert.equal(projects[1].last_opened_at, undefined)
  await flush()
  assert.deepEqual(shell.log.slice(2), ['cache projects'])

  shell.log.length = 0
  shell.show({ activeView: 'artifact', activeArtifactRef: 'garden:map' })
  assert.deepEqual(shell.log, ['cache projects', 'projects.markArtifactOpened garden map'])
  projects = shell.queryClient.read('projects')
  assert.equal(projects[0].artifacts[0].last_opened_at, undefined)
  assert.ok(projects[0].artifacts[1].last_opened_at)
})

test('a refused save refetches the list instead of promoting again', async t => {
  const shell = setup(t, { reply: () => Promise.resolve({ ok: false }) })
  shell.show({ activeView: 'canvas', activeAppId: 7 })
  await flush()
  assert.deepEqual(shell.log, ['cache apps', 'apps.markOpened 7', 'invalidate apps'])

  shell.log.length = 0
  shell.show({ activeView: 'project', activeProjectId: 'garden' })
  await flush()
  assert.deepEqual(shell.log, ['cache projects', 'projects.markOpened garden', 'invalidate projects'])

  shell.log.length = 0
  shell.show({ activeView: 'artifact', activeArtifactRef: 'garden:plan' })
  await flush()
  assert.deepEqual(shell.log, ['cache projects', 'projects.markArtifactOpened garden plan', 'invalidate projects'])
})

test('an offline save keeps the optimistic order without refetching', async t => {
  const shell = setup(t, { reply: () => Promise.reject(new TypeError('offline')) })
  shell.show({ activeView: 'canvas', activeAppId: 7 })
  await flush()
  assert.deepEqual(shell.log, ['cache apps', 'apps.markOpened 7'])
})

test('the same item is marked once per visit, and leaving its view resets that', async t => {
  const shell = setup(t)
  shell.show({ activeView: 'canvas', activeAppId: 7 })
  shell.show({ activeView: 'canvas', activeAppId: '7' })
  assert.deepEqual(shell.saves, ['apps.markOpened 7'])
  shell.show({ activeView: 'canvas', activeAppId: 8 })
  assert.deepEqual(shell.saves, ['apps.markOpened 7', 'apps.markOpened 8'])
  shell.show({ activeView: 'chat' })
  shell.show({ activeView: 'canvas', activeAppId: 8 })
  assert.equal(shell.saves.length, 3)

  shell.show({ activeView: 'project', activeProjectId: 'garden' })
  shell.show({ activeView: 'project', activeProjectId: 'garden' })
  shell.show({ activeView: 'artifact', activeArtifactRef: 'garden:plan' })
  shell.show({ activeView: 'artifact', activeArtifactRef: 'garden:plan' })
  shell.show({ activeView: 'project', activeProjectId: 'garden' })
  assert.deepEqual(shell.saves.slice(3), [
    'projects.markOpened garden',
    'projects.markArtifactOpened garden plan',
    'projects.markOpened garden',
  ])
})

test('remote and app-source projects, and unusable ids, are not marked', async t => {
  const shell = setup(t)
  shell.show({ activeView: 'project', activeProjectId: remoteProjectId('inv-1') })
  shell.show({ activeView: 'project', activeProjectId: appSourceProjectId(7) })
  shell.show({ activeView: 'artifact', activeArtifactRef: `${remoteProjectId('inv-1')}:plan` })
  shell.show({ activeView: 'artifact', activeArtifactRef: 'no-separator' })
  shell.show({ activeView: 'canvas', activeAppId: 'kanban' })
  shell.show({ activeView: 'canvas', activeAppId: 0 })
  assert.deepEqual(shell.log, [])
})
