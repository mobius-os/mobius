import test from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'
import { subscribeShellLaunchTargets } from '../../../lib/shellLaunchTargets.js'
import useProjectTarget from '../useProjectTarget.js'

globalThis.location = { origin: 'https://mobius.test' }

// A shell whose project list, boot and navigation the test moves by hand.
function shell({ initialId = null, projects = null, booted = true } = {}) {
  const opened = []
  const navigationEpochRef = { current: 0 }
  const state = { projects: projects ?? [], listSettled: projects !== null, bootRouteApplied: booted }
  const hook = renderHook(() => useProjectTarget({
    initialId,
    ...state,
    findProject: id => state.projects.find(row => row.id === id) ?? null,
    navigationEpochRef,
    open: project => { opened.push(project.id) },
    openList: () => { opened.push('Projects') },
  }))
  return {
    opened,
    target: id => hook.result.current(id),
    update: next => { Object.assign(state, next); hook.rerender() },
    navigate: () => { navigationEpochRef.current += 1; hook.rerender() },
    // The boot route is applied and rendered in one commit.
    boot: () => { navigationEpochRef.current += 1; state.bootRouteApplied = true; hook.rerender() },
  }
}

const garden = { id: 'garden' }

test('an installed-app launch keeps its project until the list has it', () => {
  const app = shell()
  let consumer
  const stop = subscribeShellLaunchTargets(
    target => app.target(target.view === 'project' ? target.projectId : null),
    { launchQueue: { setConsumer: fn => { consumer = fn } }, serviceWorker: null },
  )
  consumer({ targetURL: 'https://mobius.test/shell/?project=garden' })
  assert.deepEqual(app.opened, [])
  app.update({ projects: [garden], listSettled: true })
  assert.deepEqual(app.opened, ['garden'])
  app.update({ projects: [{ ...garden }] })
  assert.deepEqual(app.opened, ['garden'])
  stop()
})

test('a push click message keeps its project the same way', () => {
  const app = shell()
  const serviceWorker = new EventTarget()
  const stop = subscribeShellLaunchTargets(target => app.target(target.projectId), { serviceWorker })
  serviceWorker.dispatchEvent(Object.assign(new Event('message'), {
    data: { type: 'notification-click', target: '/shell/?project=garden' },
  }))
  app.update({ projects: [garden], listSettled: true })
  assert.deepEqual(app.opened, ['garden'])
  stop()
})

test('a project missing from a loaded list opens Projects', () => {
  const app = shell({ projects: [{ id: 'other' }] })
  app.target('garden')
  assert.deepEqual(app.opened, ['Projects'])
})

test('a remembered list without the project waits for the one being fetched', () => {
  const app = shell({ projects: [{ id: 'other' }] })
  app.update({ listSettled: false })
  app.target('garden')
  assert.deepEqual(app.opened, [])
  app.update({ projects: [{ id: 'other' }, garden], listSettled: true })
  assert.deepEqual(app.opened, ['garden'])
})

test('a project already in the list opens at once, each time it is asked for', () => {
  const app = shell({ projects: [garden] })
  app.update({ listSettled: false })
  app.target('garden')
  app.navigate()
  app.target('garden')
  assert.deepEqual(app.opened, ['garden', 'garden'])
})

test('going elsewhere while the list loads wins over the held project', () => {
  const app = shell()
  app.target('garden')
  app.navigate()
  app.update({ projects: [garden], listSettled: true })
  assert.deepEqual(app.opened, [])
})

test('a later target replaces the held project', () => {
  const app = shell()
  app.target('garden')
  app.target('shed')
  app.update({ projects: [garden, { id: 'shed' }], listSettled: true })
  assert.deepEqual(app.opened, ['shed'])
  const other = shell()
  other.target('garden')
  other.target(null)
  other.update({ projects: [garden], listSettled: true })
  assert.deepEqual(other.opened, [])
})

for (const cold of [true, false]) {
  test(`the boot route itself does not count as going elsewhere (${cold ? 'cold link' : 'queued launch'})`, () => {
    const app = shell({ initialId: cold ? 'garden' : null, booted: false })
    if (!cold) app.target('garden')
    app.boot()
    app.update({ projects: [garden], listSettled: true })
    assert.deepEqual(app.opened, ['garden'])
  })
}
