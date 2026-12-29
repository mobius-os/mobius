/* A tab's menu opens where it was asked for, focuses its first item, walks its
   items by keyboard, offers only the close actions that would close something
   in the tab's own pane, and gives focus back to the tab only when the owner
   closed it from the menu. Mounted with useTabMenu and WorkspaceTabMenu wired
   as the shell wires them; only the import-sources request is stubbed. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act, useRef } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fire, h, mount, unmountAll } from '../../ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: useTabMenu } = await vite.ssrLoadModule('/src/components/Shell/useTabMenu.js')
const { default: WorkspaceTabMenu } = await vite.ssrLoadModule('/src/components/Shell/WorkspaceTabMenu.jsx')
const { api } = await vite.ssrLoadModule('/src/api/client.js')
after(() => vite.close())

// The fake document has no layout or event dispatch: give the root a size,
// elements a dataset and an inspectable style, and record listeners so a test
// can deliver a document key or pointer press itself.
document.documentElement.offsetWidth = 1000
document.documentElement.offsetHeight = 800
const elementProto = Object.getPrototypeOf(document.createElement('div'))
Object.defineProperty(elementProto, 'dataset', { get() { return (this._dataset ??= {}) } })
const createElement = document.createElement
document.createElement = tag => {
  const element = createElement(tag)
  element.style = {
    props: {},
    setProperty(name, value) { this.props[name] = value },
    removeProperty(name) { delete this.props[name] },
  }
  return element
}
const listeners = []
for (const target of [document, window]) {
  target.addEventListener = (type, fn, capture) => listeners.push({ target, type, fn, capture })
  target.removeEventListener = (type, fn, capture) => {
    const at = listeners.findIndex(row => row.target === target && row.type === type && row.fn === fn && row.capture === capture)
    if (at >= 0) listeners.splice(at, 1)
  }
}
const deliver = (target, type, event) => act(() => {
  for (const row of listeners.filter(r => r.target === target && r.type === type)) row.fn(event)
})
const outsidePress = (target, over = {}) => {
  const seen = { stopped: false }
  deliver(window, 'pointerdown', {
    target, button: 0, pointerType: 'mouse', stopPropagation() { seen.stopped = true }, ...over,
  })
  return seen
}
const microtasks = () => act(async () => { await Promise.resolve() })
// Query results reach React on a timer, not a microtask.
const settle = () => act(() => new Promise(resolve => setTimeout(resolve, 20)))

let importSourceReads = 0
let importSources = { management: 'linked', apps: [], artifacts: [] }
api.projects.importSources = async () => {
  importSourceReads += 1
  return Response.json(importSources)
}

afterEach(() => {
  unmountAll()
  listeners.length = 0
  importSourceReads = 0
  importSources = { management: 'linked', apps: [], artifacts: [] }
  document.activeElement = document.body
})

const tab = (kind, id) => ({ kind, id: String(id) })
const left = [tab('chat', 'a'), tab('app', 7), tab('chat', 'b')]
const right = [tab('chat', 'c')]
const workspace = {
  layout: { a: 'left', b: 'right' },
  panes: { left: { id: 'left', tabs: left }, right: { id: 'right', tabs: right } },
}

// The shell's wiring: each tab opens the menu from its context menu, and the
// menu renders while open.
function Harness({ ws, projects, log, expose }) {
  const workspaceStateRef = useRef(null)
  workspaceStateRef.current = { ws }
  const menu = useTabMenu({ workspace: ws, workspaceStateRef, projects })
  expose.current = menu
  const tabs = Object.values(ws.panes).flatMap(pane => pane.tabs)
  return h('div', null,
    ...tabs.map(t => h('button', {
      key: `${t.kind}:${t.id}`,
      'data-tab': `${t.kind}:${t.id}`,
      onContextMenu: event => menu.openTabMenu(event, t, null),
    }, t.id)),
    menu.tabMenu && h(WorkspaceTabMenu, {
      menu: menu.tabMenu,
      menuRef: menu.tabMenuRef,
      pane: ws.panes[menu.tabMenu.paneId],
      projectAction: menu.tabProjectAction,
      onKeyDown: menu.handleTabMenuKeyDown,
      onClose: menu.closeTabMenu,
      onCloseTab: t => log.push(`close ${t.kind}:${t.id}`),
      dispatchWorkspace: action => log.push(`${action.type} ${action.tabKey}`),
      onOpenProject: project => log.push(`open project ${project.id}`),
      onAddSource: source => log.push(`import ${source.id}`),
    }),
  )
}

function shell({ ws = workspace, projects = [] } = {}) {
  const log = []
  const expose = { current: null }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = mount(h(Harness, { ws, projects, log, expose }), {
    wrap: node => h(QueryClientProvider, { client }, node),
  })
  const find = selector => view.container.querySelector(selector)
  return {
    log,
    expose,
    tabButton: key => find(`[data-tab="${key}"]`),
    menu: () => find('.workspace__menu'),
    items: () => view.container.querySelectorAll('[role="menuitem"]').map(item => item.textContent),
    item: label => view.container.querySelectorAll('[role="menuitem"]').find(item => item.textContent === label),
    rightClick(key, point = { clientX: 300, clientY: 200 }) {
      const prevented = []
      fire(this.tabButton(key), 'onContextMenu', { ...point, preventDefault: () => prevented.push(key) })
      return prevented
    },
  }
}

// Compared by identity and described by text: a failed assert.equal on these
// fake elements would print the whole tree.
const describe = element => (element ? `${element.tagName} "${element.textContent ?? ''}"` : String(element))
function assertFocus(expected) {
  const actual = document.activeElement
  assert.ok(actual === expected, `focus is on ${describe(actual)}, expected ${describe(expected)}`)
}

const press = (element, key) => {
  const prevented = []
  fire(element, 'onKeyDown', { key, preventDefault: () => prevented.push(key) })
  return prevented
}

test('a right-click opens the menu at the pointer, placed and focused on its first item', () => {
  const app = shell()
  assert.deepEqual(app.rightClick('chat:a'), ['chat:a'])
  const menu = app.menu()
  assert.equal(menu.getAttribute('role'), 'menu')
  assert.equal(menu.getAttribute('aria-label'), 'Tab actions')
  assert.equal(menu.parentElement.className, 'workspace__menu-layer')
  assert.equal(menu.style.props['--workspace-menu-x'], '308px')
  assert.equal(menu.style.props['--workspace-menu-y'], '208px')
  assert.equal(menu.dataset.positioned, 'true')
  assertFocus(app.item('Close tab'))
})

test('the keyboard menu key places the menu under the tab', () => {
  const app = shell()
  app.tabButton('chat:b').getBoundingClientRect = () => ({ left: 100, width: 40, bottom: 30 })
  app.rightClick('chat:b', { clientX: 0, clientY: 0 })
  assert.equal(app.menu().style.props['--workspace-menu-x'], '128px')
  assert.equal(app.menu().style.props['--workspace-menu-y'], '38px')
  // A wide tab puts the menu near its start, not at its middle.
  outsidePress(app.tabButton('chat:c'))
  app.tabButton('chat:c').getBoundingClientRect = () => ({ left: 200, width: 160, bottom: 30 })
  app.rightClick('chat:c', { clientX: 0, clientY: 0 })
  assert.equal(app.menu().style.props['--workspace-menu-x'], '236px')
})

test('close actions follow the tab position within its own pane', () => {
  const app = shell()
  app.rightClick('chat:a')
  assert.deepEqual(app.items(), ['Close tab', 'Close all other tabs', 'Close tabs to the right'])
  app.rightClick('chat:b')
  assert.deepEqual(app.items(), ['Close tab', 'Close all other tabs', 'Close tabs to the left'])
  app.rightClick('chat:c')
  assert.deepEqual(app.items(), ['Close tab'])
})

test('each item acts on the menu tab and closes the menu, returning focus to the tab', async () => {
  const app = shell()
  const trigger = app.tabButton('app:7')
  const focusOptions = []
  const focus = trigger.focus
  trigger.focus = function (options) {
    focusOptions.push(options)
    return focus.call(this, options)
  }
  for (const [label, entry] of [
    ['Close tab', 'close app:7'],
    ['Close all other tabs', 'CLOSE_OTHER_TABS app:7'],
    ['Close tabs to the left', 'CLOSE_TABS_TO_LEFT app:7'],
    ['Close tabs to the right', 'CLOSE_TABS_TO_RIGHT app:7'],
  ]) {
    app.rightClick('app:7')
    fire(app.item(label), 'onClick', {})
    assert.ok(!app.menu(), 'the menu is closed')
    assert.equal(app.log.at(-1), entry)
    await microtasks()
    assertFocus(trigger)
  }
  // Focus goes back without scrolling the strip to the tab.
  assert.deepEqual(focusOptions, Array(4).fill({ preventScroll: true }))
})

test('arrow keys, Home and End move focus through the items and wrap', () => {
  const app = shell()
  app.rightClick('chat:a')
  const menu = app.menu()
  assert.deepEqual(press(menu, 'ArrowDown'), ['ArrowDown'])
  assertFocus(app.item('Close all other tabs'))
  press(menu, 'End')
  assertFocus(app.item('Close tabs to the right'))
  press(menu, 'ArrowDown')
  assertFocus(app.item('Close tab'))
  press(menu, 'ArrowUp')
  assertFocus(app.item('Close tabs to the right'))
  press(menu, 'Home')
  assertFocus(app.item('Close tab'))
  assert.deepEqual(press(menu, 'a'), [])
})

test('Escape anywhere closes the menu and returns focus; its listener goes with it', async () => {
  const app = shell()
  const trigger = app.tabButton('chat:a')
  app.rightClick('chat:a')
  const escape = listeners.filter(row => row.target === document && row.type === 'keydown')
  assert.equal(escape.length, 1)
  assert.equal(escape[0].capture, true)
  deliver(document, 'keydown', { key: 'Enter' })
  assert.ok(app.menu())
  deliver(document, 'keydown', { key: 'Escape' })
  assert.ok(!app.menu(), 'the menu is closed')
  await microtasks()
  assertFocus(trigger)
  assert.equal(listeners.filter(row => row.type === 'keydown').length, 0)
})

test('a press outside, or focus entering an app frame, dismisses without taking focus back', async () => {
  const app = shell()
  app.rightClick('chat:a')
  outsidePress(app.item('Close tab'))
  assert.ok(app.menu())
  const destination = app.tabButton('chat:c')
  document.activeElement = destination
  outsidePress(destination)
  assert.ok(!app.menu(), 'the menu is closed')
  await microtasks()
  assertFocus(destination)

  app.rightClick('chat:a')
  const frame = document.createElement('iframe')
  document.activeElement = frame
  deliver(window, 'blur', {})
  await microtasks()
  assert.ok(!app.menu(), 'the menu is closed')
  await microtasks()
  assertFocus(frame)
})

const cancelable = (over = {}) => {
  const event = { prevented: false, stopped: false, ...over }
  event.preventDefault = () => { event.prevented = true }
  event.stopPropagation = () => { event.stopped = true }
  return event
}

test('a mouse press beside the menu only closes it: neither the press nor its click gets through', () => {
  const app = shell()
  app.rightClick('chat:a')
  assert.equal(outsidePress(app.tabButton('chat:c')).stopped, true)
  assert.ok(!app.menu(), 'the menu is closed')
  const keyboard = cancelable({ detail: 0 })
  deliver(window, 'click', keyboard)
  assert.equal(keyboard.prevented, false, 'a keyboard activation is not the press')
  const click = cancelable({ detail: 1 })
  deliver(window, 'click', click)
  assert.ok(click.prevented && click.stopped)
  const next = cancelable({ detail: 1 })
  deliver(window, 'click', next)
  assert.equal(next.prevented, false, 'the next click is an ordinary one')
})

test('a secondary press beside the menu goes on to open the next menu', () => {
  const app = shell()
  app.rightClick('chat:a')
  assert.equal(outsidePress(app.tabButton('chat:c'), { button: 2 }).stopped, false)
  assert.ok(!app.menu(), 'the menu is closed')
})

test('a tap beside the menu closes it as the finger lifts and never becomes a tap', () => {
  const app = shell()
  app.rightClick('chat:a')
  const opener = cancelable({ type: 'touchend' })
  deliver(window, 'touchend', opener)
  assert.ok(app.menu(), 'lifting the finger that opened the menu leaves it open')
  assert.equal(opener.prevented, false)
  assert.equal(outsidePress(app.tabButton('chat:c'), { pointerType: 'touch' }).stopped, true)
  deliver(window, 'touchstart', {})
  deliver(window, 'pointerup', {})
  assert.ok(app.menu(), 'the lift is settled by its touchend, which can still stop the tap')
  const lift = cancelable({ type: 'touchend' })
  deliver(window, 'touchend', lift)
  assert.equal(lift.prevented, true)
  assert.ok(!app.menu(), 'the menu is closed')
})

test('a pen that sends no touch events closes the menu as it lifts, and its click goes nowhere', () => {
  const app = shell()
  app.rightClick('chat:a')
  assert.equal(outsidePress(app.tabButton('chat:c'), { pointerType: 'pen' }).stopped, true)
  deliver(window, 'pointerup', {})
  assert.ok(!app.menu(), 'the menu is closed')
  const click = cancelable({ detail: 1 })
  deliver(window, 'click', click)
  assert.ok(click.prevented && click.stopped)
})

test('a swipe beside the menu closes it once the browser takes the finger to scroll', () => {
  const app = shell()
  app.rightClick('chat:a')
  outsidePress(app.tabButton('chat:c'), { pointerType: 'touch' })
  deliver(window, 'pointercancel', cancelable({ type: 'pointercancel' }))
  assert.ok(!app.menu(), 'the menu is closed')
})

test('a touch hold opens the menu at its point and gives no focus back on close', async () => {
  const app = shell()
  act(() => app.expose.current.openTabMenuAt(40, 50, tab('chat', 'c')))
  assert.deepEqual(app.items(), ['Close tab'])
  assert.equal(app.menu().style.props['--workspace-menu-x'], '48px')
  document.activeElement = document.body
  fire(app.item('Close tab'), 'onClick', {})
  assert.deepEqual(app.log, ['close chat:c'])
  await microtasks()
  assertFocus(document.body)
  act(() => app.expose.current.openTabMenuAt(40, 50, null))
  act(() => app.expose.current.openTabMenuAt(40, 50, tab('chat', 'gone')))
  assert.ok(!app.menu(), 'the menu is closed')
})

test('a tab outside every pane opens no menu', () => {
  const ws = { layout: 'left', panes: { left: { id: 'left', tabs: left }, stray: { id: 'stray', tabs: right } } }
  const app = shell({ ws })
  app.rightClick('chat:c')
  assert.ok(!app.menu(), 'the menu is closed')
})

test('an app tab offers its linked project, and reads import sources only for app and artifact tabs', async () => {
  const linked = { id: 'kanban-project', template: { imported_from: { management: 'linked', kind: 'app', id: 7 } } }
  const app = shell({ projects: [linked] })
  app.rightClick('chat:a')
  await settle()
  assert.equal(importSourceReads, 0)
  // The press on the next tab dismisses the open menu before it opens its own.
  outsidePress(app.tabButton('app:7'), { button: 2 })
  app.rightClick('app:7')
  assert.deepEqual(app.items()[0], 'Show in Projects')
  assertFocus(app.item('Show in Projects'))
  fire(app.item('Show in Projects'), 'onClick', {})
  assert.deepEqual(app.log, ['open project kanban-project'])
  await settle()
  assert.equal(importSourceReads, 1)
})

test('an unlinked app tab offers import once its source arrives, keeping focus on the first item', async () => {
  importSources = { management: 'linked', apps: [{ id: 7, name: 'Kanban' }], artifacts: [] }
  const app = shell()
  app.rightClick('app:7')
  assert.equal(app.items()[0], 'Close tab')
  await settle()
  assert.equal(app.items()[0], 'Import to Projects')
  assertFocus(app.item('Close tab'))
  fire(app.item('Import to Projects'), 'onClick', {})
  assert.deepEqual(app.log, ['import 7'])
})
