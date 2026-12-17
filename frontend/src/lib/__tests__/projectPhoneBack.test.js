/* On a phone, Back steps back one level inside a project: an open item to the
   drawer, Changes to Files, Files to the drawer's first level, and only then
   out of the project. The shell's history is modelled by its dismissible
   contract (useNavigation openHistoryDismiss / closeHistoryDismiss): opening
   pushes an entry; an explicit close dismisses at once and consumes the entry
   only when it is on top; Back pops the top entry and dismisses whatever
   still owns it. An entry nobody owns any more is a dead Back. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import React, { act } from 'react'
import { h, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { HistoryDismissProvider } = await vite.ssrLoadModule('/src/hooks/useHistoryDismiss.jsx')
const { default: useProjectBackSteps } = await vite.ssrLoadModule('/src/components/Projects/useProjectBackSteps.js')
afterEach(unmountAll)
after(() => vite.close())

function shellHistory() {
  const entries = []
  const owners = new Map()
  let nextId = 0
  const history = {
    entries,
    left: 0,
    deadBacks: 0,
    open(onDismiss) {
      const id = `entry-${++nextId}`
      entries.push(id)
      owners.set(id, onDismiss)
      return id
    },
    close(id) {
      const onDismiss = owners.get(id)
      if (!onDismiss) return false
      owners.delete(id)
      onDismiss()
      if (entries.at(-1) === id) entries.pop()
      return true
    },
    unregister(id) { owners.delete(id) },
    back() {
      act(() => {
        const id = entries.pop()
        if (!id) { history.left += 1; return }
        const onDismiss = owners.get(id)
        owners.delete(id)
        if (onDismiss) onDismiss()
        else history.deadBacks += 1
      })
    },
  }
  return history
}

function Project({ phone, start, view }) {
  const [drawerOpen, setDrawerOpen] = React.useState(start.drawerOpen ?? false)
  const [filesIn, setFilesIn] = React.useState(start.filesIn ?? false)
  const [filesView, setFilesView] = React.useState(start.filesView ?? 'files')
  const steps = useProjectBackSteps({ phone, drawerOpen, setDrawerOpen, filesIn, setFilesIn, filesView, setFilesView })
  view.current = {
    steps,
    level: !drawerOpen ? 'screen' : !filesIn ? 'drawer' : filesView,
    // What the project's rows do (ProjectWorkspace): Files steps in, its count
    // opens Changes, and opening an item or tapping the scrim closes the drawer.
    files: () => { setFilesView('files'); setFilesIn(true) },
    changes: () => setFilesView('changes'),
    closeDrawer: () => setDrawerOpen(false),
  }
  return null
}

function openProject({ phone = true, start = {} } = {}) {
  const history = shellHistory()
  const view = { current: null }
  const provider = node => h(HistoryDismissProvider, {
    openHistoryDismiss: history.open,
    closeHistoryDismiss: history.close,
    unregisterHistoryDismiss: history.unregister,
  }, node)
  const mounted = mount(h(Project, { phone, start, view }), { wrap: provider })
  const tap = action => act(() => view.current[action]())
  const step = name => act(() => view.current.steps[name]())
  return { history, view, tap, step, mounted, level: () => view.current.level }
}

test('Back from an open item returns to the drawer, then leaves the project', () => {
  const project = openProject()
  assert.equal(project.level(), 'screen')
  project.history.back()
  assert.equal(project.level(), 'drawer')
  assert.equal(project.history.left, 0)
  project.history.back()
  assert.equal(project.history.left, 1, 'from the drawer Back leaves the project')
  assert.equal(project.history.deadBacks, 0)
})

test('a file opened from Changes steps back through Changes and Files before leaving', () => {
  const project = openProject({ start: { drawerOpen: true } })
  assert.deepEqual(project.history.entries, [], 'the drawer itself is the level Back returns to')
  project.tap('files')
  project.tap('changes')
  project.tap('closeDrawer')
  assert.equal(project.history.entries.length, 3)
  const levels = []
  for (let i = 0; i < 3; i += 1) {
    project.history.back()
    levels.push(project.level())
  }
  assert.deepEqual(levels, ['changes', 'files', 'drawer'])
  project.history.back()
  assert.equal(project.history.left, 1)
  assert.equal(project.history.deadBacks, 0)
})

test('the drawer’s own Back buttons and the menu button take the same steps, leaving no dead Back', () => {
  const project = openProject()
  project.step('openDrawer')
  assert.equal(project.level(), 'drawer')
  project.tap('files')
  project.tap('changes')
  project.step('leaveChanges')
  assert.equal(project.level(), 'files')
  project.step('leaveFiles')
  assert.equal(project.level(), 'drawer')
  assert.deepEqual(project.history.entries, [])
  project.history.back()
  assert.equal(project.history.left, 1, 'with the drawer open Back leaves at once')
  assert.equal(project.history.deadBacks, 0)
})

test('a project restored at Changes with an item open rebuilds its levels in order', () => {
  const project = openProject({ start: { filesIn: true, filesView: 'changes' } })
  assert.equal(project.history.entries.length, 3)
  project.history.back()
  assert.equal(project.level(), 'changes')
  project.history.back()
  assert.equal(project.level(), 'files')
  project.history.back()
  assert.equal(project.level(), 'drawer')
})

test('a wide screen keeps its sidebar in view and adds nothing to history', () => {
  const project = openProject({ phone: false, start: { drawerOpen: true } })
  project.tap('files')
  project.tap('changes')
  assert.deepEqual(project.history.entries, [])
  project.step('leaveChanges')
  assert.equal(project.level(), 'files')
  project.step('leaveFiles')
  assert.equal(project.level(), 'drawer')
  project.history.back()
  assert.equal(project.history.left, 1)
})

test('a project behind another screen pushes nothing until it comes to the front', () => {
  const history = shellHistory()
  const view = { current: null }
  const provider = node => h(HistoryDismissProvider, {
    openHistoryDismiss: history.open,
    closeHistoryDismiss: history.close,
    unregisterHistoryDismiss: history.unregister,
  }, node)
  const mounted = mount(h(Project, { phone: false, start: {}, view }), { wrap: provider })
  assert.deepEqual(history.entries, [])
  mounted.rerender(h(Project, { phone: true, start: {}, view }))
  assert.equal(history.entries.length, 1)
  history.back()
  assert.equal(view.current.level, 'drawer')
})
