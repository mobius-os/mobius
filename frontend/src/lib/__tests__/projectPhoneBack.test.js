/* On a phone, Back steps back one level inside a project: an open item to the
   drawer, Changes to Files, Files to the drawer's first level, and only then
   out of the project. The project holds at most one history entry, pushed
   again after each Back while a level is left. The shell's history is its
   dismissible contract, modelled in dismissibleHistoryModel.mjs. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import React, { act } from 'react'
import { h, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { shellHistory } from './dismissibleHistoryModel.mjs'

const vite = await createSsrRenderServer()
const { HistoryDismissProvider } = await vite.ssrLoadModule('/src/hooks/useHistoryDismiss.jsx')
const { default: useProjectBackSteps } = await vite.ssrLoadModule('/src/components/Projects/useProjectBackSteps.js')
afterEach(unmountAll)
after(() => vite.close())

function Project({ phone, inFront = true, overlayOpen = false, start, view }) {
  const [drawerOpen, setDrawerOpen] = React.useState(start.drawerOpen ?? false)
  const [filesIn, setFilesIn] = React.useState(start.filesIn ?? false)
  const [filesView, setFilesView] = React.useState(start.filesView ?? 'files')
  useProjectBackSteps({ phone, inFront, overlayOpen, drawerOpen, setDrawerOpen, filesIn, setFilesIn, filesView, setFilesView })
  view.current = {
    level: !drawerOpen ? 'screen' : !filesIn ? 'drawer' : filesView,
    // What the project's controls do (ProjectWorkspace): Files steps in, its
    // count opens Changes, opening an item or tapping the scrim closes the
    // drawer, the menu button opens it, and the drawer's Back buttons leave
    // Changes and Files.
    files: () => { setFilesView('files'); setFilesIn(true) },
    changes: () => setFilesView('changes'),
    closeDrawer: () => setDrawerOpen(false),
    openDrawer: () => setDrawerOpen(true),
    leaveChanges: () => setFilesView('files'),
    leaveFiles: () => setFilesIn(false),
  }
  return null
}

function openProject({ phone = true, inFront = true, overlayOpen = false, start = {}, history = shellHistory() } = {}) {
  const view = { current: null }
  const provider = node => h(HistoryDismissProvider, {
    openHistoryDismiss: history.open,
    closeHistoryDismiss: history.close,
    unregisterHistoryDismiss: history.unregister,
  }, node)
  let props = { phone, inFront, overlayOpen, start, view }
  const mounted = mount(h(Project, props), { wrap: provider })
  const tap = action => act(() => view.current[action]())
  const resize = next => { props = { ...props, ...next }; mounted.rerender(h(Project, props)) }
  return { history, view, tap, resize, mounted, level: () => view.current.level }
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
  assert.equal(project.history.entries.length, 1, 'one entry stands for every level')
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
  project.tap('openDrawer')
  assert.equal(project.level(), 'drawer')
  project.tap('files')
  project.tap('changes')
  project.tap('leaveChanges')
  assert.equal(project.level(), 'files')
  project.tap('leaveFiles')
  assert.equal(project.level(), 'drawer')
  assert.deepEqual(project.history.entries, [])
  project.history.back()
  assert.equal(project.history.left, 1, 'with the drawer open Back leaves at once')
  assert.equal(project.history.deadBacks, 0)
})

test('a project restored at Changes with an item open rebuilds its levels in order', () => {
  const project = openProject({ start: { filesIn: true, filesView: 'changes' } })
  assert.equal(project.history.entries.length, 1)
  project.history.back()
  assert.equal(project.level(), 'changes')
  project.history.back()
  assert.equal(project.level(), 'files')
  project.history.back()
  assert.equal(project.level(), 'drawer')
  project.history.back()
  assert.equal(project.history.left, 1)
  assert.equal(project.history.deadBacks, 0)
})

test('a wide screen keeps its sidebar in view and adds nothing to history', () => {
  const project = openProject({ phone: false, start: { drawerOpen: true } })
  project.tap('files')
  project.tap('changes')
  assert.deepEqual(project.history.entries, [])
  project.tap('leaveChanges')
  assert.equal(project.level(), 'files')
  project.tap('leaveFiles')
  assert.equal(project.level(), 'drawer')
  project.history.back()
  assert.equal(project.history.left, 1)
})

test('widening an open project releases its Back step without leaving the level or another screen’s entry', () => {
  const history = shellHistory()
  // A screen the shell put in history before the project.
  let shellBack = 0
  history.open(() => { shellBack += 1 })
  const project = openProject({ history, start: { drawerOpen: true } })
  project.tap('files')
  project.tap('closeDrawer')
  assert.equal(history.entries.length, 2)
  project.resize({ phone: false })
  assert.equal(history.entries.length, 1, 'the project’s entry is gone')
  assert.equal(project.level(), 'screen', 'and widening took no step')
  history.back()
  assert.equal(shellBack, 1, 'Back reaches the screen before the project')
  assert.equal(history.deadBacks, 0)
})

test('widening under the finder leaves no Back step that does nothing', () => {
  const project = openProject()
  let finderClosed = 0
  project.history.open(() => { finderClosed += 1 })
  project.resize({ phone: false })
  assert.equal(project.level(), 'screen', 'widening took no step')
  project.history.back()
  assert.equal(finderClosed, 1, 'the first Back closes the finder')
  assert.deepEqual(project.history.entries, [], 'and the shell steps over the project’s released entry')
  project.history.back()
  assert.equal(project.history.left, 1, 'the next Back leaves the project')
  assert.equal(project.history.deadBacks, 0)
})

test('narrowing again puts the Back step back', () => {
  const project = openProject({ phone: false })
  project.resize({ phone: true })
  assert.equal(project.history.entries.length, 1)
  project.resize({ phone: false })
  assert.deepEqual(project.history.entries, [])
  project.resize({ phone: true })
  project.history.back()
  assert.equal(project.level(), 'drawer')
  assert.equal(project.history.deadBacks, 0)
})

test('a project behind another screen pushes nothing until it comes to the front', () => {
  const project = openProject({ inFront: false })
  assert.deepEqual(project.history.entries, [])
  project.resize({ inFront: true })
  assert.equal(project.history.entries.length, 1)
  project.history.back()
  assert.equal(project.level(), 'drawer')
})

// What ProjectWorkspace does with Settings or the finder: opening one pushes
// its entry and shows it; its Back (or its own close) hides it again.
function openOverlay(project) {
  let closed = 0
  const id = project.history.open(() => { closed += 1; project.resize({ overlayOpen: false }) })
  project.resize({ overlayOpen: true })
  return { closed: () => closed, close: () => act(() => { project.history.close(id) }) }
}

for (const overlay of ['the finder', 'Settings']) {
  test(`narrowing with ${overlay} open keeps it first for Back`, () => {
    const project = openProject({ phone: false })
    const above = openOverlay(project)
    project.resize({ phone: true })
    assert.equal(project.history.entries.length, 1, 'nothing goes above the overlay')
    project.history.back()
    assert.equal(above.closed(), 1, 'the first Back closes the overlay')
    assert.equal(project.level(), 'screen', 'and leaves the open item in view')
    project.history.back()
    assert.equal(project.level(), 'drawer', 'the next Back steps back to the drawer')
    project.history.back()
    assert.equal(project.history.left, 1)
    assert.equal(project.history.deadBacks, 0)
  })
}

test('narrowing under an overlay its own button closes arms the project step afterwards', () => {
  const project = openProject({ phone: false })
  const above = openOverlay(project)
  project.resize({ phone: true })
  above.close()
  assert.equal(project.history.entries.length, 1, 'the project’s step is armed once the overlay is gone')
  project.history.back()
  assert.equal(project.level(), 'drawer')
  assert.equal(project.history.deadBacks, 0)
})

test('an overlay opened after narrowing stays above the project’s step', () => {
  const project = openProject()
  const above = openOverlay(project)
  assert.equal(project.history.entries.length, 2)
  project.history.back()
  assert.equal(above.closed(), 1)
  assert.equal(project.level(), 'screen')
  project.history.back()
  assert.equal(project.level(), 'drawer')
  assert.equal(project.history.deadBacks, 0)
})
